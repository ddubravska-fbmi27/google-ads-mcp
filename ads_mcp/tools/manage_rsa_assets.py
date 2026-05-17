# ads_mcp/tools/manage_rsa_assets.py
#
# Тул №7. Write-tool. Додає/паузить headlines/descriptions у RSA.
# Найскладніший custom tool — 6 pre-flight перевірок зі специки + 3 тригери
# double-confirmation у самому output.
#
# Архітектурні рішення (узгоджені з Daria 17.05.26):
#   • performance_label / clicks_30d приходять у `paused_assets_context`
#     як параметр. №7 НЕ викликає №6 сам. Якщо context порожній і паузимо
#     щось — у warnings летить "performance_context_missing" і тригери
#     B/C пропускаються (тригер A=pinned працює завжди).
#   • Semantic similarity — Jaccard на токенах (lowercase split по
#     пробілу), поріг 0.5 (параметризований). Тільки warning, не блок.
#   • Anti-dupe — порівнюємо нові тексти з ENABLED headlines/descriptions
#     цього RSA + ENABLED у всіх інших RSA тієї ж ad_group. PAUSED і
#     REMOVED ігноруються (реюз з архіву дозволений).
#
# Особливість API: Google Ads НЕ дозволяє per-asset edit у RSA. `mutate_ads`
# з update_mask на `responsive_search_ad.headlines` /
# `responsive_search_ad.descriptions` приймає ВЕСЬ оновлений список —
# "пауза" це фактично видалення з масиву.
#
# Після створення — додати імпорт у ads_mcp/server.py:
#     from ads_mcp.tools import (
#         search, core, get_resource_metadata,
#         add_negative_keywords,
#         get_campaign_performance,
#         get_keyword_performance,
#         get_search_terms_report,
#         add_keywords,
#         get_ads_performance,
#         manage_rsa_assets,
#     )  # noqa: F401

from typing import List, Dict, Any, Optional, Tuple

from mcp.types import ToolAnnotations
from fastmcp.exceptions import ToolError
from google.ads.googleads.errors import GoogleAdsException

from ads_mcp.coordinator import mcp
import ads_mcp.utils as utils


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MAX_HEADLINES = 15
MAX_DESCRIPTIONS = 4
MIN_ACTIVE_HEADLINES = 3
MAX_HEADLINE_LENGTH = 30
MAX_DESCRIPTION_LENGTH = 90
CLICKS_THRESHOLD_30D = 50
DEFAULT_SIMILARITY_THRESHOLD = 0.5

# pinned_field enum name → position int
_PINNED_FIELD_TO_POSITION: Dict[str, int] = {
    "HEADLINE_1": 1, "HEADLINE_2": 2, "HEADLINE_3": 3,
    "DESCRIPTION_1": 1, "DESCRIPTION_2": 2,
}

# Valid `position` values per asset kind
_VALID_HEADLINE_POSITIONS = {None, 1, 2, 3}
_VALID_DESCRIPTION_POSITIONS = {None, 1, 2}


# ---------------------------------------------------------------------------
# Helpers (private)
# ---------------------------------------------------------------------------

def _norm(text: str) -> str:
    """Канонічний ключ для anti-dupe: lowercase + collapsed whitespace."""
    return " ".join((text or "").lower().split())


def _pinned_field_name_to_position(name: str) -> Optional[int]:
    """HEADLINE_1 → 1, UNSPECIFIED/UNKNOWN/'' → None."""
    if not name:
        return None
    return _PINNED_FIELD_TO_POSITION.get(name)


def _jaccard(a: str, b: str) -> float:
    """Jaccard на токенах (lowercase split по пробілу).

    Повертає 0.0 якщо обидва тексти порожні (немає що порівнювати).
    """
    ta = set((a or "").lower().split())
    tb = set((b or "").lower().split())
    if not ta or not tb:
        return 0.0
    inter = ta & tb
    union = ta | tb
    return len(inter) / len(union)


