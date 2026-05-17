# tests/tools/manage_rsa_assets_test.py
#
# Покриває:
#   * Argument sanity (missing customer_id / ad_id / ad_group_id / nothing-to-do).
#   * Structural validation of AssetSpec — text empty, length > 30/90, bad position.
#   * Search-only / RSA-only check.
#   * Pause-list-matches-existing.
#   * Same-text in to_pause + to_add → ToolError.
#   * Anti-dupe within this RSA.
#   * Anti-dupe against sibling RSAs in this ad group.
#   * Slot limits (15 headlines / 4 descriptions) — over and exactly at.
#   * Min-3-active-headlines violation.
#   * Similarity warnings (Jaccard ≥ 0.5).
#   * Double-confirmation triggers: pinned_in_add, pinned_in_pause,
#     best_label_paused, high_clicks_paused, missing context.
#   * Happy path validate_only=True → results counters + resource_name +
#     update_mask paths + validate_only пробросився.
#   * GoogleAdsException на mutate → ToolError з request_id.
#   * Helpers: _norm, _jaccard, _pinned_field_name_to_position, _find_similar.

from unittest.mock import MagicMock, patch
import pytest

from fastmcp.exceptions import ToolError
from google.ads.googleads.errors import GoogleAdsException

from ads_mcp.tools.manage_rsa_assets import (
    manage_rsa_assets,
    _norm,
    _jaccard,
    _pinned_field_name_to_position,
    _find_similar,
    MAX_HEADLINES,
    MIN_ACTIVE_HEADLINES,
)


# ---------------------------------------------------------------------------
# Test fixtures
# ---------------------------------------------------------------------------

class FakePinnedFieldEnum:
    """Імітує client.enums.ServedAssetFieldTypeEnum.

    Доступ через .UNSPECIFIED і ['HEADLINE_1'] повертає унікальний sentinel.
    """
    UNSPECIFIED = "<enum:UNSPECIFIED>"

    def __getitem__(self, key):
        return f"<enum:{key}>"


class FakeAdTextAsset:
    """Імітує AdTextAsset proto."""
    def __init__(self):
        self.text = ""
        self.pinned_field = None


class FakeRSA:
    """proto-like: .headlines / .descriptions як list з .extend()."""
    def __init__(self):
        self.headlines = []
        self.descriptions = []


class FakeUpdateMask:
    def __init__(self):
        self.paths = []


class FakeUpdate:
    def __init__(self):
        self.resource_name = ""
        self.responsive_search_ad = FakeRSA()


class FakeAdOperation:
    def __init__(self):
        self.update = FakeUpdate()
        self.update_mask = FakeUpdateMask()


class FakeClient:
    """Мінімальний GoogleAdsClient stub."""
    def __init__(self):
        self.enums = MagicMock()
        self.enums.ServedAssetFieldTypeEnum = FakePinnedFieldEnum()
        self.last_operation: FakeAdOperation = None  # для перевірки в тесті

    def get_type(self, name):
        if name == "AdTextAsset":
            return FakeAdTextAsset()
        if name == "AdOperation":
            op = FakeAdOperation()
            self.last_operation = op
            return op
        return MagicMock()

    def get_service(self, name):
        return MagicMock()


def _make_asset(text, pinned="UNSPECIFIED"):
    a = MagicMock()
    a.text = text
    a.pinned_field.name = pinned
    return a


def _make_target_row(
    campaign_id=1234567890,
    channel_type="SEARCH",
    ad_group_id=9876543210,
    ad_id=55667788,
    resource_name=None,
    ad_status="ENABLED",
    ad_type="RESPONSIVE_SEARCH_AD",
    headlines=None,
    descriptions=None,
):
    if resource_name is None:
        resource_name = (
            f"customers/123/adGroupAds/{ad_group_id}~{ad_id}"
        )
    if headlines is None:
        headlines = [
            _make_asset("Top Asian Dating Sites", "HEADLINE_1"),
            _make_asset("Meet Asian Women", "UNSPECIFIED"),
            _make_asset("Find Your Match", "UNSPECIFIED"),
            _make_asset("Real Reviews", "UNSPECIFIED"),
        ]
    if descriptions is None:
        descriptions = [
            _make_asset("Compare top Asian dating sites with real reviews."),
        ]

    row = MagicMock()
    row.campaign.id = campaign_id
    row.campaign.advertising_channel_type.name = channel_type
    row.ad_group.id = ad_group_id
    row.ad_group_ad.resource_name = resource_name
    row.ad_group_ad.status.name = ad_status
    row.ad_group_ad.ad.type_.name = ad_type
    row.ad_group_ad.ad.responsive_search_ad.headlines = headlines
    row.ad_group_ad.ad.responsive_search_ad.descriptions = descriptions
    return row


