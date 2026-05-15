# tests/tools/add_negative_keywords_test.py
#
# Покриває: pre-flight (length, match_type, duplicates),
# Search-only check, success path (validate_only=True),
# partial_failure (API_FAILED).
#
# Конфлікт-чек тестується тонко — він heuristic, реальні позитиви мокаємо.

from unittest.mock import MagicMock, patch
import pytest

from fastmcp.exceptions import ToolError
from google.ads.googleads.errors import GoogleAdsException

from ads_mcp.tools.add_negative_keywords import add_negative_keywords


# ---------------------------------------------------------------------------
# Test fixtures
# ---------------------------------------------------------------------------

class FakeEnum:
    """Імітує client.enums.KeywordMatchTypeEnum, де ['PHRASE'] повертає об'єкт."""
    def __getitem__(self, key):
        return f"<enum:{key}>"


class FakeKeyword:
    def __init__(self):
        self.text = ""
        self.match_type = None


class FakeCreate:
    def __init__(self):
        self.ad_group = ""
        self.campaign = ""
        self.negative = False
        self.keyword = FakeKeyword()


class FakeOperation:
    def __init__(self):
        self.create = FakeCreate()


class FakeClient:
    """Мінімальний GoogleAdsClient stub."""
    def __init__(self):
        self.enums = MagicMock()
        self.enums.KeywordMatchTypeEnum = FakeEnum()

    def get_type(self, name):
        if name == "GoogleAdsFailure":
            return MagicMock()
        return FakeOperation()

    def get_service(self, name):
        m = MagicMock()
        m.ad_group_path = lambda cid, agid: f"customers/{cid}/adGroups/{agid}"
        m.campaign_path = lambda cid, camp: f"customers/{cid}/campaigns/{camp}"
        return m


def _make_mutate_response(num_success, partial_errors=None):
    """Будує response об'єкт з results і partial_failure_error."""
    response = MagicMock()
    response.results = [
        MagicMock(resource_name=f"customers/123/adGroupCriteria/{i}")
        for i in range(num_success)
    ]
    pf = MagicMock()
    pf.code = 0 if not partial_errors else 1
    pf.details = partial_errors or []
    response.partial_failure_error = pf
    return response


def _make_search_stream(rows):
    """Імітує search_stream як ітератор батчів."""
    batch = MagicMock()
    batch.results = rows
    return [batch]


@pytest.fixture
def mock_utils():
    """Патчить utils в модулі тула."""
    with patch("ads_mcp.tools.add_negative_keywords.utils") as u:
        fake_client = FakeClient()
        u._get_googleads_client.return_value = fake_client

        # GoogleAdsService для GAQL
        ga_service = MagicMock()
        # campaign resolve: ad_group.id → ad_group.campaign
        ag_row = MagicMock()
        ag_row.ad_group.campaign = "customers/123/campaigns/456"
        # channel type: campaign.advertising_channel_type
        ch_row = MagicMock()
        ch_row.campaign.advertising_channel_type.name = "SEARCH"
        # positive keywords: empty by default
        ga_service.search_stream.side_effect = [
            _make_search_stream([ag_row]),     # _resolve_campaign_id_from_ad_group
            _make_search_stream([ch_row]),     # _get_campaign_channel_type
            _make_search_stream([]),           # _fetch_positive_keywords
        ]

        # AdGroupCriterionService для mutate
        crit_service = MagicMock()
        crit_service.mutate_ad_group_criteria.return_value = _make_mutate_response(1)

        u.get_googleads_service.side_effect = lambda name: {
            "GoogleAdsService": ga_service,
            "AdGroupCriterionService": crit_service,
            "CampaignCriterionService": crit_service,
        }[name]

        yield u, fake_client, ga_service, crit_service


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_success_single_negative_ad_group_scope(mock_utils):
    """1 негатив, AD_GROUP, validate_only=True → SUCCESS, resource_name."""
    _, _, _, crit_service = mock_utils
    out = add_negative_keywords(
        customer_id="123",
        scope="AD_GROUP",
        ad_group_id="789",
        negatives=[{"text": "asian massage", "match_type": "PHRASE"}],
    )
    assert out["validate_only"] is True
    assert out["total"] == 1
    assert out["succeeded"] == 1
    assert out["failed"] == 0
    assert out["skipped"] == 0
    assert out["results"][0]["result"] == "SUCCESS"
    assert "adGroupCriteria" in out["results"][0]["resource_name"]
    # validate_only=True i partial_failure=True пробросилися в API
    call_kwargs = crit_service.mutate_ad_group_criteria.call_args.kwargs
    assert call_kwargs["validate_only"] is True
    assert call_kwargs["partial_failure"] is True


def test_empty_text_fails_preflight(mock_utils):
    """text='' → VALIDATION_FAILED, API не викликається."""
    _, _, _, crit_service = mock_utils
    crit_service.mutate_ad_group_criteria.return_value = _make_mutate_response(0)
    out = add_negative_keywords(
        customer_id="123",
        scope="AD_GROUP",
        ad_group_id="789",
        negatives=[{"text": "", "match_type": "PHRASE"}],
    )
    assert out["failed"] == 1
    assert out["results"][0]["result"] == "VALIDATION_FAILED"
    assert "length" in out["results"][0]["errors"][0]
    crit_service.mutate_ad_group_criteria.assert_not_called()


