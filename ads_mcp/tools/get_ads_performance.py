# ads_mcp/tools/get_ads_performance.py
#
# Read-tool. Звіт по RSA-оголошеннях з опціональним per-asset розрізом.
# Жодного mutate — readOnlyHint=True.
#
# Особливості vs get_search_terms_report:
#   - Resource: ad_group_ad (основний запит) + ad_group_ad_asset_view
#     (опційно, per-asset performance_label / impressions / clicks).
#   - Тільки RESPONSIVE_SEARCH_AD: ad_group_ad.ad.type = 'RESPONSIVE_SEARCH_AD'
#     додається у WHERE main-запиту. Тулу від інших типів реклам нема сенсу.
#   - status_filter — на ad_group_ad.status (а не criterion / search_term):
#     ENABLED (default — типовий use-case "що зараз працює"), PAUSED, ALL.
#   - include_asset_performance=True → робимо другий GAQL по
#     ad_group_ad_asset_view і join'имо в Python по (ad_id, field_type, text).
#     Якщо запит впав — graceful degradation: повертаємо main-дані без
#     performance_label, додаємо запис у `warnings`.
#   - position у headline/description — це pinned_field (HEADLINE_1 → 1
#     тощо). None = unpinned (Google ротує вільно).
#   - sort_by — той самий патерн з №3-4: cost/impressions/clicks/conversions.
#   - Output — основний input для скіла ppc-ads-writer (anti-dupe список
#     existing headlines + сигнал які LOW міняти).
#
# Після створення — додати імпорт у ads_mcp/server.py:
#     from ads_mcp.tools import (
#         search, core, get_resource_metadata,
#         add_negative_keywords, get_campaign_performance,
#         get_keyword_performance, get_search_terms_report,
#         add_keywords, get_ads_performance,
#     )  # noqa: F401

from typing import List, Dict, Any, Optional, Tuple, Literal
import re
from datetime import date

from mcp.types import ToolAnnotations
from fastmcp.exceptions import ToolError
from google.ads.googleads.errors import GoogleAdsException

from ads_mcp.coordinator import mcp
import ads_mcp.utils as utils


StatusFilter = Literal["ENABLED", "PAUSED", "ALL"]
SortBy = Literal[
    "cost_desc", "impressions_desc", "clicks_desc", "conversions_desc"
]

# GAQL date presets, які точно існують у v24. Дзеркало списку з №3-4 —
# контракт read-tools має бути однаковий.
GAQL_DATE_PRESETS = frozenset({
    "TODAY", "YESTERDAY",
    "LAST_7_DAYS", "LAST_14_DAYS", "LAST_30_DAYS",
    "LAST_BUSINESS_WEEK",
    "LAST_WEEK_MON_SUN", "LAST_WEEK_SUN_SAT",
    "THIS_WEEK_SUN_TODAY", "THIS_WEEK_MON_TODAY",
    "THIS_MONTH", "LAST_MONTH", "ALL_TIME",
})

_CUSTOM_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}),(\d{4}-\d{2}-\d{2})$")

