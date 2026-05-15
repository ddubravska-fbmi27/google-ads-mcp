# ads_mcp/tools/add_negative_keywords.py
#
# Етапи 1-4 покриті. Етап 5 (session state) свідомо опущений — обробляється
# на рівні Claude-prompt-а, не в tool-коді (див. README, "Не вирішене").
#
# Після створення — додати імпорт у ads_mcp/server.py:
#     from ads_mcp.tools import search, core, get_resource_metadata, add_negative_keywords  # noqa: F401

from typing import List, Dict, Any, Optional, Literal, Tuple

from mcp.types import ToolAnnotations
from fastmcp.exceptions import ToolError
from google.ads.googleads.errors import GoogleAdsException

from ads_mcp.coordinator import mcp
import ads_mcp.utils as utils


Scope = Literal["AD_GROUP", "CAMPAIGN"]
MatchType = Literal["EXACT", "PHRASE", "BROAD"]

MAX_KEYWORD_LENGTH = 80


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


def _fetch_positive_keywords(
    client, customer_id: str, scope: Scope,
    campaign_id: str, ad_group_id: Optional[str],
) -> List[Tuple[str, str]]:
    """Список активних позитивних keywords у scope як [(text_lower, match_type), ...].

    Для AD_GROUP — тільки в конкретній групі. Для CAMPAIGN — у всіх групах кампанії.
    """
    ga_service = utils.get_googleads_service("GoogleAdsService")
    where = (
        f"ad_group.id = {ad_group_id}"
        if scope == "AD_GROUP"
        else f"campaign.id = {campaign_id}"
    )
    query = (
        "SELECT ad_group_criterion.keyword.text, "
        "ad_group_criterion.keyword.match_type "
        "FROM keyword_view "
        f"WHERE {where} "
        "AND ad_group_criterion.negative = FALSE "
        "AND ad_group_criterion.status = 'ENABLED' "
        "AND ad_group.status = 'ENABLED' "
        "AND campaign.status = 'ENABLED'"
    )
    out: List[Tuple[str, str]] = []
    stream = ga_service.search_stream(customer_id=customer_id, query=query)
    for batch in stream:
        for row in batch.results:
            kw = row.ad_group_criterion.keyword
            out.append((kw.text.lower(), kw.match_type.name))
    return out


def _detect_conflicts(
    negatives: List[Dict[str, str]],
    positives: List[Tuple[str, str]],
) -> List[Dict[str, Any]]:
    """Евристика: чи новий негатив заблокує існуючий позитивний ключ.

    Спрощені правила (warning-only, не блокують операцію):
    - BROAD neg "a b c" → конфлікт з позитивом, у якому всі слова neg присутні.
    - PHRASE neg "a b" → конфлікт з позитивом, у якому фраза neg є підрядком.
    - EXACT neg "a b" → конфлікт з позитивом, чий text дорівнює neg.
    """
    warnings: List[Dict[str, Any]] = []
    for neg in negatives:
        text = neg.get("text", "").lower().strip()
        mt = neg.get("match_type", "")
        if not text:
            continue
        neg_tokens = set(text.split())
        for pos_text, pos_mt in positives:
            blocked = False
            if mt == "EXACT" and pos_text == text:
                blocked = True
            elif mt == "PHRASE" and text in pos_text:
                blocked = True
            elif mt == "BROAD" and neg_tokens.issubset(set(pos_text.split())):
                blocked = True
            if blocked:
                warnings.append({
                    "negative": neg,
                    "blocks_positive": {"text": pos_text, "match_type": pos_mt},
                })
    return warnings


