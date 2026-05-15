# ads_mcp/tools/get_keyword_performance.py
#
# Read-tool. Стата окремих ключових слів за період. Жодного mutate —
# readOnlyHint=True.
#
# Особливості vs get_campaign_performance:
#   - Resource: keyword_view (proxy для ad_group_criterion з metrics).
#   - Включає quality_score (0 у proto → трактуємо як None — нема даних).
#   - cpc_bid_micros: 0 у proto → None (inherit з ad group default).
#   - Фільтри campaign_id / ad_group_id — одиничні, не списки (як у спеці).
#   - Нема group_by (day/device) — це per-keyword таблиця.
#   - Додатково sort_by qs_asc, ctr_desc; default cost_desc.
#   - limit — top-N після сортування.
#
# Після створення — додати імпорт у ads_mcp/server.py:
#     from ads_mcp.tools import (
#         search, core, get_resource_metadata,
#         add_negative_keywords, get_campaign_performance,
#         get_keyword_performance,
#     )  # noqa: F401

from typing import List, Dict, Any, Optional, Literal
import re
from datetime import date

from mcp.types import ToolAnnotations
from fastmcp.exceptions import ToolError
from google.ads.googleads.errors import GoogleAdsException

from ads_mcp.coordinator import mcp
import ads_mcp.utils as utils


StatusFilter = Literal["ENABLED", "ALL", "PAUSED"]
SortBy = Literal[
    "cost_desc", "conversions_desc", "cpa_asc", "ctr_desc", "qs_asc"
]

# GAQL date presets, які точно існують у v24. Свідомо обмежений whitelist —
# уся решта йде через custom 'YYYY-MM-DD,YYYY-MM-DD'.
GAQL_DATE_PRESETS = frozenset({
    "TODAY", "YESTERDAY",
    "LAST_7_DAYS", "LAST_14_DAYS", "LAST_30_DAYS",
    "LAST_BUSINESS_WEEK",
    "LAST_WEEK_MON_SUN", "LAST_WEEK_SUN_SAT",
    "THIS_WEEK_SUN_TODAY", "THIS_WEEK_MON_TODAY",
    "THIS_MONTH", "LAST_MONTH", "ALL_TIME",
})

_CUSTOM_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}),(\d{4}-\d{2}-\d{2})$")


# ---------------------------------------------------------------------------
# Helpers (private)
# ---------------------------------------------------------------------------

def _build_date_clause(date_range: str) -> str:
    """Return a GAQL date clause: 'DURING LAST_7_DAYS' or "BETWEEN '..' AND '..'".

    Raises ToolError on invalid input.
    """
    if not isinstance(date_range, str) or not date_range.strip():
        raise ToolError("date_range must be a non-empty string")
    dr_norm = date_range.strip()
    upper = dr_norm.upper()
    if upper in GAQL_DATE_PRESETS:
        return f"DURING {upper}"
    m = _CUSTOM_DATE_RE.match(dr_norm)
    if m:
        start_s, end_s = m.group(1), m.group(2)
        try:
            start = date.fromisoformat(start_s)
            end = date.fromisoformat(end_s)
        except ValueError as e:
            raise ToolError(
                f"Invalid custom date_range {date_range!r}: {e}"
            )
        if start > end:
            raise ToolError(
                f"Invalid custom date_range {date_range!r}: start > end"
            )
        return f"BETWEEN '{start_s}' AND '{end_s}'"
    raise ToolError(
        f"Invalid date_range {date_range!r}: expected a Google Ads preset "
        f"(e.g. LAST_7_DAYS) or 'YYYY-MM-DD,YYYY-MM-DD'."
    )


def _build_status_clause(status_filter: StatusFilter) -> str:
    """Build GAQL clause for ad_group_criterion.status.

    ENABLED → ad_group_criterion.status = 'ENABLED'
    PAUSED  → ad_group_criterion.status = 'PAUSED'
    ALL     → ad_group_criterion.status IN ('ENABLED', 'PAUSED')  (без REMOVED)
    """
    if status_filter == "ENABLED":
        return "ad_group_criterion.status = 'ENABLED'"
    if status_filter == "PAUSED":
        return "ad_group_criterion.status = 'PAUSED'"
    if status_filter == "ALL":
        return "ad_group_criterion.status IN ('ENABLED', 'PAUSED')"
    raise ToolError(
        f"Invalid status_filter {status_filter!r}: "
        f"expected 'ENABLED' | 'PAUSED' | 'ALL'."
    )