def _make_sibling_row(ad_id, headlines=None, descriptions=None):
    """Рядок для другого GAQL — sibling assets."""
    if headlines is None:
        headlines = []
    if descriptions is None:
        descriptions = []
    row = MagicMock()
    row.ad_group_ad.ad.id = ad_id
    row.ad_group_ad.ad.responsive_search_ad.headlines = headlines
    row.ad_group_ad.ad.responsive_search_ad.descriptions = descriptions
    return row


def _make_stream(rows):
    batch = MagicMock()
    batch.results = rows
    return [batch]


def _make_mutate_response(resource_name="customers/123/ads/55667788"):
    response = MagicMock()
    result = MagicMock()
    result.resource_name = resource_name
    response.results = [result]
    return response


@pytest.fixture
def mock_utils():
    """Стандартний фікстур: target ad знайдено, sibling assets порожні,
    mutate повертає 1 success.
    """
    with patch("ads_mcp.tools.manage_rsa_assets.utils") as u:
        fake_client = FakeClient()
        u._get_googleads_client.return_value = fake_client

        ga_service = MagicMock()
        # 1-й виклик — target ad; 2-й — sibling assets
        ga_service.search_stream.side_effect = [
            _make_stream([_make_target_row()]),
            _make_stream([]),
        ]

        ad_service = MagicMock()
        ad_service.mutate_ads.return_value = _make_mutate_response()

        u.get_googleads_service.side_effect = lambda name: {
            "GoogleAdsService": ga_service,
            "AdService": ad_service,
        }[name]

        yield u, fake_client, ga_service, ad_service


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

def test_norm_collapses_whitespace_and_lowercases():
    assert _norm("  Meet  Asian Women  ") == "meet asian women"
    assert _norm("MEET ASIAN WOMEN") == "meet asian women"
    assert _norm("") == ""
    assert _norm(None) == ""


def test_jaccard_basic():
    # 'Meet Asian Women' vs 'Meet Asian Ladies' → 2/4 = 0.5
    assert _jaccard("Meet Asian Women", "Meet Asian Ladies") == 0.5


def test_jaccard_identical_is_one():
    assert _jaccard("asian dating", "Asian Dating") == 1.0


def test_jaccard_empty_is_zero():
    assert _jaccard("", "asian") == 0.0
    assert _jaccard("asian", "") == 0.0


def test_jaccard_disjoint_is_zero():
    assert _jaccard("cheap shoes", "fast cars") == 0.0


def test_pinned_field_name_mapping():
    assert _pinned_field_name_to_position("HEADLINE_1") == 1
    assert _pinned_field_name_to_position("HEADLINE_3") == 3
    assert _pinned_field_name_to_position("DESCRIPTION_2") == 2
    assert _pinned_field_name_to_position("UNSPECIFIED") is None
    assert _pinned_field_name_to_position("UNKNOWN") is None
    assert _pinned_field_name_to_position("") is None


def test_find_similar_excludes_exact_match_and_sorts():
    """Точний збіг анти-dupe-блок обробить окремо — _find_similar його не повертає."""
    matches = _find_similar(
        "Meet Asian Women",
        ["Meet Asian Ladies", "Cheap Shoes", "Meet Asian Women"],
        threshold=0.5,
    )
    assert len(matches) == 1
    assert matches[0]["existing"] == "Meet Asian Ladies"
    assert matches[0]["similarity"] == 0.5


def test_find_similar_returns_empty_below_threshold():
    matches = _find_similar(
        "Premium Dating Site",
        ["Cheap Shoes", "Fast Cars"],
        threshold=0.5,
    )
    assert matches == []


# ---------------------------------------------------------------------------
# Argument sanity
# ---------------------------------------------------------------------------

def test_missing_customer_id_raises():
    with pytest.raises(ToolError, match="customer_id"):
        manage_rsa_assets(
            customer_id="", ad_id="1", ad_group_id="2",
            headlines_to_add=[{"text": "x", "position": None}],
        )