def _decode_partial_failures(
    client, partial_failure_error
) -> Dict[int, List[str]]:
    """response.partial_failure_error → {operation_index: [error_message, ...]}.

    partial_failure_error — це google.rpc.Status з details, кожен detail —
    серіалізований GoogleAdsFailure.
    """
    out: Dict[int, List[str]] = {}
    if not partial_failure_error or not partial_failure_error.code:
        return out
    ga_failure_type = client.get_type("GoogleAdsFailure")
    for detail in partial_failure_error.details:
        failure = type(ga_failure_type).deserialize(detail.value)
        for err in failure.errors:
            if err.location.field_path_elements:
                op_idx = err.location.field_path_elements[0].index
                out.setdefault(op_idx, []).append(err.message)
    return out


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
def add_negative_keywords(
    customer_id: str,
    scope: Scope,
    negatives: List[Dict[str, str]],
    campaign_id: Optional[str] = None,
    ad_group_id: Optional[str] = None,
    validate_only: bool = True,
) -> Dict[str, Any]:
    """Add negative keywords to an ad group or a campaign (Search-only).

    Performs pre-flight validation (length, duplicates), rejects non-Search
    campaigns, warns on conflicts with existing active positive keywords,
    then calls the Google Ads mutate API with partial_failure enabled so
    per-operation errors don't fail the entire batch.

    Args:
        customer_id: Google Ads customer ID, digits only, no hyphens.
        scope: "AD_GROUP" or "CAMPAIGN".
        negatives: List of {"text": str (1..80 chars), "match_type":
            "EXACT" | "PHRASE" | "BROAD"}.
        campaign_id: Required when scope == "CAMPAIGN".
        ad_group_id: Required when scope == "AD_GROUP".
        validate_only: If True (default), the API runs all pre-checks and
            returns results without persisting anything.

    Returns:
        Dict with: validate_only, total, succeeded, failed, skipped,
        warnings (list of detected conflicts with positive keywords),
        results (per-input dicts with input_index, input, result, resource_name,
        errors). Result values: "SUCCESS" | "VALIDATION_FAILED" |
        "API_FAILED" | "SKIPPED".
    """

    # ---- 0. Argument sanity --------------------------------------------
    if scope == "AD_GROUP" and not ad_group_id:
        raise ToolError("ad_group_id is required when scope='AD_GROUP'")
    if scope == "CAMPAIGN" and not campaign_id:
        raise ToolError("campaign_id is required when scope='CAMPAIGN'")
    if not negatives:
        raise ToolError("negatives list is empty")

    # ---- 1. Client ------------------------------------------------------
    client = utils._get_googleads_client()

    # ---- 2. Resolve campaign_id (потрібен і для AD_GROUP — для Search-check) ----
    resolved_campaign_id = campaign_id
    if scope == "AD_GROUP":
        resolved_campaign_id = _resolve_campaign_id_from_ad_group(
            client, customer_id, ad_group_id
        )

    # ---- 3. Search-only check (Етап 4) ---------------------------------
    channel_type = _get_campaign_channel_type(
        client, customer_id, resolved_campaign_id
    )
    if channel_type != "SEARCH":
        raise ToolError(
            f"Campaign {resolved_campaign_id} channel_type={channel_type}; "
            f"add_negative_keywords supports only SEARCH campaigns."
        )

    # ---- 4. Pre-flight: length + duplicates (Етап 2) -------------------
    results: List[Optional[Dict[str, Any]]] = [None] * len(negatives)
    seen_payload: set = set()
    valid_indices: List[int] = []  # індекси в `negatives`, які підуть в API

    for i, neg in enumerate(negatives):
        text = neg.get("text", "")
        mt = neg.get("match_type", "")

        if not text or len(text) > MAX_KEYWORD_LENGTH:
            results[i] = {
                "input_index": i, "input": neg,
                "result": "VALIDATION_FAILED",
                "resource_name": None,
                "errors": [
                    f"text length must be 1..{MAX_KEYWORD_LENGTH}, got {len(text)}"
                ],
            }
            continue
        if mt not in ("EXACT", "PHRASE", "BROAD"):
            results[i] = {
                "input_index": i, "input": neg,
                "result": "VALIDATION_FAILED",
                "resource_name": None,
                "errors": [f"invalid match_type: {mt!r}"],
            }
            continue

        key = (text.lower(), mt)
        if key in seen_payload:
            results[i] = {
                "input_index": i, "input": neg,
                "result": "SKIPPED",
                "resource_name": None,
                "errors": ["duplicate in payload"],
            }
            continue
        seen_payload.add(key)
        valid_indices.append(i)

    # ---- 5. Conflict warnings (Етап 4, warning-only) -------------------
    warnings: List[Dict[str, Any]] = []
    try:
        positives = _fetch_positive_keywords(
            client, customer_id, scope, resolved_campaign_id, ad_group_id
        )
        valid_negatives = [negatives[i] for i in valid_indices]
        warnings = _detect_conflicts(valid_negatives, positives)
    except GoogleAdsException:
        # Конфлікт-чек — heuristic, помилка тут не валить операцію.
        warnings = []

    # ---- 6. Build mutate operations ------------------------------------
    if scope == "AD_GROUP":
        service = utils.get_googleads_service("AdGroupCriterionService")
        parent_resource = client.get_service("AdGroupService").ad_group_path(
            customer_id, ad_group_id
        )
        op_type_name = "AdGroupCriterionOperation"
        parent_field = "ad_group"
        mutate_fn = service.mutate_ad_group_criteria
    else:
        service = utils.get_googleads_service("CampaignCriterionService")
        parent_resource = client.get_service("CampaignService").campaign_path(
            customer_id, campaign_id
        )
        op_type_name = "CampaignCriterionOperation"
        parent_field = "campaign"
        mutate_fn = service.mutate_campaign_criteria

    operations = []
    for i in valid_indices:
        neg = negatives[i]
        op = client.get_type(op_type_name)
        c = op.create
        setattr(c, parent_field, parent_resource)
        c.negative = True
        c.keyword.text = neg["text"]
        c.keyword.match_type = client.enums.KeywordMatchTypeEnum[neg["match_type"]]
        operations.append(op)

    # ---- 7. Mutate з partial_failure -----------------------------------
    if operations:
        try:
            response = mutate_fn(
                customer_id=customer_id,
                operations=operations,
                validate_only=validate_only,
                partial_failure=True,
            )
        except GoogleAdsException as ex:
            errors = [
                f"Google Ads API Error: {e.message}" for e in ex.failure.errors
            ]
            raise ToolError(
                f"Request ID: {ex.request_id}\n" + "\n".join(errors)
            )

        # ---- 8. Розкласти response в per-input results -----------------
        partial_errors_by_op = _decode_partial_failures(
            client, response.partial_failure_error
        )
        for op_idx, input_idx in enumerate(valid_indices):
            if op_idx in partial_errors_by_op:
                results[input_idx] = {
                    "input_index": input_idx,
                    "input": negatives[input_idx],
                    "result": "API_FAILED",
                    "resource_name": None,
                    "errors": partial_errors_by_op[op_idx],
                }
            else:
                r = response.results[op_idx]
                results[input_idx] = {
                    "input_index": input_idx,
                    "input": negatives[input_idx],
                    "result": "SUCCESS",
                    "resource_name": r.resource_name,
                    "errors": [],
                }

    # ---- 9. Stats + return ---------------------------------------------
    final_results = [r for r in results if r is not None]
    succeeded = sum(1 for r in final_results if r["result"] == "SUCCESS")
    failed = sum(
        1 for r in final_results
        if r["result"] in ("VALIDATION_FAILED", "API_FAILED")
    )
    skipped = sum(1 for r in final_results if r["result"] == "SKIPPED")

    return {
        "validate_only": validate_only,
        "scope": scope,
        "customer_id": customer_id,
        "campaign_id": resolved_campaign_id,
        "ad_group_id": ad_group_id,
        "total": len(negatives),
        "succeeded": succeeded,
        "failed": failed,
        "skipped": skipped,
        "warnings": warnings,
        "results": final_results,
    }