def _validate_id(value: Optional[str], name: str) -> Optional[str]:
    """Перевіряє, що ID (campaign_id, ad_group_id) — цифри. None → None."""
    if value is None:
        return None
    s = str(value)
    if not s.isdigit():
        raise ToolError(f"{name} must be digits only, got {value!r}")
    return s


def _validate_limit(limit: Optional[int]) -> Optional[int]:
    """limit має бути None або позитивним int."""
    if limit is None:
        return None
    if not isinstance(limit, int) or isinstance(limit, bool):
        raise ToolError(f"limit must be a positive integer, got {limit!r}")
    if limit <= 0:
        raise ToolError(f"limit must be a positive integer, got {limit!r}")
    return limit


def _safe_div(numer: float, denom: float) -> Optional[float]:
    if not denom:
        return None
    try:
        return numer / denom
    except (TypeError, ZeroDivisionError):
        return None


def _build_row(row) -> Dict[str, Any]:
    """Конвертує GAQL row у наш output schema (per-keyword dict)."""
    cost_micros = int(row.metrics.cost_micros or 0)
    impressions = int(row.metrics.impressions or 0)
    clicks = int(row.metrics.clicks or 0)
    conversions = float(row.metrics.conversions or 0.0)
    conversion_value = float(row.metrics.conversions_value or 0.0)
    all_conversions = float(row.metrics.all_conversions or 0.0)
    all_conv_value = float(row.metrics.all_conversions_value or 0.0)
    avg_cpc_micros = int(row.metrics.average_cpc or 0)

    cost = cost_micros / 1_000_000
    cpa = _safe_div(cost, conversions)
    cpc_avg = (avg_cpc_micros / 1_000_000) if avg_cpc_micros else None
    ctr = float(row.metrics.ctr or 0.0)
    conv_rate = _safe_div(conversions, clicks)

    # cpc_bid_micros: 0 у proto-plus → inherit з ad group. Не плутати з
    # "помилкою отримання даних" — це валідне значення для більшості ключів,
    # де bid успадковується. Спеціально перетворюємо 0 → None для ясності.
    cpc_bid_raw = int(row.ad_group_criterion.cpc_bid_micros or 0)
    cpc_bid_micros: Optional[int] = cpc_bid_raw if cpc_bid_raw > 0 else None

    # quality_score: 0 → None (Google ще не порахував — типово для нових
    # ключів). 1..10 — реальне значення.
    qs_raw = int(row.ad_group_criterion.quality_info.quality_score or 0)
    quality_score: Optional[int] = qs_raw if qs_raw > 0 else None

    return {
        "campaign_id": str(row.campaign.id),
        "campaign_name": row.campaign.name,
        "ad_group_id": str(row.ad_group.id),
        "ad_group_name": row.ad_group.name,
        "criterion_id": str(row.ad_group_criterion.criterion_id),
        "keyword": {
            "text": row.ad_group_criterion.keyword.text,
            "match_type": row.ad_group_criterion.keyword.match_type.name,
            "status": row.ad_group_criterion.status.name,
            "cpc_bid_micros": cpc_bid_micros,
        },
        "quality": {
            "quality_score": quality_score,
        },
        "volume": {
            "impressions": impressions,
            "clicks": clicks,
            "cost_micros": cost_micros,
        },
        "conversions": {
            "conversions": conversions,
            "conversion_value": conversion_value,
            "all_conversions": all_conversions,
            "all_conversions_value": all_conv_value,
        },
        "performance": {
            "cpa": round(cpa, 2) if cpa is not None else None,
            "cpc_avg": round(cpc_avg, 2) if cpc_avg is not None else None,
            "ctr": round(ctr, 4),
            "conv_rate": (
                round(conv_rate, 4) if conv_rate is not None else None
            ),
            "search_impression_share": round(
                float(row.metrics.search_impression_share or 0.0), 4
            ),
            "search_lost_is_budget": round(
                float(row.metrics.search_budget_lost_impression_share or 0.0),
                4,
            ),
            "search_lost_is_rank": round(
                float(row.metrics.search_rank_lost_impression_share or 0.0),
                4,
            ),
            "search_top_is": round(
                float(row.metrics.search_top_impression_share or 0.0), 4
            ),
            "search_abs_top_is": round(
                float(
                    row.metrics.search_absolute_top_impression_share or 0.0
                ),
                4,
            ),
        },
    }