def test_missing_ad_id_raises():
    with pytest.raises(ToolError, match="ad_id"):
        manage_rsa_assets(
            customer_id="123", ad_id="", ad_group_id="2",
            headlines_to_add=[{"text": "x", "position": None}],
        )


def test_missing_ad_group_id_raises():
    with pytest.raises(ToolError, match="ad_group_id"):
        manage_rsa_assets(
            customer_id="123", ad_id="1", ad_group_id="",
            headlines_to_add=[{"text": "x", "position": None}],
        )


def test_nothing_to_do_raises():
    """Усі чотири списки порожні → ToolError."""
    with pytest.raises(ToolError, match="Nothing to do"):
        manage_rsa_assets(
            customer_id="123", ad_id="1", ad_group_id="2",
        )


def test_invalid_similarity_threshold_raises():
    with pytest.raises(ToolError, match="similarity_threshold"):
        manage_rsa_assets(
            customer_id="123", ad_id="1", ad_group_id="2",
            headlines_to_add=[{"text": "x", "position": None}],
            similarity_threshold=1.5,
        )


# ---------------------------------------------------------------------------
# Structural validation
# ---------------------------------------------------------------------------

def test_headline_text_too_long_raises(mock_utils):
    """31 символ → ToolError, GAQL навіть не викликається."""
    _, _, ga, ad = mock_utils
    with pytest.raises(ToolError, match="length"):
        manage_rsa_assets(
            customer_id="123", ad_id="55667788", ad_group_id="9876543210",
            headlines_to_add=[{"text": "x" * 31, "position": None}],
        )
    ga.search_stream.assert_not_called()
    ad.mutate_ads.assert_not_called()


def test_description_text_too_long_raises(mock_utils):
    _, _, ga, _ = mock_utils
    with pytest.raises(ToolError, match="length"):
        manage_rsa_assets(
            customer_id="123", ad_id="55667788", ad_group_id="9876543210",
            descriptions_to_add=[{"text": "y" * 91, "position": None}],
        )
    ga.search_stream.assert_not_called()


def test_empty_text_raises(mock_utils):
    _, _, ga, _ = mock_utils
    with pytest.raises(ToolError, match="non-empty"):
        manage_rsa_assets(
            customer_id="123", ad_id="55667788", ad_group_id="9876543210",
            headlines_to_add=[{"text": "", "position": None}],
        )
    ga.search_stream.assert_not_called()


def test_invalid_headline_position_raises(mock_utils):
    """position=5 (only 1/2/3 allowed for headlines) → ToolError."""
    _, _, ga, _ = mock_utils
    with pytest.raises(ToolError, match="position"):
        manage_rsa_assets(
            customer_id="123", ad_id="55667788", ad_group_id="9876543210",
            headlines_to_add=[{"text": "ok", "position": 5}],
        )
    ga.search_stream.assert_not_called()


def test_invalid_description_position_raises(mock_utils):
    """position=3 для description (only 1/2) → ToolError."""
    _, _, ga, _ = mock_utils
    with pytest.raises(ToolError, match="position"):
        manage_rsa_assets(
            customer_id="123", ad_id="55667788", ad_group_id="9876543210",
            descriptions_to_add=[{"text": "ok", "position": 3}],
        )
    ga.search_stream.assert_not_called()


def test_empty_string_in_pause_list_raises(mock_utils):
    _, _, ga, _ = mock_utils
    with pytest.raises(ToolError, match="headlines_to_pause"):
        manage_rsa_assets(
            customer_id="123", ad_id="55667788", ad_group_id="9876543210",
            headlines_to_pause=["   "],
        )
    ga.search_stream.assert_not_called()


# ---------------------------------------------------------------------------
# Search-only / RSA-only
# ---------------------------------------------------------------------------

def test_non_search_campaign_rejects():
    """channel_type=DISPLAY → ToolError, mutate не викликається."""
    with patch("ads_mcp.tools.manage_rsa_assets.utils") as u:
        u._get_googleads_client.return_value = FakeClient()
        ga = MagicMock()
        ga.search_stream.side_effect = [
            _make_stream([_make_target_row(channel_type="DISPLAY")]),
        ]
        ad_service = MagicMock()
        u.get_googleads_service.side_effect = lambda n: {
            "GoogleAdsService": ga, "AdService": ad_service,
        }[n]

        with pytest.raises(ToolError, match="SEARCH"):
            manage_rsa_assets(
                customer_id="123", ad_id="55667788", ad_group_id="9876543210",
                headlines_to_add=[{"text": "ok", "position": None}],
            )
        ad_service.mutate_ads.assert_not_called()


