# ads_mcp/tools/get_campaign_performance.py
#
# Read-tool. Стата Search-кампаній за період з опціональним розбиттям
# по day/device. Жодного mutate — readOnlyHint=True.
#
# Після створення — додати імпорт у ads_mcp/server.py:
#     from ads_mcp.tools import (
#         search, core, get_resource_metadata,
#         add_negative_keywords, get_campaign_performance,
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
GroupBy = Literal["day", "device"]
SortBy = Literal[
    "conversions_desc", "cost_desc", "cpa_asc", "roas_desc", "name_asc"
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
    """Build GAQL clause for status_filter.

    ENABLED → campaign.status = 'ENABLED'
    PAUSED  → campaign.status = 'PAUSED'
    ALL     → campaign.status IN ('ENABLED', 'PAUSED')  (без REMOVED)
    """
    if status_filter == "ENABLED":
        return "campaign.status = 'ENABLED'"
    if status_filter == "PAUSED":
        return "campaign.status = 'PAUSED'"
    if status_filter == "ALL":
        return "campaign.status IN ('ENABLED', 'PAUSED')"
    raise ToolError(
        f"Invalid status_filter {status_filter!r}: "
        f"expected 'ENABLED' | 'PAUSED' | 'ALL'."
    )


def _build_campaign_ids_clause(
    campaign_ids: Optional[List[str]],
) -> Optional[str]:
    """Build GAQL clause for campaign_ids filter. None/empty → None."""
    if not campaign_ids:
        return None
    safe: List[str] = []
    for cid in campaign_ids:
        s = str(cid)
        if not s.isdigit():
            raise ToolError(
                f"campaign_ids must be digits only, got {cid!r}"
            )
        safe.append(s)
    return f"campaign.id IN ({', '.join(safe)})"


def _safe_div(numer: float, denom: float) -> Optional[float]:
    if not denom:
        return None
    try:
        return numer / denom
    except (TypeError, ZeroDivisionError):
        return None


def _build_row(row, group_by: Optional[GroupBy]) -> Dict[str, Any]:
    """Конвертує GAQL row у наш output schema (per-row dict)."""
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
    roas = _safe_div(conversion_value, cost)
    cpc_avg = (avg_cpc_micros / 1_000_000) if avg_cpc_micros else None
    ctr = float(row.metrics.ctr or 0.0)
    conv_rate = _safe_div(conversions, clicks)

    bidding_strategy_type = row.campaign.bidding_strategy_type.name
    target_cpa_micros: Optional[int] = None
    if bidding_strategy_type == "TARGET_CPA":
        # Лежить на campaign.target_cpa.target_cpa_micros
        target_cpa_micros = int(
            row.campaign.target_cpa.target_cpa_micros or 0
        ) or None

    daily_budget_micros = int(
        getattr(row, "campaign_budget", None) and
        row.campaign_budget.amount_micros or 0
    )

    date_segment: Optional[str] = None
    if group_by == "day":
        # row.segments.date — це вже str у форматі 'YYYY-MM-DD'
        date_segment = str(row.segments.date)
    elif group_by == "device":
        date_segment = row.segments.device.name

    return {
        "campaign_id": str(row.campaign.id),
        "campaign_name": row.campaign.name,
        "status": row.campaign.status.name,
        "bidding_strategy_type": bidding_strategy_type,
        "daily_budget_micros": daily_budget_micros,
        "target_cpa_micros": target_cpa_micros,
        "date_segment": date_segment,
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
            "roas": round(roas, 2) if roas is not None else None,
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
    """Усе сортування в Python — щоб однаково працювало і для derived (cpa, roas),
    і для group_by-сегментованих рядків.
    """
    if sort_by == "conversions_desc":
        return sorted(
            rows,
            key=lambda r: r["conversions"]["conversions"] or 0.0,
            reverse=True,
        )
    if sort_by == "cost_desc":
        return sorted(
            rows,
            key=lambda r: r["volume"]["cost_micros"] or 0,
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
    if sort_by == "roas_desc":
        # None ROAS (нуль витрат) — у хвіст
        return sorted(
            rows,
            key=lambda r: (
                r["performance"]["roas"] is None,
                -(r["performance"]["roas"])
                if r["performance"]["roas"] is not None else 0.0,
            ),
        )
    if sort_by == "name_asc":
        return sorted(rows, key=lambda r: (r["campaign_name"] or "").lower())
    raise ToolError(
        f"Invalid sort_by {sort_by!r}: expected one of "
        f"'conversions_desc' | 'cost_desc' | 'cpa_asc' | 'roas_desc' | "
        f"'name_asc'."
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
def get_campaign_performance(
    customer_id: str,
    date_range: str = "LAST_7_DAYS",
    campaign_ids: Optional[List[str]] = None,
    status_filter: StatusFilter = "ENABLED",
    group_by: Optional[GroupBy] = None,
    sort_by: SortBy = "conversions_desc",
) -> Dict[str, Any]:
    """Fetch performance metrics for Search campaigns over a date range.

    Only campaigns with advertising_channel_type=SEARCH are returned (Display,
    Shopping, Video, PMax are filtered out at the GAQL level). Derived metrics
    (CPA, ROAS, CPC, conv_rate) are computed in Python; impression-share fields
    come straight from the API. Sorting is done in Python after the rows are
    built so that derived metrics and segmented rows sort consistently.

    Args:
        customer_id: Google Ads customer ID, digits only, no hyphens.
        date_range: Either a Google Ads preset (LAST_7_DAYS, LAST_30_DAYS,
            THIS_MONTH, LAST_MONTH, etc.) or a custom range in the form
            'YYYY-MM-DD,YYYY-MM-DD'. Defaults to 'LAST_7_DAYS'.
        campaign_ids: Optional whitelist of campaign IDs (digits only). None
            or empty list means no campaign-ID filter.
        status_filter: 'ENABLED' (default), 'PAUSED', or 'ALL' (ENABLED +
            PAUSED, REMOVED is always excluded).
        group_by: None (one row per campaign), 'day' (one row per campaign
            per day, date_segment='YYYY-MM-DD'), or 'device' (one row per
            campaign per device, date_segment='MOBILE'|'DESKTOP'|'TABLET'|
            'CONNECTED_TV'|'OTHER').
        sort_by: 'conversions_desc' (default), 'cost_desc', 'cpa_asc',
            'roas_desc', 'name_asc'.

    Returns:
        Dict with: customer_id, date_range, status_filter, group_by, sort_by,
        total_rows, query (the GAQL string used, for debugging), rows. Each
        row contains campaign_id, campaign_name, status, bidding_strategy_type,
        daily_budget_micros, target_cpa_micros (only for TARGET_CPA strategies),
        date_segment (only when group_by is set), and three nested objects:
        volume {impressions, clicks, cost_micros}, conversions {conversions,
        conversion_value, all_conversions, all_conversions_value}, performance
        {cpa, roas, cpc_avg, ctr, conv_rate, search_impression_share,
        search_lost_is_budget, search_lost_is_rank, search_top_is,
        search_abs_top_is}.
    """

    # ---- 1. Build clauses (валідація date_range, status_filter, ids) ----
    date_clause = _build_date_clause(date_range)
    status_clause = _build_status_clause(status_filter)
    ids_clause = _build_campaign_ids_clause(campaign_ids)
    # sort_by ще не валідуємо — буде перевірений _sort_rows після збору

    # ---- 2. Build SELECT ----
    select_fields = [
        "campaign.id",
        "campaign.name",
        "campaign.status",
        "campaign.bidding_strategy_type",
        "campaign.advertising_channel_type",
        "campaign_budget.amount_micros",
        "campaign.target_cpa.target_cpa_micros",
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
    if group_by == "day":
        select_fields.append("segments.date")
    elif group_by == "device":
        select_fields.append("segments.device")

    # ---- 3. Build WHERE ----
    where_parts = [
        f"segments.date {date_clause}",
        "campaign.advertising_channel_type = 'SEARCH'",
        status_clause,
    ]
    if ids_clause:
        where_parts.append(ids_clause)

    query = (
        "SELECT " + ", ".join(select_fields) + " "
        "FROM campaign "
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
                rows.append(_build_row(row, group_by))
    except GoogleAdsException as ex:
        errs = [
            f"Google Ads API Error: {e.message}" for e in ex.failure.errors
        ]
        raise ToolError(
            f"Request ID: {ex.request_id}\n" + "\n".join(errs)
        )

    # ---- 5. Sort ----
    rows = _sort_rows(rows, sort_by)

    # ---- 6. Return ----
    return {
        "customer_id": customer_id,
        "date_range": date_range,
        "status_filter": status_filter,
        "group_by": group_by,
        "sort_by": sort_by,
        "total_rows": len(rows),
        "query": query,
        "rows": rows,
    }