# Маппинг pinned_field enum-у на цифрову позицію.
# UNSPECIFIED / UNKNOWN / будь-яке інше → None (unpinned).
_PINNED_FIELD_TO_POSITION: Dict[str, int] = {
    "HEADLINE_1": 1, "HEADLINE_2": 2, "HEADLINE_3": 3,
    "DESCRIPTION_1": 1, "DESCRIPTION_2": 2,
}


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
    """Build GAQL clause for ad_group_ad.status, or None for ALL.

    ENABLED → ad_group_ad.status = 'ENABLED'
    PAUSED  → ad_group_ad.status = 'PAUSED'
    ALL     → None (без фільтра — повернеться все включно з REMOVED)
    """
    if status_filter == "ALL":
        return None
    if status_filter == "ENABLED":
        return "ad_group_ad.status = 'ENABLED'"
    if status_filter == "PAUSED":
        return "ad_group_ad.status = 'PAUSED'"
    raise ToolError(
        f"Invalid status_filter {status_filter!r}: expected "
        f"'ENABLED' | 'PAUSED' | 'ALL'."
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


def _pinned_field_to_position(pinned_field_name: str) -> Optional[int]:
    """HEADLINE_1 → 1, DESCRIPTION_2 → 2, UNSPECIFIED/UNKNOWN → None.

    Викликається з name атрибута enum-у; для пустого значення повертає None.
    """
    if not pinned_field_name:
        return None
    return _PINNED_FIELD_TO_POSITION.get(pinned_field_name)


def _build_main_row(row) -> Dict[str, Any]:
    """Конвертує GAQL row з ad_group_ad у наш output schema (без asset-даних).

    headlines/descriptions заповнюються з ad.responsive_search_ad.* —
    text + position, але performance_label/impressions/clicks тут залишаються
    None/0 (заповнюються пізніше з asset_view, якщо включено).
    """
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

    rsa = row.ad_group_ad.ad.responsive_search_ad

    headlines: List[Dict[str, Any]] = []
    for h in (rsa.headlines or []):
        headlines.append({
            "text": h.text,
            "position": _pinned_field_to_position(h.pinned_field.name),
            "performance_label": None,
            "impressions": 0,
            "clicks": 0,
        })

    descriptions: List[Dict[str, Any]] = []
    for d in (rsa.descriptions or []):
        descriptions.append({
            "text": d.text,
            "position": _pinned_field_to_position(d.pinned_field.name),
            "performance_label": None,
            "impressions": 0,
            "clicks": 0,
        })

    final_urls = list(row.ad_group_ad.ad.final_urls or [])
    final_url = final_urls[0] if final_urls else None

    return {
        "campaign_id": str(row.campaign.id),
        "campaign_name": row.campaign.name,
        "ad_group_id": str(row.ad_group.id),
        "ad_group_name": row.ad_group.name,
        "ad_id": str(row.ad_group_ad.ad.id),
        "ad": {
            "type": row.ad_group_ad.ad.type_.name,
            "status": row.ad_group_ad.status.name,
            "approval_status":
                row.ad_group_ad.policy_summary.approval_status.name,
            "ad_strength": row.ad_group_ad.ad_strength.name,
            "headlines": headlines,
            "descriptions": descriptions,
            "path1": rsa.path1 or "",
            "path2": rsa.path2 or "",
            "final_url": final_url,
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


def _build_asset_index(
    stream,
) -> Dict[Tuple[str, str, str], Dict[str, Any]]:
    """Збирає dict[(ad_id, field_type, asset_text)] → asset performance.

    field_type — name enum-у (HEADLINE / DESCRIPTION / etc.). text береться
    з asset.text_asset.text. Якщо той самий asset зʼявляється кілька разів —
    останній перезаписує (зазвичай не має, бо asset_view унікальний по
    (ad, asset) для enabled=TRUE).
    """
    index: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for batch in stream:
        for row in batch.results:
            ad_id = str(row.ad_group_ad.ad.id)
            field_type = row.ad_group_ad_asset_view.field_type.name
            asset_text = row.asset.text_asset.text
            if not asset_text:
                continue
            label_name = (
                row.ad_group_ad_asset_view.performance_label.name
            )
            # PENDING / UNSPECIFIED / UNKNOWN / LEARNING лишаємо як є.
            # Тільки відсутність значення (порожній рядок) ховаємо в None.
            performance_label = label_name if label_name else None
            index[(ad_id, field_type, asset_text)] = {
                "performance_label": performance_label,
                "impressions": int(row.metrics.impressions or 0),
                "clicks": int(row.metrics.clicks or 0),
            }
    return index


def _merge_assets_into_row(
    row_dict: Dict[str, Any],
    asset_index: Dict[Tuple[str, str, str], Dict[str, Any]],
) -> None:
    """Inplace-мердж asset-метрик у headlines/descriptions ряду.

    Ключ join'у — (ad_id, field_type, text). field_type для headlines =
    'HEADLINE', для descriptions = 'DESCRIPTION'.
    """
    ad_id = row_dict["ad_id"]
    for h in row_dict["ad"]["headlines"]:
        key = (ad_id, "HEADLINE", h["text"])
        asset = asset_index.get(key)
        if asset is not None:
            h["performance_label"] = asset["performance_label"]
            h["impressions"] = asset["impressions"]
            h["clicks"] = asset["clicks"]
    for d in row_dict["ad"]["descriptions"]:
        key = (ad_id, "DESCRIPTION", d["text"])
        asset = asset_index.get(key)
        if asset is not None:
            d["performance_label"] = asset["performance_label"]
            d["impressions"] = asset["impressions"]
            d["clicks"] = asset["clicks"]


def _sort_rows(
    rows: List[Dict[str, Any]], sort_by: SortBy,
) -> List[Dict[str, Any]]:
    """Сортування в Python. Усі чотири ключі — non-nullable числа."""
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
def get_ads_performance(
    customer_id: str,
    campaign_id: Optional[str] = None,
    ad_group_id: Optional[str] = None,
    date_range: str = "LAST_7_DAYS",
    status_filter: StatusFilter = "ENABLED",
    include_asset_performance: bool = True,
    sort_by: SortBy = "cost_desc",
    limit: Optional[int] = None,
) -> Dict[str, Any]:
    """Fetch Responsive Search Ad performance with optional per-asset detail.

    Reads from `ad_group_ad` (one row per ad) and optionally joins
    `ad_group_ad_asset_view` to fill `performance_label` / impressions /
    clicks for each individual headline and description. Useful for
    deciding which headlines to keep, which to replace, and producing an
    anti-dupe list for the `ppc-ads-writer` skill before generating new
    creative.
    Search-only: campaigns of other channel types are filtered at the GAQL
    level, and `ad_group_ad.ad.type = 'RESPONSIVE_SEARCH_AD'` is enforced —
    Expanded Text Ads, App ads, etc. are excluded by design.
    Derived metrics (CPA, CPC, conv_rate) are computed in Python.
    Sorting and `limit` are applied in Python after rows are built and
    enriched with asset data.

    If the asset query fails, the main rows are still returned with
    `performance_label=None` and a message is appended to `warnings`
    (graceful degradation). The main query failing raises ToolError.

    Args:
        customer_id: Google Ads customer ID, digits only, no hyphens.
        campaign_id: Optional single campaign ID filter (digits only).
        ad_group_id: Optional single ad group ID filter (digits only). If
            both `campaign_id` and `ad_group_id` are provided, the ad group
            must belong to the campaign — otherwise the result is empty.
        date_range: Either a Google Ads preset (LAST_7_DAYS, LAST_30_DAYS,
            THIS_MONTH, LAST_MONTH, etc.) or a custom range in the form
            'YYYY-MM-DD,YYYY-MM-DD'. Defaults to 'LAST_7_DAYS'.
        status_filter: 'ENABLED' (default — only ads currently serving),
            'PAUSED', or 'ALL' (no status filter, includes REMOVED).
        include_asset_performance: If True (default), runs a second GAQL
            query against `ad_group_ad_asset_view` and merges per-asset
            performance_label / impressions / clicks into each headline
            and description.
        sort_by: 'cost_desc' (default), 'impressions_desc', 'clicks_desc',
            'conversions_desc'. Applied to ad-level totals (not per asset).
        limit: Optional positive integer — take the top N rows after
            sorting. None means no limit.

    Returns:
        Dict with: customer_id, campaign_id, ad_group_id, date_range,
        status_filter, include_asset_performance, sort_by, limit,
        total_rows, query (main GAQL), asset_query (or None), warnings
        (list of str — empty if everything succeeded), rows. Each row
        contains campaign_id, campaign_name, ad_group_id, ad_group_name,
        ad_id, and nested objects: ad {type, status, approval_status,
        ad_strength, headlines[], descriptions[], path1, path2,
        final_url}, volume {impressions, clicks, cost_micros},
        conversions {conversions, conversion_value, all_conversions,
        all_conversions_value}, performance {cpa, cpc_avg, ctr,
        conv_rate}.
    """

    # ---- 1. Validate scalar inputs ----
    date_clause = _build_date_clause(date_range)
    status_clause = _build_status_clause(status_filter)
    campaign_id_norm = _validate_id(campaign_id, "campaign_id")
    ad_group_id_norm = _validate_id(ad_group_id, "ad_group_id")
    limit_norm = _validate_limit(limit)
    # sort_by валідується пізніше у _sort_rows.

    # ---- 2. Build main SELECT ----
    select_fields = [
        "campaign.id",
        "campaign.name",
        "ad_group.id",
        "ad_group.name",
        "ad_group_ad.ad.id",
        "ad_group_ad.ad.type",
        "ad_group_ad.status",
        "ad_group_ad.ad_strength",
        "ad_group_ad.policy_summary.approval_status",
        "ad_group_ad.ad.responsive_search_ad.headlines",
        "ad_group_ad.ad.responsive_search_ad.descriptions",
        "ad_group_ad.ad.responsive_search_ad.path1",
        "ad_group_ad.ad.responsive_search_ad.path2",
        "ad_group_ad.ad.final_urls",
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

    # ---- 3. Build main WHERE ----
    where_parts = [
        f"segments.date {date_clause}",
        "campaign.advertising_channel_type = 'SEARCH'",
        "ad_group_ad.ad.type = 'RESPONSIVE_SEARCH_AD'",
    ]
    if status_clause is not None:
        where_parts.append(status_clause)
    if campaign_id_norm is not None:
        where_parts.append(f"campaign.id = {campaign_id_norm}")
    if ad_group_id_norm is not None:
        where_parts.append(f"ad_group.id = {ad_group_id_norm}")

    query = (
        "SELECT " + ", ".join(select_fields) + " "
        "FROM ad_group_ad "
        "WHERE " + " AND ".join(where_parts) + " "
        "PARAMETERS omit_unselected_resource_names=true"
    )

    # ---- 4. Execute main query ----
    service = utils.get_googleads_service("GoogleAdsService")
    rows: List[Dict[str, Any]] = []
    try:
        stream = service.search_stream(
            customer_id=customer_id, query=query,
        )
        for batch in stream:
            for row in batch.results:
                rows.append(_build_main_row(row))
    except GoogleAdsException as ex:
        errs = [
            f"Google Ads API Error: {e.message}" for e in ex.failure.errors
        ]
        raise ToolError(
            f"Request ID: {ex.request_id}\n" + "\n".join(errs)
        )

    # ---- 5. Asset performance (optional) ----
    warnings: List[str] = []
    asset_query: Optional[str] = None

    if include_asset_performance and rows:
        asset_select_fields = [
            "ad_group_ad.ad.id",
            "ad_group_ad_asset_view.field_type",
            "ad_group_ad_asset_view.performance_label",
            "asset.id",
            "asset.text_asset.text",
            "metrics.impressions",
            "metrics.clicks",
        ]
        asset_where_parts = [
            f"segments.date {date_clause}",
            "campaign.advertising_channel_type = 'SEARCH'",
            "ad_group_ad.ad.type = 'RESPONSIVE_SEARCH_AD'",
            "ad_group_ad_asset_view.enabled = TRUE",
            "ad_group_ad_asset_view.field_type IN ('HEADLINE', 'DESCRIPTION')",
        ]
        if campaign_id_norm is not None:
            asset_where_parts.append(f"campaign.id = {campaign_id_norm}")
        if ad_group_id_norm is not None:
            asset_where_parts.append(f"ad_group.id = {ad_group_id_norm}")

        asset_query = (
            "SELECT " + ", ".join(asset_select_fields) + " "
            "FROM ad_group_ad_asset_view "
            "WHERE " + " AND ".join(asset_where_parts) + " "
            "PARAMETERS omit_unselected_resource_names=true"
        )

        try:
            asset_stream = service.search_stream(
                customer_id=customer_id, query=asset_query,
            )
            asset_index = _build_asset_index(asset_stream)
            for r in rows:
                _merge_assets_into_row(r, asset_index)
        except GoogleAdsException as ex:
            errs = [
                f"Google Ads API Error: {e.message}"
                for e in ex.failure.errors
            ]
            warnings.append(
                "asset_performance_query_failed: "
                f"Request ID: {ex.request_id}; " + "; ".join(errs)
            )

    # ---- 6. Sort ----
    rows = _sort_rows(rows, sort_by)

    # ---- 7. Apply limit ----
    if limit_norm is not None:
        rows = rows[:limit_norm]

    # ---- 8. Return ----
    return {
        "customer_id": customer_id,
        "campaign_id": campaign_id_norm,
        "ad_group_id": ad_group_id_norm,
        "date_range": date_range,
        "status_filter": status_filter,
        "include_asset_performance": include_asset_performance,
        "sort_by": sort_by,
        "limit": limit_norm,
        "total_rows": len(rows),
        "query": query,
        "asset_query": asset_query,
        "warnings": warnings,
        "rows": rows,
    }
