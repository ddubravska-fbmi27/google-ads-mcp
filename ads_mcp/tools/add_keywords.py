# ads_mcp/tools/add_keywords.py
#
# Тул №5. Write-tool. Додає позитивні ключові слова в ad group (Search-only).
#
# Особливості vs add_negative_keywords:
#   - Тільки AD_GROUP scope (без CAMPAIGN).
#   - `negative` не виставляється (дефолт False → позитив).
#   - Optional `cpc_bid_micros` per keyword:
#       * None → bid inherits from ad group (дефолт, рекомендований шлях).
#       * int  → custom bid; у result проставляємо custom_cpc_warning=True.
#         Подвійне підтвердження робиться на Claude-prompt level, не тут.
#   - Auto-batch: > 200 ключів → 200/batch, sequential, агрегований response.
#   - RESOURCE_ALREADY_EXISTS у partial_failure → SKIPPED (не API_FAILED).
#
# Після створення — додати імпорт у ads_mcp/server.py:
#     from ads_mcp.tools import (
#         search, core, get_resource_metadata,
#         add_negative_keywords,
#         get_campaign_performance,
#         get_keyword_performance,
#         get_search_terms_report,
#         add_keywords,
#     )  # noqa: F401

from typing import List, Dict, Any, Optional, Literal

from mcp.types import ToolAnnotations
from fastmcp.exceptions import ToolError
from google.ads.googleads.errors import GoogleAdsException

from ads_mcp.coordinator import mcp
import ads_mcp.utils as utils


MatchType = Literal["EXACT", "PHRASE", "BROAD"]

MAX_KEYWORD_LENGTH = 80
MAX_OPERATIONS_PER_BATCH = 200


# ---------------------------------------------------------------------------
# Helpers (private)
# ---------------------------------------------------------------------------

def _resolve_campaign_id_from_ad_group(
    client, customer_id: str, ad_group_id: str
) -> str:
    """GAQL: ad_group_id → parent campaign_id."""
    ga_service = utils.get_googleads_service("GoogleAdsService")
    query = (
        f"SELECT ad_group.campaign FROM ad_group "
        f"WHERE ad_group.id = {ad_group_id} "
        f"LIMIT 1"
    )
    stream = ga_service.search_stream(customer_id=customer_id, query=query)
    for batch in stream:
        for row in batch.results:
            # row.ad_group.campaign = "customers/<cid>/campaigns/<campaign_id>"
            return row.ad_group.campaign.split("/")[-1]
    raise ToolError(f"Ad group {ad_group_id} not found in customer {customer_id}")


def _get_campaign_channel_type(
    client, customer_id: str, campaign_id: str
) -> str:
    """GAQL: campaign_id → advertising_channel_type as string."""
    ga_service = utils.get_googleads_service("GoogleAdsService")
    query = (
        f"SELECT campaign.advertising_channel_type FROM campaign "
        f"WHERE campaign.id = {campaign_id} "
        f"LIMIT 1"
    )
    stream = ga_service.search_stream(customer_id=customer_id, query=query)
    for batch in stream:
        for row in batch.results:
            return row.campaign.advertising_channel_type.name
    raise ToolError(f"Campaign {campaign_id} not found in customer {customer_id}")


def _is_already_exists_error(err) -> bool:
    """True якщо partial-failure error — це 'criterion already exists'.

    Перевіряє два сигнали:
      1) error_code.mutate_error == RESOURCE_ALREADY_EXISTS  (живий API);
      2) текст повідомлення містить 'already exist'         (фоллбек / моки).
    """
    try:
        ec = err.error_code
        me_name = getattr(getattr(ec, "mutate_error", None), "name", "") or ""
        if me_name == "RESOURCE_ALREADY_EXISTS":
            return True
    except Exception:
        pass
    msg = (getattr(err, "message", "") or "").lower()
    if "already exist" in msg:
        return True
    return False


def _decode_partial_failures(
    client, partial_failure_error
) -> Dict[int, Dict[str, Any]]:
    """partial_failure_error → {operation_index: {"messages": [...], "is_already_exists": bool}}.

    Відрізняє already_exists (→ SKIPPED) від інших partial-failure (→ API_FAILED).
    """
    out: Dict[int, Dict[str, Any]] = {}
    if not partial_failure_error or not partial_failure_error.code:
        return out
    ga_failure_type = client.get_type("GoogleAdsFailure")
    for detail in partial_failure_error.details:
        failure = type(ga_failure_type).deserialize(detail.value)
        for err in failure.errors:
            if not err.location.field_path_elements:
                continue
            op_idx = err.location.field_path_elements[0].index
            slot = out.setdefault(
                op_idx, {"messages": [], "is_already_exists": False}
            )
            slot["messages"].append(err.message)
            if _is_already_exists_error(err):
                slot["is_already_exists"] = True
    return out