def _sort_rows(
    rows: List[Dict[str, Any]], sort_by: SortBy,
) -> List[Dict[str, Any]]:
    """Усе сортування в Python — щоб однаково працювало для derived (cpa)
    і для nullable полів (quality_score).
    """
    if sort_by == "cost_desc":
        return sorted(
            rows,
            key=lambda r: r["volume"]["cost_micros"] or 0,
            reverse=True,
        )
    if sort_by == "conversions_desc":
        return sorted(
            rows,
            key=lambda r: r["conversions"]["conversions"] or 0.0,
            reverse=True,
        )
    if sort_by == "cpa_asc":
        # None CPA (нуль конверсій) — у хвіст списку
        return sorted(
            rows,
            key=lambda r: (
                r["performance"]["cpa"] is None,
                r["performance"]["cpa"] if r["performance"]["cpa"] is not None
                else 0.0,
            ),
        )
    if sort_by == "ctr_desc":
        return sorted(
            rows,
            key=lambda r: r["performance"]["ctr"] or 0.0,
            reverse=True,
        )
    if sort_by == "qs_asc":
        # None QS (нема даних) — у хвіст, щоб нагорі були реально слабкі ключі.
        return sorted(
            rows,
            key=lambda r: (
                r["quality"]["quality_score"] is None,
                r["quality"]["quality_score"]
                if r["quality"]["quality_score"] is not None else 0,
            ),
        )
    raise ToolError(
        f"Invalid sort_by {sort_by!r}: expected one of "
        f"'cost_desc' | 'conversions_desc' | 'cpa_asc' | 'ctr_desc' | "
        f"'qs_asc'."
    )


# ---------------------------------------------------------------------------
# Tool
# ---------------------------------------------------------------------------