def test_non_rsa_ad_rejects():
    """ad_type=EXPANDED_TEXT_AD → ToolError."""
    with patch("ads_mcp.tools.manage_rsa_assets.utils") as u:
        u._get_googleads_client.return_value = FakeClient()
        ga = MagicMock()
        ga.search_stream.side_effect = [
            _make_stream([_make_target_row(ad_type="EXPANDED_TEXT_AD")]),
        ]
        ad_service = MagicMock()
        u.get_googleads_service.side_effect = lambda n: {
            "GoogleAdsService": ga, "AdService": ad_service,
        }[n]

        with pytest.raises(ToolError, match="RESPONSIVE_SEARCH_AD"):
            manage_rsa_assets(
                customer_id="123", ad_id="55667788", ad_group_id="9876543210",
                headlines_to_add=[{"text": "ok", "position": None}],
            )


def test_ad_not_found_raises():
    """Порожній результат → ToolError 'not found'."""
    with patch("ads_mcp.tools.manage_rsa_assets.utils") as u:
        u._get_googleads_client.return_value = FakeClient()
        ga = MagicMock()
        ga.search_stream.side_effect = [_make_stream([])]
        u.get_googleads_service.return_value = ga
        with pytest.raises(ToolError, match="not found"):
            manage_rsa_assets(
                customer_id="123", ad_id="55667788", ad_group_id="9876543210",
                headlines_to_add=[{"text": "ok", "position": None}],
            )


# ---------------------------------------------------------------------------
# Pause-list-matches-existing
# ---------------------------------------------------------------------------

def test_pause_missing_in_existing_raises(mock_utils):
    """Паузимо те, чого нема в RSA → ToolError 'not found in the ad'."""
    _, _, _, ad = mock_utils
    with pytest.raises(ToolError, match="not found in the ad"):
        manage_rsa_assets(
            customer_id="123", ad_id="55667788", ad_group_id="9876543210",
            headlines_to_pause=["This Headline Does Not Exist"],
        )
    ad.mutate_ads.assert_not_called()


def test_overlap_in_pause_and_add_raises(mock_utils):
    """Той самий текст у to_pause і to_add → ToolError."""
    _, _, _, ad = mock_utils
    with pytest.raises(ToolError, match="pause and add"):
        manage_rsa_assets(
            customer_id="123", ad_id="55667788", ad_group_id="9876543210",
            headlines_to_pause=["Meet Asian Women"],
            headlines_to_add=[{"text": "meet asian women", "position": None}],
        )
    ad.mutate_ads.assert_not_called()


# ---------------------------------------------------------------------------
# Anti-dupe
# ---------------------------------------------------------------------------

def test_anti_dupe_within_rsa_raises(mock_utils):
    """Новий текст вже існує як ENABLED у цьому RSA → ToolError."""
    _, _, _, ad = mock_utils
    with pytest.raises(ToolError, match="exist as ENABLED assets"):
        manage_rsa_assets(
            customer_id="123", ad_id="55667788", ad_group_id="9876543210",
            # "Find Your Match" вже є в існуючих headlines
            headlines_to_add=[{"text": "Find Your Match", "position": None}],
        )
    ad.mutate_ads.assert_not_called()


def test_anti_dupe_against_sibling_rsa_raises():
    """Новий текст є у sibling-RSA тієї ж групи → ToolError."""
    with patch("ads_mcp.tools.manage_rsa_assets.utils") as u:
        u._get_googleads_client.return_value = FakeClient()
        ga = MagicMock()
        ga.search_stream.side_effect = [
            _make_stream([_make_target_row()]),
            _make_stream([
                _make_sibling_row(
                    ad_id=99999,
                    headlines=[_make_asset("Sibling Headline")],
                ),
            ]),
        ]
        ad_service = MagicMock()
        u.get_googleads_service.side_effect = lambda n: {
            "GoogleAdsService": ga, "AdService": ad_service,
        }[n]

        with pytest.raises(ToolError, match="other ENABLED"):
            manage_rsa_assets(
                customer_id="123", ad_id="55667788", ad_group_id="9876543210",
                headlines_to_add=[
                    {"text": "Sibling Headline", "position": None},
                ],
            )
        ad_service.mutate_ads.assert_not_called()


