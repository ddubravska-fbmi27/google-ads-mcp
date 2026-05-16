# ads_mcp/tools/get_search_terms_report.py
#
# Read-tool. Звіт по search terms (реальних запитах користувачів) з
# matched keyword + статусом (NONE/ADDED/EXCLUDED/UNKNOWN). Жодного
# mutate — readOnlyHint=True.
#
# Особливості vs get_keyword_performance:
#   - Resource: search_term_view (не keyword_view).
#   - Кожен row = пара (search_term, matched_keyword) у конкретній групі —
#     один і той самий термін може зʼявитися кілька разів якщо матчиться
#     з різними ключами.
#   - status_filter — на search_term_view.status, не на ad_group_criterion:
#     ALL / NONE_ONLY / ADDED_ONLY / EXCLUDED_ONLY (значення згідно специки).
#   - Нема quality_score, нема cpc_bid (search term — не criterion).
#   - Нема impression-share метрик (search_term_view їх не підтримує).
#   - sort_by — простий: cost / impressions / clicks / conversions desc.
#   - Output — основний input для скіла pid-search-term-cleaner.
#
# Після створення — додати імпорт у ads_mcp/server.py:
#     from ads_mcp.tools import (
#         search, core, get_resource_metadata,
#         add_negative_keywords, get_campaign_performance,
#         get_keyword_performance, get_search_terms_report,
#     )  # noqa: F401

from typing import List, Dict, Any, Optional, Literal
import re
from datetime import date

from mcp.types import ToolAnnotations
from fastmcp.exceptions import ToolError
from google.ads.googleads.errors import GoogleAdsException

from ads_mcp.coordinator import mcp
import ads_mcp.utils as utils


StatusFilter = Literal["ALL", "NONE_ONLY", "ADDED_ONLY", "EXCLUDED_ONLY"]
SortBy = Literal[
    "cost_desc", "impressions_desc", "clicks_desc", "conversions_desc"
]

# GAQL date presets, які точно існують у v24. Свідомо обмежений whitelist —
# уся решта йде через custom 'YYYY-MM-DD,YYYY-MM-DD'. Дзеркало списку
# з get_keyword_performance — щоб контракт у read-tools був однаковий.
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