@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
    )
)
def get_keyword_performance(
    customer_id: str,
    campaign_id: Optional[str] = None,
    ad_group_id: Optional[str] = None,
    date_range: str = "LAST_7_DAYS",
    status_filter: StatusFilter = "ENABLED",
    sort_by: SortBy = "cost_desc",
    limit: Optional[int] = None,
) -> Dict[str, Any]:
    """Fetch performance metrics for individual keywords over a date range.

    Reads from `keyword_view` and returns one row per keyword with quality
    score, current bid (or null if inherited from ad group), volume,
    conversions, and impression-share metrics. Search-only: campaigns of
    other types are filtered at the GAQL level. Derived metrics (CPA, CPC,
    conv_rate) are computed in Python; impression-share fields come straight
    from the API. Sorting and `limit` are applied in Python after rows are
    built so that nullable fields (quality_score, derived CPA) sort
    consistently.

    Args:
        customer_id: Google Ads customer ID, digits only, no hyphens.
        campaign_id: Optional single campaign ID filter (digits only).
        ad_group_id: Optional single ad group ID filter (digits only). If
            both `campaign_id` and `ad_group_id` are provided, the ad group
            must belong to the campaign — otherwise the result is empty.
        date_range: Either a Google Ads preset (LAST_7_DAYS, LAST_30_DAYS,
            THIS_MONTH, LAST_MONTH, etc.) or a custom range in the form
            'YYYY-MM-DD,YYYY-MM-DD'. Defaults to 'LAST_7_DAYS'.
        status_filter: 'ENABLED' (default), 'PAUSED', or 'ALL' (ENABLED +
            PAUSED, REMOVED is always excluded). Applies to
            ad_group_criterion.status — the keyword itself.
        sort_by: 'cost_desc' (default), 'conversions_desc', 'cpa_asc'
            (None at bottom), 'ctr_desc', 'qs_asc' (None at bottom).
        limit: Optional positive integer — take the top N rows after sorting.
            None means no limit.

    Returns:
        Dict with: customer_id, campaign_id, ad_group_id, date_range,
        status_filter, sort_by, limit, total_rows, query (the GAQL string
        used, for debugging), rows. Each row contains campaign_id,
        campaign_name, ad_group_id, ad_group_name, criterion_id, and four
        nested objects: keyword {text, match_type, status, cpc_bid_micros},
        quality {quality_score}, volume {impressions, clicks, cost_micros},
        conversions {conversions, conversion_value, all_conversions,
        all_conversions_value}, performance {cpa, cpc_avg, ctr, conv_rate,
        search_impression_share, search_lost_is_budget, search_lost_is_rank,
        search_top_is, search_abs_top_is}. Notable:
          - keyword.cpc_bid_micros = null means the keyword inherits the
            ad group default bid (very common — not an error).
          - quality.quality_score = null means Google hasn't computed it
            yet (typical for new keywords).
    """

    # ---- 1. Validate scalar inputs (date_range, status_filter, ids, limit) ----
    date_clause = _build_date_clause(date_range)
    status_clause = _build_status_clause(status_filter)
    campaign_id_norm = _validate_id(campaign_id, "campaign_id")
    ad_group_id_norm = _validate_id(ad_group_id, "ad_group_id")
    limit_norm = _validate_limit(limit)
    # sort_by ще не валідуємо — буде перевірений _sort_rows після збору

    # ---- 2. Build SELECT ----
    select_fields = [
        "campaign.id",
        "campaign.name",
        "ad_group.id",
        "ad_group.name",
        "ad_group_criterion.criterion_id",
        "ad_group_criterion.keyword.text",
        "ad_group_criterion.keyword.match_type",
        "ad_group_criterion.status",
        "ad_group_criterion.cpc_bid_micros",
        "ad_group_criterion.quality_info.quality_score",
        "metrics.impressions",
        "metrics.clicks",
        "metrics.cost_micros",
        "metrics.conversions",
        "metrics.conversions_value",
        "metrics.all_conversions",
        "metrics.all_conversions_value",
        "metrics.ctr",
        "metrics.average_cpc",
        "metrics.search_impression_share",
        "metrics.search_budget_lost_impression_share",
        "metrics.search_rank_lost_impression_share",
        "metrics.search_top_impression_share",
        "metrics.search_absolute_top_impression_share",
    ]

    # ---- 3. Build WHERE ----
    where_parts = [
        f"segments.date {date_clause}",
        "ad_group_criterion.type = 'KEYWORD'",
        "campaign.advertising_channel_type = 'SEARCH'",
        status_clause,
    ]
    if campaign_id_norm is not None:
        where_parts.append(f"campaign.id = {campaign_id_norm}")
    if ad_group_id_norm is not None:
        where_parts.append(f"ad_group.id = {ad_group_id_norm}")

    query = (
        "SELECT " + ", ".join(select_fields) + " "
        "FROM keyword_view "
        "WHERE " + " AND ".join(where_parts) + " "
        "PARAMETERS omit_unselected_resource_names=true"
    )

    # ---- 4. Execute (search_stream) ----
    service = utils.get_googleads_service("GoogleAdsService")
    rows: List[Dict[str, Any]] = []
    try:
        stream = service.search_stream(
            customer_id=customer_id, query=query,
        )
        for batch in stream:
            for row in batch.results:
                rows.append(_build_row(row))
    except GoogleAdsException as ex:
        errs = [
            f"Google Ads API Error: {e.message}" for e in ex.failure.errors
        ]
        raise ToolError(
            f"Request ID: {ex.request_id}\n" + "\n".join(errs)
        )

    # ---- 5. Sort ----
    rows = _sort_rows(rows, sort_by)

    # ---- 6. Apply limit ----
    if limit_norm is not None:
        rows = rows[:limit_norm]

    # ---- 7. Return ----
    return {
        "customer_id": customer_id,
        "campaign_id": campaign_id_norm,
        "ad_group_id": ad_group_id_norm,
        "date_range": date_range,
        "status_filter": status_filter,
        "sort_by": sort_by,
        "limit": limit_norm,
        "total_rows": len(rows),
        "query": query,
        "rows": rows,
    }