# ---------------------------------------------------------------------------
# Slot limits / min-3-active
# ---------------------------------------------------------------------------

def test_slot_limit_headlines_exceeded():
    """RSA з 14 headlines + 2 add → 16, ліміт 15 → ToolError."""
    with patch("ads_mcp.tools.manage_rsa_assets.utils") as u:
        u._get_googleads_client.return_value = FakeClient()
        ga = MagicMock()
        headlines = [
            _make_asset(f"Headline {i}") for i in range(14)
        ]
        ga.search_stream.side_effect = [
            _make_stream([_make_target_row(headlines=headlines)]),
            _make_stream([]),
        ]
        ad_service = MagicMock()
        u.get_googleads_service.side_effect = lambda n: {
            "GoogleAdsService": ga, "AdService": ad_service,
        }[n]

        with pytest.raises(ToolError, match="slot limit"):
            manage_rsa_assets(
                customer_id="123", ad_id="55667788", ad_group_id="9876543210",
                headlines_to_add=[
                    {"text": "New A", "position": None},
                    {"text": "New B", "position": None},
                ],
            )
        ad_service.mutate_ads.assert_not_called()


def test_slot_limit_descriptions_exceeded():
    """RSA з 4 descriptions + 1 add → 5, ліміт 4 → ToolError."""
    with patch("ads_mcp.tools.manage_rsa_assets.utils") as u:
        u._get_googleads_client.return_value = FakeClient()
        ga = MagicMock()
        descriptions = [_make_asset(f"Desc {i}") for i in range(4)]
        ga.search_stream.side_effect = [
            _make_stream([
                _make_target_row(descriptions=descriptions),
            ]),
            _make_stream([]),
        ]
        ad_service = MagicMock()
        u.get_googleads_service.side_effect = lambda n: {
            "GoogleAdsService": ga, "AdService": ad_service,
        }[n]

        with pytest.raises(ToolError, match="slot limit"):
            manage_rsa_assets(
                customer_id="123", ad_id="55667788", ad_group_id="9876543210",
                descriptions_to_add=[{"text": "New desc", "position": None}],
            )


def test_min_3_active_headlines_violation():
    """RSA з 3 headlines, паузимо 1 → лишається 2 → ToolError 'Min-active'."""
    with patch("ads_mcp.tools.manage_rsa_assets.utils") as u:
        u._get_googleads_client.return_value = FakeClient()
        ga = MagicMock()
        headlines = [
            _make_asset("H1"), _make_asset("H2"), _make_asset("H3"),
        ]
        ga.search_stream.side_effect = [
            _make_stream([_make_target_row(headlines=headlines)]),
            _make_stream([]),
        ]
        ad_service = MagicMock()
        u.get_googleads_service.side_effect = lambda n: {
            "GoogleAdsService": ga, "AdService": ad_service,
        }[n]

        with pytest.raises(ToolError, match="Min-active"):
            manage_rsa_assets(
                customer_id="123", ad_id="55667788", ad_group_id="9876543210",
                headlines_to_pause=["H1"],
            )


def test_slot_limit_constants_sanity():
    """Дзеркало значень — щоб ніхто випадково не змінив без думки."""
    assert MAX_HEADLINES == 15
    assert MIN_ACTIVE_HEADLINES == 3


# ---------------------------------------------------------------------------
# Similarity warnings
# ---------------------------------------------------------------------------

def test_similarity_warning_emitted_for_synonym(mock_utils):
    """Нова 'Meet Asian Ladies' ↔ existing 'Meet Asian Women' Jaccard 0.5 → warning."""
    _, _, _, _ = mock_utils
    out = manage_rsa_assets(
        customer_id="123", ad_id="55667788", ad_group_id="9876543210",
        headlines_to_add=[{"text": "Meet Asian Ladies", "position": None}],
    )
    sim_warns = [w for w in out["warnings"] if isinstance(w, dict)]
    assert any(
        w.get("warning") == "similar_to_existing"
        and w["new_text"] == "Meet Asian Ladies"
        for w in sim_warns
    )
    matched = next(
        w for w in sim_warns if w["new_text"] == "Meet Asian Ladies"
    )
    assert any(
        m["existing"] == "Meet Asian Women" for m in matched["similar_in_ad"]
    )