def _find_similar(
    new_text: str,
    existing_texts: List[str],
    threshold: float,
) -> List[Dict[str, Any]]:
    """Список existing-текстів зі схожістю ≥ threshold, відсортований за score desc."""
    matches: List[Dict[str, Any]] = []
    for ex in existing_texts:
        if _norm(ex) == _norm(new_text):
            # Точний збіг обробляється anti-dupe-блоком окремо, не як warning.
            continue
        s = _jaccard(new_text, ex)
        if s >= threshold:
            matches.append({"existing": ex, "similarity": round(s, 3)})
    matches.sort(key=lambda m: m["similarity"], reverse=True)
    return matches


def _fetch_target_ad(
    customer_id: str, ad_id: str, ad_group_id: str,
) -> Dict[str, Any]:
    """Витягує цільовий RSA з його існуючими headlines/descriptions.

    Виконує єдиний GAQL до ad_group_ad. Повертає dict:
      {
        "resource_name": "customers/<cid>/adGroupAds/<agid>~<adid>",
        "campaign_id": "...",
        "ad_group_id": "...",         # для перевірки на consistency з input
        "channel_type": "SEARCH"|...,
        "ad_status": "ENABLED"|...,
        "ad_type": "RESPONSIVE_SEARCH_AD"|...,
        "headlines": [{"text", "position"}, ...],
        "descriptions": [{"text", "position"}, ...],
      }
    Raises ToolError if not found.
    """
    ga = utils.get_googleads_service("GoogleAdsService")
    query = (
        "SELECT campaign.id, campaign.advertising_channel_type, "
        "ad_group.id, "
        "ad_group_ad.resource_name, ad_group_ad.status, "
        "ad_group_ad.ad.type, "
        "ad_group_ad.ad.responsive_search_ad.headlines, "
        "ad_group_ad.ad.responsive_search_ad.descriptions "
        "FROM ad_group_ad "
        f"WHERE ad_group_ad.ad.id = {ad_id} "
        f"AND ad_group.id = {ad_group_id} "
        "LIMIT 1 "
        "PARAMETERS omit_unselected_resource_names=true"
    )
    stream = ga.search_stream(customer_id=customer_id, query=query)
    for batch in stream:
        for row in batch.results:
            rsa = row.ad_group_ad.ad.responsive_search_ad
            headlines = [
                {
                    "text": h.text,
                    "position": _pinned_field_name_to_position(
                        h.pinned_field.name
                    ),
                }
                for h in (rsa.headlines or [])
            ]
            descriptions = [
                {
                    "text": d.text,
                    "position": _pinned_field_name_to_position(
                        d.pinned_field.name
                    ),
                }
                for d in (rsa.descriptions or [])
            ]
            return {
                "resource_name": row.ad_group_ad.resource_name,
                "campaign_id": str(row.campaign.id),
                "ad_group_id": str(row.ad_group.id),
                "channel_type": row.campaign.advertising_channel_type.name,
                "ad_status": row.ad_group_ad.status.name,
                "ad_type": row.ad_group_ad.ad.type_.name,
                "headlines": headlines,
                "descriptions": descriptions,
            }
    raise ToolError(
        f"Ad {ad_id} not found in ad group {ad_group_id} "
        f"(customer {customer_id})."
    )


def _fetch_sibling_assets(
    customer_id: str, ad_group_id: str, exclude_ad_id: str,
) -> Tuple[List[str], List[str]]:
    """Тексти headlines/descriptions з ENABLED RSA-сусідів у тій же групі.

    Повертає кортеж (headlines_texts, descriptions_texts) — без normalize,
    норма робиться на місці використання.
    """
    ga = utils.get_googleads_service("GoogleAdsService")
    query = (
        "SELECT ad_group_ad.ad.id, "
        "ad_group_ad.ad.responsive_search_ad.headlines, "
        "ad_group_ad.ad.responsive_search_ad.descriptions "
        "FROM ad_group_ad "
        f"WHERE ad_group.id = {ad_group_id} "
        f"AND ad_group_ad.ad.id != {exclude_ad_id} "
        "AND ad_group_ad.ad.type = 'RESPONSIVE_SEARCH_AD' "
        "AND ad_group_ad.status = 'ENABLED' "
        "PARAMETERS omit_unselected_resource_names=true"
    )
    headlines: List[str] = []
    descriptions: List[str] = []
    stream = ga.search_stream(customer_id=customer_id, query=query)
    for batch in stream:
        for row in batch.results:
            rsa = row.ad_group_ad.ad.responsive_search_ad
            for h in (rsa.headlines or []):
                if h.text:
                    headlines.append(h.text)
            for d in (rsa.descriptions or []):
                if d.text:
                    descriptions.append(d.text)
    return headlines, descriptions