def _build_status_clause(status_filter: StatusFilter) -> Optional[str]:
    """Build GAQL clause for search_term_view.status, or None for ALL.

    ALL           → None (без фільтра — Google поверне всі статуси, включно
                    з UNKNOWN, який може зʼявитися в API).
    NONE_ONLY     → search_term_view.status = 'NONE'
    ADDED_ONLY    → search_term_view.status = 'ADDED'
    EXCLUDED_ONLY → search_term_view.status = 'EXCLUDED'
    """
    if status_filter == "ALL":
        return None
    if status_filter == "NONE_ONLY":
        return "search_term_view.status = 'NONE'"
    if status_filter == "ADDED_ONLY":
        return "search_term_view.status = 'ADDED'"
    if status_filter == "EXCLUDED_ONLY":
        return "search_term_view.status = 'EXCLUDED'"
    raise ToolError(
        f"Invalid status_filter {status_filter!r}: expected "
        f"'ALL' | 'NONE_ONLY' | 'ADDED_ONLY' | 'EXCLUDED_ONLY'."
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
    """Конвертує GAQL row з search_term_view у наш output schema."""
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

    return {
        "campaign_id": str(row.campaign.id),
        "campaign_name": row.campaign.name,
        "ad_group_id": str(row.ad_group.id),
        "ad_group_name": row.ad_group.name,
        "search_term": {
            "text": row.search_term_view.search_term,
            "status": row.search_term_view.status.name,
            "match_type_to_keyword":
                row.segments.search_term_match_type.name,
        },
        "matched_keyword": {
            "text": row.segments.keyword.info.text,
            "match_type": row.segments.keyword.info.match_type.name,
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
        },
    }


def _sort_rows(
    rows: List[Dict[str, Any]], sort_by: SortBy,
) -> List[Dict[str, Any]]:
    """Сортування в Python. Усі чотири ключі — non-nullable числа,
    тому без None-у-хвіст логіки (на відміну від get_keyword_performance,
    де cpa/qs могли бути None).
    """
    if sort_by == "cost_desc":
        return sorted(
            rows,
            key=lambda r: r["volume"]["cost_micros"] or 0,
            reverse=True,
        )
    if sort_by == "impressions_desc":
        return sorted(
            rows,
            key=lambda r: r["volume"]["impressions"] or 0,
            reverse=True,
        )
    if sort_by == "clicks_desc":
        return sorted(
            rows,
            key=lambda r: r["volume"]["clicks"] or 0,
            reverse=True,
        )
    if sort_by == "conversions_desc":
        return sorted(
            rows,
            key=lambda r: r["conversions"]["conversions"] or 0.0,
            reverse=True,
        )
    raise ToolError(
        f"Invalid sort_by {sort_by!r}: expected one of "
        f"'cost_desc' | 'impressions_desc' | 'clicks_desc' | "
        f"'conversions_desc'."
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
def get_search_terms_report(
    customer_id: str,
    campaign_id: Optional[str] = None,
    ad_group_id: Optional[str] = None,
    date_range: str = "LAST_7_DAYS",
    status_filter: StatusFilter = "ALL",
    sort_by: SortBy = "cost_desc",
    limit: Optional[int] = None,
) -> Dict[str, Any]:
    """Fetch user search terms with the keyword that triggered each one.

    Reads from `search_term_view` and returns one row per (search_term,
    matched_keyword) pair — the same term can appear multiple times if it
    matched different keywords. Each row carries the term's status (NONE
    means not yet added or excluded — prime candidates for negatives) and
    how Google matched it to the keyword (NEAR_* variants indicate query
    expansion, a common source of irrelevant traffic). Search-only:
    campaigns of other types are filtered at the GAQL level. Derived
    metrics (CPA, CPC, conv_rate) are computed in Python. Sorting and
    `limit` are applied in Python after rows are built.

    Output is the primary input for the `pid-search-term-cleaner` skill,
    which classifies terms (brands / geo / irrelevant / OK) and generates a
    CSV for negative-keyword import.

    Args:
        customer_id: Google Ads customer ID, digits only, no hyphens.
        campaign_id: Optional single campaign ID filter (digits only).
        ad_group_id: Optional single ad group ID filter (digits only). If
            both `campaign_id` and `ad_group_id` are provided, the ad group
            must belong to the campaign — otherwise the result is empty.
        date_range: Either a Google Ads preset (LAST_7_DAYS, LAST_30_DAYS,
            THIS_MONTH, LAST_MONTH, etc.) or a custom range in the form
            'YYYY-MM-DD,YYYY-MM-DD'. Defaults to 'LAST_7_DAYS'.
        status_filter: 'ALL' (default — no filter, includes UNKNOWN),
            'NONE_ONLY' (only fresh terms not yet added/excluded — typical
            for negative-keyword cleanup), 'ADDED_ONLY', 'EXCLUDED_ONLY'.
        sort_by: 'cost_desc' (default), 'impressions_desc', 'clicks_desc',
            'conversions_desc'.
        limit: Optional positive integer — take the top N rows after
            sorting. None means no limit.

    Returns:
        Dict with: customer_id, campaign_id, ad_group_id, date_range,
        status_filter, sort_by, limit, total_rows, query (the GAQL string
        used, for debugging), rows. Each row contains campaign_id,
        campaign_name, ad_group_id, ad_group_name, and four nested
        objects: search_term {text, status, match_type_to_keyword},
        matched_keyword {text, match_type}, volume {impressions, clicks,
        cost_micros}, conversions {conversions, conversion_value,
        all_conversions, all_conversions_value}, performance {cpa,
        cpc_avg, ctr, conv_rate}.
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
        "search_term_view.search_term",
        "search_term_view.status",
        "segments.search_term_match_type",
        "segments.keyword.info.text",
        "segments.keyword.info.match_type",
        "metrics.impressions",
        "metrics.clicks",
        "metrics.cost_micros",
        "metrics.conversions",
        "metrics.conversions_value",
        "metrics.all_conversions",
        "metrics.all_conversions_value",
        "metrics.ctr",
        "metrics.average_cpc",
    ]

    # ---- 3. Build WHERE ----
    where_parts = [
        f"segments.date {date_clause}",
        "campaign.advertising_channel_type = 'SEARCH'",
    ]
    if status_clause is not None:
        where_parts.append(status_clause)
    if campaign_id_norm is not None:
        where_parts.append(f"campaign.id = {campaign_id_norm}")
    if ad_group_id_norm is not None:
        where_parts.append(f"ad_group.id = {ad_group_id_norm}")

    query = (
        "SELECT " + ", ".join(select_fields) + " "
        "FROM search_term_view "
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