def test_too_long_text_fails_preflight(mock_utils):
    """text > 80 → VALIDATION_FAILED."""
    _, _, _, crit_service = mock_utils
    crit_service.mutate_ad_group_criteria.return_value = _make_mutate_response(0)
    out = add_negative_keywords(
        customer_id="123",
        scope="AD_GROUP",
        ad_group_id="789",
        negatives=[{"text": "x" * 81, "match_type": "PHRASE"}],
    )
    assert out["results"][0]["result"] == "VALIDATION_FAILED"
    crit_service.mutate_ad_group_criteria.assert_not_called()


def test_invalid_match_type_fails_preflight(mock_utils):
    _, _, _, crit_service = mock_utils
    crit_service.mutate_ad_group_criteria.return_value = _make_mutate_response(0)
    out = add_negative_keywords(
        customer_id="123",
        scope="AD_GROUP",
        ad_group_id="789",
        negatives=[{"text": "foo", "match_type": "FUZZY"}],
    )
    assert out["results"][0]["result"] == "VALIDATION_FAILED"
    assert "match_type" in out["results"][0]["errors"][0]


def test_duplicate_in_payload_first_success_second_skipped(mock_utils):
    """Дубль у payload: перший SUCCESS, другий SKIPPED."""
    _, _, _, crit_service = mock_utils
    crit_service.mutate_ad_group_criteria.return_value = _make_mutate_response(1)
    out = add_negative_keywords(
        customer_id="123",
        scope="AD_GROUP",
        ad_group_id="789",
        negatives=[
            {"text": "asian massage", "match_type": "PHRASE"},
            {"text": "ASIAN MASSAGE", "match_type": "PHRASE"},  # case-insensitive dup
        ],
    )
    assert out["succeeded"] == 1
    assert out["skipped"] == 1
    assert out["results"][0]["result"] == "SUCCESS"
    assert out["results"][1]["result"] == "SKIPPED"


def test_non_search_campaign_rejects():
    """Display-кампанія → ToolError, mutate не викликається."""
    with patch("ads_mcp.tools.add_negative_keywords.utils") as u:
        u._get_googleads_client.return_value = FakeClient()
        ga_service = MagicMock()
        ag_row = MagicMock()
        ag_row.ad_group.campaign = "customers/123/campaigns/456"
        ch_row = MagicMock()
        ch_row.campaign.advertising_channel_type.name = "DISPLAY"
        ga_service.search_stream.side_effect = [
            _make_search_stream([ag_row]),
            _make_search_stream([ch_row]),
        ]
        u.get_googleads_service.return_value = ga_service

        with pytest.raises(ToolError, match="SEARCH"):
            add_negative_keywords(
                customer_id="123",
                scope="AD_GROUP",
                ad_group_id="789",
                negatives=[{"text": "x", "match_type": "PHRASE"}],
            )


def test_missing_ad_group_id_for_ad_group_scope():
    with pytest.raises(ToolError, match="ad_group_id"):
        add_negative_keywords(
            customer_id="123",
            scope="AD_GROUP",
            negatives=[{"text": "x", "match_type": "PHRASE"}],
        )


def test_missing_campaign_id_for_campaign_scope():
    with pytest.raises(ToolError, match="campaign_id"):
        add_negative_keywords(
            customer_id="123",
            scope="CAMPAIGN",
            negatives=[{"text": "x", "match_type": "PHRASE"}],
        )


def test_google_ads_exception_raises_tool_error(mock_utils):
    """GoogleAdsException на mutate → ToolError з request_id."""
    _, _, _, crit_service = mock_utils

    # Збираємо failure з одним error-ом
    err = MagicMock()
    err.message = "INVALID_KEYWORD"
    failure = MagicMock()
    failure.errors = [err]

    # Конструюємо реальний GoogleAdsException — щоб except його зловив
    ex = GoogleAdsException(
        error=MagicMock(),
        call=MagicMock(),
        failure=failure,
        request_id="req-abc",
    )
    crit_service.mutate_ad_group_criteria.side_effect = ex

    with pytest.raises(ToolError, match="req-abc"):
        add_negative_keywords(
            customer_id="123",
            scope="AD_GROUP",
            ad_group_id="789",
            negatives=[{"text": "ok", "match_type": "PHRASE"}],
        )


def test_campaign_scope_uses_campaign_service(mock_utils):
    """CAMPAIGN scope → CampaignCriterionService.mutate_campaign_criteria викликаний."""
    u, _, ga_service, crit_service = mock_utils
    # для CAMPAIGN scope перший GAQL — channel_type (не resolve_campaign)
    ch_row = MagicMock()
    ch_row.campaign.advertising_channel_type.name = "SEARCH"
    ga_service.search_stream.side_effect = [
        _make_search_stream([ch_row]),
        _make_search_stream([]),
    ]
    crit_service.mutate_campaign_criteria.return_value = _make_mutate_response(1)

    out = add_negative_keywords(
        customer_id="123",
        scope="CAMPAIGN",
        campaign_id="456",
        negatives=[{"text": "x", "match_type": "PHRASE"}],
    )
    assert out["scope"] == "CAMPAIGN"
    assert out["succeeded"] == 1
    crit_service.mutate_campaign_criteria.assert_called_once()