def _mk_result(
    input_index: int,
    kw: Dict[str, Any],
    result: str,
    *,
    resource_name: Optional[str] = None,
    criterion_id: Optional[str] = None,
    errors: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Однотипний per-input результат."""
    cpc = kw.get("cpc_bid_micros", None) if isinstance(kw, dict) else None
    return {
        "input_index": input_index,
        "input": kw,
        "result": result,
        "resource_name": resource_name,
        "criterion_id": criterion_id,
        "custom_cpc_warning": cpc is not None,
        "errors": errors or [],
    }


# ---------------------------------------------------------------------------
# Tool
# ---------------------------------------------------------------------------

@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
    )
)
def add_keywords(
    customer_id: str,
    ad_group_id: str,
    keywords: List[Dict[str, Any]],
    validate_only: bool = True,
) -> Dict[str, Any]:
    """Add positive keywords to an ad group (Search-only).

    Pre-flight validates text length (1..80), match_type, and cpc_bid_micros
    type. Rejects the call if the parent campaign is not a SEARCH campaign.
    Auto-batches the payload by 200 operations per mutate call so the Google
    Ads per-request operation limit is never hit. Already-existing keywords
    come back from the API as SKIPPED rather than API_FAILED (idempotent
    re-runs are safe). Any keyword with a non-None cpc_bid_micros gets
    custom_cpc_warning=True in its result so the caller can require an extra
    confirmation step.

    Args:
        customer_id: Google Ads customer ID, digits only, no hyphens.
        ad_group_id: Target ad group ID.
        keywords: List of {"text": str (1..80 chars), "match_type":
            "EXACT" | "PHRASE" | "BROAD", "cpc_bid_micros": int | None}.
            cpc_bid_micros=None (default) → bid inherits from ad group.
        validate_only: If True (default), the API runs all pre-checks and
            returns results without persisting anything. Must be True on the
            first call; flip to False only after explicit user confirmation.

    Returns:
        Dict with: validate_only, customer_id, campaign_id, ad_group_id,
        total, succeeded, failed, skipped, custom_cpc_count, batches,
        results (per-input dicts with input_index, input, result,
        resource_name, criterion_id, custom_cpc_warning, errors).
        Result values: "SUCCESS" | "VALIDATION_FAILED" | "API_FAILED"
        | "SKIPPED".
    """

    # ---- 0. Argument sanity --------------------------------------------
    if not ad_group_id:
        raise ToolError("ad_group_id is required")
    if not keywords:
        raise ToolError("keywords list is empty")

    # ---- 1. Client ------------------------------------------------------
    client = utils._get_googleads_client()

    # ---- 2. Resolve campaign + Search-only check -----------------------
    campaign_id = _resolve_campaign_id_from_ad_group(
        client, customer_id, ad_group_id
    )
    channel_type = _get_campaign_channel_type(
        client, customer_id, campaign_id
    )
    if channel_type != "SEARCH":
        raise ToolError(
            f"Campaign {campaign_id} channel_type={channel_type}; "
            f"add_keywords supports only SEARCH campaigns."
        )

    # ---- 3. Pre-flight: length, match_type, cpc, dup-in-payload --------
    results: List[Optional[Dict[str, Any]]] = [None] * len(keywords)
    seen_payload: set = set()
    valid_indices: List[int] = []
    custom_cpc_count = 0

    for i, kw in enumerate(keywords):
        text = kw.get("text", "") if isinstance(kw, dict) else ""
        mt = kw.get("match_type", "") if isinstance(kw, dict) else ""
        cpc = kw.get("cpc_bid_micros", None) if isinstance(kw, dict) else None

        if not text or len(text) > MAX_KEYWORD_LENGTH:
            results[i] = _mk_result(
                i, kw, "VALIDATION_FAILED",
                errors=[
                    f"text length must be 1..{MAX_KEYWORD_LENGTH}, "
                    f"got {len(text)}"
                ],
            )
            continue
        if mt not in ("EXACT", "PHRASE", "BROAD"):
            results[i] = _mk_result(
                i, kw, "VALIDATION_FAILED",
                errors=[f"invalid match_type: {mt!r}"],
            )
            continue
        if cpc is not None:
            # bool — підклас int у Python, рубаємо явно
            if isinstance(cpc, bool) or not isinstance(cpc, int) or cpc <= 0:
                results[i] = _mk_result(
                    i, kw, "VALIDATION_FAILED",
                    errors=[
                        f"cpc_bid_micros must be a positive int or None, "
                        f"got {cpc!r}"
                    ],
                )
                continue

        key = (text.lower(), mt)
        if key in seen_payload:
            results[i] = _mk_result(
                i, kw, "SKIPPED",
                errors=["duplicate in payload"],
            )
            continue
        seen_payload.add(key)
        valid_indices.append(i)
        if cpc is not None:
            custom_cpc_count += 1

    # ---- 4. Build mutate operations ------------------------------------
    service = utils.get_googleads_service("AdGroupCriterionService")
    ad_group_resource = client.get_service("AdGroupService").ad_group_path(
        customer_id, ad_group_id
    )

    operations = []
    for i in valid_indices:
        kw = keywords[i]
        op = client.get_type("AdGroupCriterionOperation")
        c = op.create
        c.ad_group = ad_group_resource
        c.keyword.text = kw["text"]
        c.keyword.match_type = client.enums.KeywordMatchTypeEnum[kw["match_type"]]
        cpc = kw.get("cpc_bid_micros", None)
        if cpc is not None:
            c.cpc_bid_micros = cpc
        operations.append(op)

    # ---- 5. Auto-batch mutate ------------------------------------------
    batches: List[List[int]] = []  # списки позицій в operations
    if operations:
        cursor = 0
        while cursor < len(operations):
            end = min(cursor + MAX_OPERATIONS_PER_BATCH, len(operations))
            batches.append(list(range(cursor, end)))
            cursor = end

    multi_batch = len(batches) > 1

    for batch_op_positions in batches:
        batch_ops = [operations[k] for k in batch_op_positions]
        try:
            response = service.mutate_ad_group_criteria(
                customer_id=customer_id,
                operations=batch_ops,
                validate_only=validate_only,
                partial_failure=True,
            )
        except GoogleAdsException as ex:
            errs = [
                f"Google Ads API Error: {e.message}" for e in ex.failure.errors
            ]
            if multi_batch:
                # Один батч впав цілком — інші батчі продовжують.
                # Mark усі індекси цього батча як API_FAILED і йдемо далі.
                for local_idx, op_pos in enumerate(batch_op_positions):
                    input_idx = valid_indices[op_pos]
                    results[input_idx] = _mk_result(
                        input_idx, keywords[input_idx], "API_FAILED",
                        errors=errs + [f"Request ID: {ex.request_id}"],
                    )
                continue
            # Single-batch — fail loudly як в add_negative_keywords.
            raise ToolError(
                f"Request ID: {ex.request_id}\n" + "\n".join(errs)
            )

        # ---- 6. Розкласти response в per-input results -----------------
        partial_errors_by_op = _decode_partial_failures(
            client, response.partial_failure_error
        )
        for local_idx, op_pos in enumerate(batch_op_positions):
            input_idx = valid_indices[op_pos]
            kw = keywords[input_idx]
            if local_idx in partial_errors_by_op:
                pe = partial_errors_by_op[local_idx]
                bucket = "SKIPPED" if pe["is_already_exists"] else "API_FAILED"
                results[input_idx] = _mk_result(
                    input_idx, kw, bucket,
                    errors=pe["messages"],
                )
            else:
                r = response.results[local_idx]
                rn = r.resource_name
                # adGroupCriteria resource_name: ".../adGroupCriteria/<agid>~<kwid>"
                crit_id = rn.split("~")[-1] if "~" in rn else None
                results[input_idx] = _mk_result(
                    input_idx, kw, "SUCCESS",
                    resource_name=rn,
                    criterion_id=crit_id,
                )

    # ---- 7. Stats + return ---------------------------------------------
    final_results = [r for r in results if r is not None]
    succeeded = sum(1 for r in final_results if r["result"] == "SUCCESS")
    failed = sum(
        1 for r in final_results
        if r["result"] in ("VALIDATION_FAILED", "API_FAILED")
    )
    skipped = sum(1 for r in final_results if r["result"] == "SKIPPED")

    return {
        "validate_only": validate_only,
        "customer_id": customer_id,
        "campaign_id": campaign_id,
        "ad_group_id": ad_group_id,
        "total": len(keywords),
        "succeeded": succeeded,
        "failed": failed,
        "skipped": skipped,
        "custom_cpc_count": custom_cpc_count,
        "batches": len(batches),
        "results": final_results,
    }