def test_no_similarity_warning_for_disjoint_text(mock_utils):
    out = manage_rsa_assets(
        customer_id="123", ad_id="55667788", ad_group_id="9876543210",
        headlines_to_add=[{"text": "Cheap Shoes Online", "position": None}],
    )
    sim_warns = [
        w for w in out["warnings"]
        if isinstance(w, dict) and w.get("warning") == "similar_to_existing"
    ]
    assert sim_warns == []


# ---------------------------------------------------------------------------
# Double-confirmation triggers
# ---------------------------------------------------------------------------

def test_pinned_in_add_triggers_confirmation(mock_utils):
    """position=1 у нового → requires_double_confirmation + reason."""
    out = manage_rsa_assets(
        customer_id="123", ad_id="55667788", ad_group_id="9876543210",
        headlines_to_add=[{"text": "Pinned New HL", "position": 2}],
    )
    assert out["requires_double_confirmation"] is True
    assert "pinned_asset_in_add" in out["double_confirmation_reasons"]


def test_pinned_in_pause_triggers_confirmation(mock_utils):
    """Existing 'Top Asian Dating Sites' має pinned HEADLINE_1 у фікстурі →
    паузимо його, тригер.
    """
    out = manage_rsa_assets(
        customer_id="123", ad_id="55667788", ad_group_id="9876543210",
        # додаємо щось щоб не впасти на min-3 (4 existing - 1 pause + 1 add = 4)
        headlines_to_add=[{"text": "Replacement HL", "position": None}],
        headlines_to_pause=["Top Asian Dating Sites"],
        paused_assets_context={
            "Top Asian Dating Sites": {
                "performance_label": "GOOD", "clicks_30d": 5,
            },
        },
    )
    assert out["requires_double_confirmation"] is True
    assert "pinned_asset_in_pause" in out["double_confirmation_reasons"]


def test_best_label_paused_triggers_confirmation(mock_utils):
    """Паузимо headline з context.performance_label=BEST → тригер."""
    out = manage_rsa_assets(
        customer_id="123", ad_id="55667788", ad_group_id="9876543210",
        headlines_to_add=[{"text": "Replacement", "position": None}],
        headlines_to_pause=["Meet Asian Women"],
        paused_assets_context={
            "Meet Asian Women": {
                "performance_label": "BEST", "clicks_30d": 30,
            },
        },
    )
    assert "best_label_paused" in out["double_confirmation_reasons"]
    assert "high_clicks_paused" not in out["double_confirmation_reasons"]


def test_high_clicks_paused_triggers_confirmation(mock_utils):
    """clicks_30d=247 > 50 → тригер 'high_clicks_paused'."""
    out = manage_rsa_assets(
        customer_id="123", ad_id="55667788", ad_group_id="9876543210",
        headlines_to_add=[{"text": "Replacement", "position": None}],
        headlines_to_pause=["Meet Asian Women"],
        paused_assets_context={
            "Meet Asian Women": {
                "performance_label": "GOOD", "clicks_30d": 247,
            },
        },
    )
    assert "high_clicks_paused" in out["double_confirmation_reasons"]


def test_missing_context_emits_warning_and_skips_b_c(mock_utils):
    """h_pause непорожній + context None → warning + reasons без B/C
    (тригер A може спрацювати на pinned, тому існуючий 'Meet Asian Women'
    обираємо як non-pinned).
    """
    out = manage_rsa_assets(
        customer_id="123", ad_id="55667788", ad_group_id="9876543210",
        headlines_to_add=[{"text": "Replacement", "position": None}],
        headlines_to_pause=["Meet Asian Women"],  # це UNSPECIFIED у фікстурі
    )
    assert "performance_context_missing" in out["warnings"]
    reasons = out["double_confirmation_reasons"]
    assert "best_label_paused" not in reasons
    assert "high_clicks_paused" not in reasons
    # Trigger A теж не повинен спрацювати — Meet Asian Women не pinned,
    # а нова "Replacement" — position=None.
    assert "pinned_asset_in_pause" not in reasons
    assert "pinned_asset_in_add" not in reasons


def test_no_pause_no_context_warning(mock_utils):
    """Якщо нічого не паузимо — performance_context_missing НЕ емітимо."""
    out = manage_rsa_assets(
        customer_id="123", ad_id="55667788", ad_group_id="9876543210",
        headlines_to_add=[{"text": "Brand new HL", "position": None}],
    )
    assert "performance_context_missing" not in out["warnings"]


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------