def _build_asset_proto(client, spec: Dict[str, Any], kind: str):
    """Будує AdTextAsset з text + pinned_field.

    kind: "HEADLINE" або "DESCRIPTION".
    """
    asset = client.get_type("AdTextAsset")
    asset.text = spec["text"]
    pos = spec.get("position")
    if pos is None:
        asset.pinned_field = client.enums.ServedAssetFieldTypeEnum.UNSPECIFIED
    else:
        enum_name = f"{kind}_{pos}"
        asset.pinned_field = client.enums.ServedAssetFieldTypeEnum[enum_name]
    return asset


def _existing_to_proto(client, existing: Dict[str, Any], kind: str):
    """Re-build існуючого asset як proto для replace-списку.

    `existing` має формат {"text": str, "position": int | None} —
    те, що повертає _fetch_target_ad.
    """
    return _build_asset_proto(client, existing, kind)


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
def manage_rsa_assets(
    customer_id: str,
    ad_id: str,
    ad_group_id: str,
    headlines_to_add: Optional[List[Dict[str, Any]]] = None,
    descriptions_to_add: Optional[List[Dict[str, Any]]] = None,
    headlines_to_pause: Optional[List[str]] = None,
    descriptions_to_pause: Optional[List[str]] = None,
    paused_assets_context: Optional[Dict[str, Dict[str, Any]]] = None,
    similarity_threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
    validate_only: bool = True,
) -> Dict[str, Any]:
    """Add or pause headlines and descriptions in a Responsive Search Ad.

    Google Ads API does not support per-asset edits in an RSA. The tool
    rebuilds the full headlines/descriptions arrays — kept existing items
    plus new ones — and pushes a single AdService.mutate_ads call with an
    update_mask on `responsive_search_ad.headlines` and
    `responsive_search_ad.descriptions`. "Pausing" is implemented as removal
    from the array (stateless — restoring requires re-adding).

    Pre-flight (all blocking — ToolError if violated):
        1. Search-only campaign (channel_type must be SEARCH; RSA only).
        2. Slot limits — after the operation: ≤ 15 headlines, ≤ 4
           descriptions.
        3. Min 3 active headlines after operation (Google requirement).
        4. Length — headlines ≤ 30 chars, descriptions ≤ 90 chars.
        5. Anti-dupe — no new text may match an existing ENABLED text in
           this RSA or in any other ENABLED RSA of the same ad group.
        6. Pause list — every text in *_to_pause must currently exist in
           the RSA. Same text in to_pause and to_add → ToolError.

    Semantic similarity (warning only, never blocks): for each new text,
    Jaccard similarity is computed against all existing texts in the RSA;
    matches at or above `similarity_threshold` (default 0.5) are recorded
    in `warnings` so the caller can show them in preview.

    Double-confirmation triggers (3 of 4 from the spec — the 4th, "first
    write on account this session", is tracked by Claude, not this tool):
        A. Pinned asset involved — any position ∈ {1,2,3} in *_to_add OR
           any existing text being paused that was pinned.
        B. Pausing a headline whose `paused_assets_context` entry has
           performance_label == "BEST".
        C. Pausing a headline whose `paused_assets_context` entry has
           clicks_30d > 50.
    If `paused_assets_context` is None or empty while pause operations are
    requested, triggers B and C are silently skipped and
    `performance_context_missing` is appended to warnings.

    Args:
        customer_id: Google Ads customer ID, digits only, no hyphens.
        ad_id: Target RSA ad ID.
        ad_group_id: Parent ad group ID (used for sibling-RSA anti-dupe
            and to validate that the ad really belongs to this group).
        headlines_to_add: List of {"text": str, "position": int | None}.
            position 1/2/3 pins to HEADLINE_1/2/3; None = unpinned (the
            default — Google rotates freely).
        descriptions_to_add: List of {"text": str, "position": int | None}.
            position 1/2 pins to DESCRIPTION_1/2; None = unpinned.
        headlines_to_pause: List of headline texts to remove from the RSA.
            Match is normalized (lowercase + whitespace-collapsed) against
            the current headlines.
        descriptions_to_pause: Same as above, for descriptions.
        paused_assets_context: dict mapping headline text → {"performance_label":
            str | None, "clicks_30d": int}. Source is normally the
            `get_ads_performance` tool over LAST_30_DAYS. Keys are
            normalized the same way as headlines_to_pause.
        similarity_threshold: Jaccard threshold for similarity warnings.
            Default 0.5. Set higher (0.7+) to suppress fewer warnings; 1.0
            disables them effectively.
        validate_only: If True (default), the API runs all pre-checks and
            returns success without persisting anything. Must be True on
            the first call; flip to False only after explicit user
            confirmation.

    Returns:
        Dict with: ad_id, ad_group_id, customer_id, campaign_id,
        validate_only, resource_name, results
        {headlines_added, descriptions_added, headlines_paused,
        descriptions_paused}, new_ad_strength (None for validate_only or
        when no real mutation took place), requires_double_confirmation,
        double_confirmation_reasons (list of trigger codes:
        "pinned_asset_in_add", "pinned_asset_in_pause", "best_label_paused",
        "high_clicks_paused"), warnings (list of dicts/strings — similarity
        matches, missing context), errors (list — always empty on success;
        ToolError is raised on any blocking failure).
    """

    # ---- 0. Argument sanity ---------------------------------------------
    if not customer_id:
        raise ToolError("customer_id is required")
    if not ad_id:
        raise ToolError("ad_id is required")
    if not ad_group_id:
        raise ToolError("ad_group_id is required")

    h_add = headlines_to_add or []
    d_add = descriptions_to_add or []
    h_pause = headlines_to_pause or []
    d_pause = descriptions_to_pause or []

    if not (h_add or d_add or h_pause or d_pause):
        raise ToolError(
            "Nothing to do: all of headlines_to_add, descriptions_to_add, "
            "headlines_to_pause, descriptions_to_pause are empty."
        )

    if not isinstance(similarity_threshold, (int, float)) or \
            isinstance(similarity_threshold, bool):
        raise ToolError(
            f"similarity_threshold must be a number in [0, 1], "
            f"got {similarity_threshold!r}"
        )
    if not (0.0 <= float(similarity_threshold) <= 1.0):
        raise ToolError(
            f"similarity_threshold must be in [0, 1], "
            f"got {similarity_threshold!r}"
        )

    # ---- 1. Pre-flight: structural validation of inputs ----------------
    # Робимо ДО GAQL — щоб явно невалідний payload падав без зайвого
    # API-виклику.
    _validate_specs(h_add, "headline", MAX_HEADLINE_LENGTH,
                    _VALID_HEADLINE_POSITIONS)
    _validate_specs(d_add, "description", MAX_DESCRIPTION_LENGTH,
                    _VALID_DESCRIPTION_POSITIONS)

    for txt in h_pause:
        if not isinstance(txt, str) or not txt.strip():
            raise ToolError(
                f"headlines_to_pause contains an empty/invalid entry: {txt!r}"
            )
    for txt in d_pause:
        if not isinstance(txt, str) or not txt.strip():
            raise ToolError(
                f"descriptions_to_pause contains an empty/invalid entry: {txt!r}"
            )

    # ---- 2. Client ------------------------------------------------------
    client = utils._get_googleads_client()

    # ---- 3. Fetch target ad + Search-only + RSA-only check --------------
    target = _fetch_target_ad(customer_id, ad_id, ad_group_id)
    if target["channel_type"] != "SEARCH":
        raise ToolError(
            f"Campaign {target['campaign_id']} channel_type="
            f"{target['channel_type']}; manage_rsa_assets supports only "
            f"SEARCH campaigns."
        )
    if target["ad_type"] != "RESPONSIVE_SEARCH_AD":
        raise ToolError(
            f"Ad {ad_id} type={target['ad_type']}; manage_rsa_assets "
            f"supports only RESPONSIVE_SEARCH_AD."
        )

    existing_headlines = target["headlines"]   # [{"text","position"}]
    existing_descriptions = target["descriptions"]

    # ---- 4. Pre-flight: pause list matches existing ---------------------
    existing_h_norm = {_norm(h["text"]): h for h in existing_headlines}
    existing_d_norm = {_norm(d["text"]): d for d in existing_descriptions}

    missing_h = [t for t in h_pause if _norm(t) not in existing_h_norm]
    missing_d = [t for t in d_pause if _norm(t) not in existing_d_norm]
    if missing_h or missing_d:
        bits = []
        if missing_h:
            bits.append(f"headlines: {missing_h}")
        if missing_d:
            bits.append(f"descriptions: {missing_d}")
        raise ToolError(
            "Some entries to pause were not found in the ad — "
            + "; ".join(bits)
        )

    # ---- 5. Pre-flight: same text in to_pause and to_add ----------------
    h_add_norm = {_norm(s["text"]) for s in h_add}
    d_add_norm = {_norm(s["text"]) for s in d_add}
    h_pause_norm = {_norm(t) for t in h_pause}
    d_pause_norm = {_norm(t) for t in d_pause}

    overlap_h = h_add_norm & h_pause_norm
    overlap_d = d_add_norm & d_pause_norm
    if overlap_h or overlap_d:
        raise ToolError(
            "Cannot pause and add the same text in one call. "
            f"Headlines overlap: {sorted(overlap_h)}, "
            f"descriptions overlap: {sorted(overlap_d)}."
        )

    # ---- 6. Pre-flight: anti-dupe within this RSA -----------------------
    # Залишені після pause existing-тексти + нові — не повинні дублюватись.
    kept_h_norm = {
        _norm(h["text"]) for h in existing_headlines
        if _norm(h["text"]) not in h_pause_norm
    }
    kept_d_norm = {
        _norm(d["text"]) for d in existing_descriptions
        if _norm(d["text"]) not in d_pause_norm
    }
    dup_h_in_this = h_add_norm & kept_h_norm
    dup_d_in_this = d_add_norm & kept_d_norm
    if dup_h_in_this or dup_d_in_this:
        raise ToolError(
            "Anti-dupe failure: new texts already exist as ENABLED assets "
            "in this ad. "
            f"Headlines: {sorted(dup_h_in_this)}, "
            f"descriptions: {sorted(dup_d_in_this)}."
        )

    # ---- 7. Pre-flight: anti-dupe against sibling RSAs in this ad group -
    sib_h, sib_d = _fetch_sibling_assets(customer_id, ad_group_id, ad_id)
    sib_h_norm = {_norm(t) for t in sib_h}
    sib_d_norm = {_norm(t) for t in sib_d}
    dup_h_sibling = h_add_norm & sib_h_norm
    dup_d_sibling = d_add_norm & sib_d_norm
    if dup_h_sibling or dup_d_sibling:
        raise ToolError(
            "Anti-dupe failure: new texts already exist in other ENABLED "
            f"RSAs of ad group {ad_group_id}. "
            f"Headlines: {sorted(dup_h_sibling)}, "
            f"descriptions: {sorted(dup_d_sibling)}."
        )

    # ---- 8. Pre-flight: slot limits + min-3-active headlines -----------
    new_h_count = (
        len(existing_headlines) - len(h_pause_norm) + len(h_add)
    )
    new_d_count = (
        len(existing_descriptions) - len(d_pause_norm) + len(d_add)
    )

    if new_h_count > MAX_HEADLINES:
        raise ToolError(
            f"Headline slot limit exceeded: would be {new_h_count} / "
            f"{MAX_HEADLINES} after operation. "
            f"Existing {len(existing_headlines)}, "
            f"pausing {len(h_pause_norm)}, adding {len(h_add)}."
        )
    if new_d_count > MAX_DESCRIPTIONS:
        raise ToolError(
            f"Description slot limit exceeded: would be {new_d_count} / "
            f"{MAX_DESCRIPTIONS} after operation. "
            f"Existing {len(existing_descriptions)}, "
            f"pausing {len(d_pause_norm)}, adding {len(d_add)}."
        )

    if new_h_count < MIN_ACTIVE_HEADLINES:
        raise ToolError(
            f"Min-active-headlines violation: would be {new_h_count} "
            f"after operation, Google requires ≥ {MIN_ACTIVE_HEADLINES}."
        )

    # ---- 9. Similarity warnings (м'які) -------------------------------
    warnings: List[Any] = []
    existing_h_texts = [h["text"] for h in existing_headlines]
    existing_d_texts = [d["text"] for d in existing_descriptions]
    sibling_h_texts = sib_h
    sibling_d_texts = sib_d

    def _emit_similarity_warnings(specs, existing_in_ad, existing_in_group, kind):
        for spec in specs:
            new_text = spec["text"]
            similar_local = _find_similar(
                new_text, existing_in_ad, similarity_threshold,
            )
            similar_group = _find_similar(
                new_text, existing_in_group, similarity_threshold,
            )
            if similar_local or similar_group:
                warnings.append({
                    "kind": kind,
                    "warning": "similar_to_existing",
                    "new_text": new_text,
                    "similar_in_ad": similar_local,
                    "similar_in_ad_group": similar_group,
                    "threshold": similarity_threshold,
                })

    _emit_similarity_warnings(
        h_add, existing_h_texts, sibling_h_texts, "headline",
    )
    _emit_similarity_warnings(
        d_add, existing_d_texts, sibling_d_texts, "description",
    )

    # ---- 10. Double-confirmation triggers ------------------------------
    reasons: List[str] = []

    # Trigger A: pinned asset involved
    pinned_in_add = any(
        s.get("position") is not None for s in (h_add + d_add)
    )
    if pinned_in_add:
        reasons.append("pinned_asset_in_add")

    pinned_in_pause = False
    for txt in h_pause:
        existing = existing_h_norm.get(_norm(txt))
        if existing and existing.get("position") is not None:
            pinned_in_pause = True
            break
    if not pinned_in_pause:
        for txt in d_pause:
            existing = existing_d_norm.get(_norm(txt))
            if existing and existing.get("position") is not None:
                pinned_in_pause = True
                break
    if pinned_in_pause:
        reasons.append("pinned_asset_in_pause")

    # Triggers B/C: BEST label or > 50 clicks on a paused headline
    ctx = paused_assets_context or {}
    ctx_norm = {_norm(k): v for k, v in ctx.items()}

    if h_pause and not ctx_norm:
        warnings.append("performance_context_missing")
    else:
        best_paused = False
        high_clicks_paused = False
        for txt in h_pause:
            entry = ctx_norm.get(_norm(txt))
            if not entry:
                continue
            if entry.get("performance_label") == "BEST":
                best_paused = True
            clicks = entry.get("clicks_30d") or 0
            try:
                clicks_int = int(clicks)
            except (TypeError, ValueError):
                clicks_int = 0
            if clicks_int > CLICKS_THRESHOLD_30D:
                high_clicks_paused = True
        if best_paused:
            reasons.append("best_label_paused")
        if high_clicks_paused:
            reasons.append("high_clicks_paused")

    requires_double_confirmation = bool(reasons)

    # ---- 11. Build mutate operation ------------------------------------
    # Whitelist у whitelist: тільки responsive_search_ad.{headlines,descriptions}.
    new_headlines_proto = []
    for h in existing_headlines:
        if _norm(h["text"]) in h_pause_norm:
            continue
        new_headlines_proto.append(_existing_to_proto(client, h, "HEADLINE"))
    for spec in h_add:
        new_headlines_proto.append(_build_asset_proto(client, spec, "HEADLINE"))

    new_descriptions_proto = []
    for d in existing_descriptions:
        if _norm(d["text"]) in d_pause_norm:
            continue
        new_descriptions_proto.append(
            _existing_to_proto(client, d, "DESCRIPTION")
        )
    for spec in d_add:
        new_descriptions_proto.append(
            _build_asset_proto(client, spec, "DESCRIPTION")
        )

    ad_service = utils.get_googleads_service("AdService")
    op = client.get_type("AdOperation")
    op.update.resource_name = target["resource_name"]
    op.update.responsive_search_ad.headlines.extend(new_headlines_proto)
    op.update.responsive_search_ad.descriptions.extend(new_descriptions_proto)
    # Ручний FieldMask — явно фіксуємо whitelist полів, що оновлюються.
    op.update_mask.paths.append("responsive_search_ad.headlines")
    op.update_mask.paths.append("responsive_search_ad.descriptions")

    # ---- 12. Execute mutate --------------------------------------------
    try:
        response = ad_service.mutate_ads(
            customer_id=customer_id,
            operations=[op],
            validate_only=validate_only,
        )
    except GoogleAdsException as ex:
        errs = [
            f"Google Ads API Error: {e.message}" for e in ex.failure.errors
        ]
        raise ToolError(
            f"Request ID: {ex.request_id}\n" + "\n".join(errs)
        )

    resource_name = (
        response.results[0].resource_name if response.results else None
    )

    # ---- 13. Optional: fetch new ad_strength on real mutate ------------
    # validate_only=True не торкається серверного стану — ad_strength не
    # переоцінюється, тому пост-read нічого нового не дасть.
    new_ad_strength: Optional[str] = None
    if not validate_only:
        try:
            ga = utils.get_googleads_service("GoogleAdsService")
            q = (
                "SELECT ad_group_ad.ad_strength FROM ad_group_ad "
                f"WHERE ad_group_ad.ad.id = {ad_id} LIMIT 1"
            )
            stream = ga.search_stream(customer_id=customer_id, query=q)
            for batch in stream:
                for row in batch.results:
                    new_ad_strength = row.ad_group_ad.ad_strength.name
                    break
                if new_ad_strength:
                    break
        except GoogleAdsException:
            # Не валимо успішний mutate через post-read.
            warnings.append("ad_strength_refresh_failed")

    return {
        "customer_id": customer_id,
        "campaign_id": target["campaign_id"],
        "ad_group_id": ad_group_id,
        "ad_id": ad_id,
        "validate_only": validate_only,
        "resource_name": resource_name,
        "results": {
            "headlines_added": len(h_add),
            "descriptions_added": len(d_add),
            "headlines_paused": len(h_pause_norm),
            "descriptions_paused": len(d_pause_norm),
        },
        "new_ad_strength": new_ad_strength,
        "requires_double_confirmation": requires_double_confirmation,
        "double_confirmation_reasons": reasons,
        "warnings": warnings,
        "errors": [],
    }


# ---------------------------------------------------------------------------
# Helpers — input validation
# ---------------------------------------------------------------------------

def _validate_specs(
    specs: List[Dict[str, Any]],
    kind: str,
    max_len: int,
    valid_positions: set,
) -> None:
    """Структурна валідація AssetSpec-ів. kind = 'headline' | 'description'."""
    for i, spec in enumerate(specs):
        if not isinstance(spec, dict):
            raise ToolError(
                f"{kind}_to_add[{i}] must be a dict, got {type(spec).__name__}"
            )
        text = spec.get("text", "")
        if not isinstance(text, str) or not text.strip():
            raise ToolError(
                f"{kind}_to_add[{i}].text must be a non-empty string, "
                f"got {text!r}"
            )
        if len(text) > max_len:
            raise ToolError(
                f"{kind}_to_add[{i}].text length {len(text)} > {max_len}: "
                f"{text!r}"
            )
        pos = spec.get("position", None)
        if pos not in valid_positions:
            raise ToolError(
                f"{kind}_to_add[{i}].position must be one of "
                f"{sorted(p for p in valid_positions if p is not None)} "
                f"or None, got {pos!r}"
            )