def test_happy_path_validate_only_returns_counters(mock_utils):
    """1 add headline + 1 pause headline + 1 add description → counters і
    resource_name заповнено, validate_only=True пробросився, update_mask має
    обидва шляхи.
    """
    _, fake_client, ga, ad_service = mock_utils

    out = manage_rsa_assets(
        customer_id="123", ad_id="55667788", ad_group_id="9876543210",
        headlines_to_add=[
            {"text": "New Headline About Dating", "position": None},
        ],
        headlines_to_pause=["Meet Asian Women"],
        descriptions_to_add=[{"text": "New description body.", "position": None}],
        paused_assets_context={
            "Meet Asian Women": {
                "performance_label": "LOW", "clicks_30d": 3,
            },
        },
    )

    assert out["validate_only"] is True
    assert out["customer_id"] == "123"
    assert out["ad_id"] == "55667788"
    assert out["ad_group_id"] == "9876543210"
    assert out["campaign_id"] == "1234567890"
    assert out["resource_name"] == "customers/123/ads/55667788"
    assert out["results"] == {
        "headlines_added": 1,
        "descriptions_added": 0 + 1,
        "headlines_paused": 1,
        "descriptions_paused": 0,
    }
    assert out["new_ad_strength"] is None  # validate_only=True
    assert out["errors"] == []

    # Жодних тригерів — pause non-pinned + LOW + 3 clicks + new unpinned
    assert out["requires_double_confirmation"] is False
    assert out["double_confirmation_reasons"] == []

    # validate_only=True у виклик API
    kwargs = ad_service.mutate_ads.call_args.kwargs
    assert kwargs["validate_only"] is True
    assert len(kwargs["operations"]) == 1

    # update_mask має містити саме наш whitelist
    op = fake_client.last_operation
    assert set(op.update_mask.paths) == {
        "responsive_search_ad.headlines",
        "responsive_search_ad.descriptions",
    }
    # resource_name з target пробросився в update
    assert op.update.resource_name == (
        "customers/123/adGroupAds/9876543210~55667788"
    )

    # Нова кількість headlines в update = (4 existing - 1 pause) + 1 add = 4
    assert len(op.update.responsive_search_ad.headlines) == 4
    # Нова кількість descriptions в update = (1 existing - 0 pause) + 1 add = 2
    assert len(op.update.responsive_search_ad.descriptions) == 2


def test_validate_only_false_passes_through(mock_utils):
    """validate_only=False → параметр летить як False у API."""
    u, _, ga, ad_service = mock_utils
    # Додатковий GAQL для ad_strength refresh (бо validate_only=False)
    ga.search_stream.side_effect = [
        _make_stream([_make_target_row()]),
        _make_stream([]),
        # post-mutate ad_strength refresh
        _make_stream([_strength_row("EXCELLENT")]),
    ]

    out = manage_rsa_assets(
        customer_id="123", ad_id="55667788", ad_group_id="9876543210",
        headlines_to_add=[{"text": "Brand new HL", "position": None}],
        validate_only=False,
    )
    assert out["validate_only"] is False
    kwargs = ad_service.mutate_ads.call_args.kwargs
    assert kwargs["validate_only"] is False
    assert out["new_ad_strength"] == "EXCELLENT"


def _strength_row(name):
    r = MagicMock()
    r.ad_group_ad.ad_strength.name = name
    return r


# ---------------------------------------------------------------------------
# Errors from API
# ---------------------------------------------------------------------------

def test_google_ads_exception_raises_tool_error(mock_utils):
    """GoogleAdsException на mutate_ads → ToolError з request_id."""
    _, _, _, ad_service = mock_utils

    err = MagicMock()
    err.message = "INVALID_AD"
    failure = MagicMock()
    failure.errors = [err]
    ex = GoogleAdsException(
        error=MagicMock(), call=MagicMock(),
        failure=failure, request_id="req-bad-rsa",
    )
    ad_service.mutate_ads.side_effect = ex

    with pytest.raises(ToolError, match="req-bad-rsa"):
        manage_rsa_assets(
            customer_id="123", ad_id="55667788", ad_group_id="9876543210",
            headlines_to_add=[{"text": "Brand new HL", "position": None}],
        )
