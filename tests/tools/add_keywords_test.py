# tests/tools/add_keywords_test.py
#
# Покриває:
#   * Pre-flight: length, match_type, cpc type/value, dup-in-payload.
#   * Search-only check (відмова на DISPLAY).
#   * Happy path (validate_only=True), criterion_id парсінг.
#   * Custom CPC: операція отримує cpc_bid_micros, result має custom_cpc_warning=True,
#     custom_cpc_count рахується.
#   * Auto-batch: 201 ключ → 2 виклики mutate (200 + 1), batches=2 у відповіді.
#   * Partial-failure RESOURCE_ALREADY_EXISTS → SKIPPED (не API_FAILED).
#   * Інший partial-failure → API_FAILED.
#   * GoogleAdsException: single batch → ToolError; multi-batch → soft-fail
#     одного батча, інші продовжують.
#   * Helper _is_already_exists_error (3 кейси).

from unittest.mock import MagicMock, patch
import pytest

from fastmcp.exceptions import ToolError
from google.ads.googleads.errors import GoogleAdsException

from ads_mcp.tools.add_keywords import (
    add_keywords,
    _is_already_exists_error,
)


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
        self.keyword = FakeKeyword()
        self.cpc_bid_micros = None  # стартує None, перевіряємо в тестах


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
        # AdGroupCriterionOperation і будь-яке інше — повертаємо нову операцію
        return FakeOperation()

    def get_service(self, name):
        m = MagicMock()
        m.ad_group_path = lambda cid, agid: f"customers/{cid}/adGroups/{agid}"
        return m


def _make_mutate_response(num_success, partial_errors=None, base_agid="999"):
    """Будує response з results і partial_failure_error.

    resource_name мав би мати формат
    "customers/<cid>/adGroupCriteria/<ad_group_id>~<criterion_id>".
    """
    response = MagicMock()
    response.results = [
        MagicMock(
            resource_name=(
                f"customers/123/adGroupCriteria/{base_agid}~{1000 + i}"
            )
        )
        for i in range(num_success)
    ]
    pf = MagicMock()
    pf.code = 0 if not partial_errors else 1
    pf.details = partial_errors or []
    response.partial_failure_error = pf
    return response


def _make_search_stream(rows):
    batch = MagicMock()
    batch.results = rows
    return [batch]


def _ag_row(campaign_path="customers/123/campaigns/456"):
    r = MagicMock()
    r.ad_group.campaign = campaign_path
    return r


def _ch_row(channel_name="SEARCH"):
    r = MagicMock()
    r.campaign.advertising_channel_type.name = channel_name
    return r


@pytest.fixture
def mock_utils():
    """Стандартний фікстур: AD_GROUP 789 у SEARCH campaign 456, 1 успіх."""
    with patch("ads_mcp.tools.add_keywords.utils") as u:
        fake_client = FakeClient()
        u._get_googleads_client.return_value = fake_client

        ga_service = MagicMock()
        ga_service.search_stream.side_effect = [
            _make_search_stream([_ag_row()]),   # resolve_campaign_id_from_ad_group
            _make_search_stream([_ch_row()]),   # get_campaign_channel_type
        ]
        crit_service = MagicMock()
        crit_service.mutate_ad_group_criteria.return_value = _make_mutate_response(1)

        u.get_googleads_service.side_effect = lambda name: {
            "GoogleAdsService": ga_service,
            "AdGroupCriterionService": crit_service,
        }[name]

        yield u, fake_client, ga_service, crit_service


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------

def test_single_keyword_validate_only_success(mock_utils):
    """1 ключ, validate_only=True → SUCCESS + resource_name + criterion_id."""
    _, _, _, crit_service = mock_utils

    out = add_keywords(
        customer_id="123",
        ad_group_id="789",
        keywords=[{"text": "asian dating sites", "match_type": "EXACT"}],
    )

    assert out["validate_only"] is True
    assert out["customer_id"] == "123"
    assert out["campaign_id"] == "456"
    assert out["ad_group_id"] == "789"
    assert out["total"] == 1
    assert out["succeeded"] == 1
    assert out["failed"] == 0
    assert out["skipped"] == 0
    assert out["custom_cpc_count"] == 0
    assert out["batches"] == 1

    r = out["results"][0]
    assert r["result"] == "SUCCESS"
    assert "adGroupCriteria" in r["resource_name"]
    assert r["criterion_id"] == "1000"  # хвіст ~<id>
    assert r["custom_cpc_warning"] is False
    assert r["errors"] == []

    # validate_only=True i partial_failure=True пробросилися
    kwargs = crit_service.mutate_ad_group_criteria.call_args.kwargs
    assert kwargs["validate_only"] is True
    assert kwargs["partial_failure"] is True
    assert len(kwargs["operations"]) == 1


def test_default_no_custom_cpc_inherits(mock_utils):
    """cpc_bid_micros не задано → жодного custom_cpc_warning, операція без cpc."""
    _, _, _, crit_service = mock_utils

    out = add_keywords(
        customer_id="123", ad_group_id="789",
        keywords=[{"text": "kw", "match_type": "PHRASE"}],
    )
    assert out["custom_cpc_count"] == 0
    assert out["results"][0]["custom_cpc_warning"] is False

    op = crit_service.mutate_ad_group_criteria.call_args.kwargs["operations"][0]
    assert op.create.cpc_bid_micros is None


def test_custom_cpc_flag_and_propagation(mock_utils):
    """cpc_bid_micros=2_000_000 → custom_cpc_warning=True, op.create.cpc_bid_micros=2_000_000."""
    _, _, _, crit_service = mock_utils

    out = add_keywords(
        customer_id="123", ad_group_id="789",
        keywords=[{
            "text": "premium asian dating",
            "match_type": "EXACT",
            "cpc_bid_micros": 2_000_000,
        }],
    )

    assert out["custom_cpc_count"] == 1
    r = out["results"][0]
    assert r["result"] == "SUCCESS"
    assert r["custom_cpc_warning"] is True

    op = crit_service.mutate_ad_group_criteria.call_args.kwargs["operations"][0]
    assert op.create.cpc_bid_micros == 2_000_000


# ---------------------------------------------------------------------------
# Pre-flight failures
# ---------------------------------------------------------------------------

def test_empty_text_validation_failed(mock_utils):
    """text='' → VALIDATION_FAILED, mutate не викликається."""
    _, _, _, crit_service = mock_utils

    out = add_keywords(
        customer_id="123", ad_group_id="789",
        keywords=[{"text": "", "match_type": "PHRASE"}],
    )
    assert out["failed"] == 1
    assert out["results"][0]["result"] == "VALIDATION_FAILED"
    assert "length" in out["results"][0]["errors"][0]
    crit_service.mutate_ad_group_criteria.assert_not_called()


def test_too_long_text_validation_failed(mock_utils):
    """text > 80 → VALIDATION_FAILED."""
    _, _, _, crit_service = mock_utils

    out = add_keywords(
        customer_id="123", ad_group_id="789",
        keywords=[{"text": "x" * 81, "match_type": "PHRASE"}],
    )
    assert out["results"][0]["result"] == "VALIDATION_FAILED"
    crit_service.mutate_ad_group_criteria.assert_not_called()


def test_invalid_match_type_validation_failed(mock_utils):
    _, _, _, crit_service = mock_utils

    out = add_keywords(
        customer_id="123", ad_group_id="789",
        keywords=[{"text": "foo", "match_type": "FUZZY"}],
    )
    assert out["results"][0]["result"] == "VALIDATION_FAILED"
    assert "match_type" in out["results"][0]["errors"][0]
    crit_service.mutate_ad_group_criteria.assert_not_called()


@pytest.mark.parametrize("bad_cpc", [0, -100, "1.50", 1.5, True])
def test_invalid_cpc_validation_failed(mock_utils, bad_cpc):
    """cpc_bid_micros: 0/від'ємне/нечисло/float/bool → VALIDATION_FAILED."""
    _, _, _, crit_service = mock_utils

    out = add_keywords(
        customer_id="123", ad_group_id="789",
        keywords=[{
            "text": "kw", "match_type": "EXACT",
            "cpc_bid_micros": bad_cpc,
        }],
    )
    assert out["results"][0]["result"] == "VALIDATION_FAILED"
    assert "cpc_bid_micros" in out["results"][0]["errors"][0]
    crit_service.mutate_ad_group_criteria.assert_not_called()


def test_duplicate_in_payload_first_success_second_skipped(mock_utils):
    """Дубль text+match_type у payload → перший SUCCESS, другий SKIPPED."""
    _, _, _, crit_service = mock_utils
    crit_service.mutate_ad_group_criteria.return_value = _make_mutate_response(1)

    out = add_keywords(
        customer_id="123", ad_group_id="789",
        keywords=[
            {"text": "asian dating sites", "match_type": "EXACT"},
            {"text": "ASIAN DATING SITES", "match_type": "EXACT"},  # case-insensitive
        ],
    )
    assert out["succeeded"] == 1
    assert out["skipped"] == 1
    assert out["results"][0]["result"] == "SUCCESS"
    assert out["results"][1]["result"] == "SKIPPED"
    # В API пішла лише одна операція
    assert len(
        crit_service.mutate_ad_group_criteria.call_args.kwargs["operations"]
    ) == 1


# ---------------------------------------------------------------------------
# Search-only / resolve errors
# ---------------------------------------------------------------------------

def test_non_search_campaign_rejects():
    """Display-кампанія → ToolError, mutate не викликається."""
    with patch("ads_mcp.tools.add_keywords.utils") as u:
        u._get_googleads_client.return_value = FakeClient()
        ga_service = MagicMock()
        ga_service.search_stream.side_effect = [
            _make_search_stream([_ag_row()]),
            _make_search_stream([_ch_row("DISPLAY")]),
        ]
        u.get_googleads_service.return_value = ga_service

        with pytest.raises(ToolError, match="SEARCH"):
            add_keywords(
                customer_id="123", ad_group_id="789",
                keywords=[{"text": "kw", "match_type": "EXACT"}],
            )


def test_ad_group_not_found_raises():
    """Пустий результат GAQL на ad_group → ToolError."""
    with patch("ads_mcp.tools.add_keywords.utils") as u:
        u._get_googleads_client.return_value = FakeClient()
        ga_service = MagicMock()
        ga_service.search_stream.side_effect = [
            _make_search_stream([]),  # ad_group резолв провалився
        ]
        u.get_googleads_service.return_value = ga_service

        with pytest.raises(ToolError, match="Ad group 789 not found"):
            add_keywords(
                customer_id="123", ad_group_id="789",
                keywords=[{"text": "kw", "match_type": "EXACT"}],
            )


# ---------------------------------------------------------------------------
# Missing args / empty list
# ---------------------------------------------------------------------------

def test_missing_ad_group_id_raises():
    with pytest.raises(ToolError, match="ad_group_id"):
        add_keywords(
            customer_id="123", ad_group_id="",
            keywords=[{"text": "kw", "match_type": "EXACT"}],
        )


def test_empty_keywords_raises():
    with pytest.raises(ToolError, match="empty"):
        add_keywords(
            customer_id="123", ad_group_id="789",
            keywords=[],
        )


# ---------------------------------------------------------------------------
# Auto-batch
# ---------------------------------------------------------------------------

def test_auto_batch_201_keywords_two_mutate_calls(mock_utils):
    """201 валідних ключів → 2 батчі (200 + 1), batches=2 у відповіді."""
    _, _, _, crit_service = mock_utils

    # Перший батч повертає 200 успіхів, другий — 1
    crit_service.mutate_ad_group_criteria.side_effect = [
        _make_mutate_response(200),
        _make_mutate_response(1),
    ]

    keywords = [
        {"text": f"kw{i}", "match_type": "EXACT"} for i in range(201)
    ]
    out = add_keywords(
        customer_id="123", ad_group_id="789",
        keywords=keywords,
    )

    assert out["total"] == 201
    assert out["succeeded"] == 201
    assert out["batches"] == 2
    assert crit_service.mutate_ad_group_criteria.call_count == 2
    # Розмір батчів
    sizes = [
        len(c.kwargs["operations"])
        for c in crit_service.mutate_ad_group_criteria.call_args_list
    ]
    assert sizes == [200, 1]


# ---------------------------------------------------------------------------
# Partial failure mapping
# ---------------------------------------------------------------------------

def test_already_exists_partial_failure_mapped_to_skipped(mock_utils):
    """RESOURCE_ALREADY_EXISTS у partial_failure → SKIPPED, не API_FAILED."""
    _, _, _, crit_service = mock_utils
    crit_service.mutate_ad_group_criteria.return_value = _make_mutate_response(1)

    fake_decode = {
        0: {"messages": ["The keyword already exists in this ad group."],
            "is_already_exists": True}
    }
    with patch(
        "ads_mcp.tools.add_keywords._decode_partial_failures",
        return_value=fake_decode,
    ):
        out = add_keywords(
            customer_id="123", ad_group_id="789",
            keywords=[{"text": "asian dating", "match_type": "EXACT"}],
        )

    assert out["succeeded"] == 0
    assert out["skipped"] == 1
    assert out["failed"] == 0
    assert out["results"][0]["result"] == "SKIPPED"
    assert "already exist" in out["results"][0]["errors"][0].lower()


def test_other_partial_failure_mapped_to_api_failed(mock_utils):
    """Non-already-exists partial-failure → API_FAILED."""
    _, _, _, crit_service = mock_utils
    crit_service.mutate_ad_group_criteria.return_value = _make_mutate_response(1)

    fake_decode = {
        0: {"messages": ["Invalid keyword character"], "is_already_exists": False}
    }
    with patch(
        "ads_mcp.tools.add_keywords._decode_partial_failures",
        return_value=fake_decode,
    ):
        out = add_keywords(
            customer_id="123", ad_group_id="789",
            keywords=[{"text": "weird kw", "match_type": "EXACT"}],
        )

    assert out["failed"] == 1
    assert out["results"][0]["result"] == "API_FAILED"


# ---------------------------------------------------------------------------
# GoogleAdsException paths
# ---------------------------------------------------------------------------

def test_google_ads_exception_single_batch_raises(mock_utils):
    """Single-batch + GoogleAdsException → ToolError з request_id."""
    _, _, _, crit_service = mock_utils

    err = MagicMock()
    err.message = "INVALID_KEYWORD"
    failure = MagicMock()
    failure.errors = [err]
    ex = GoogleAdsException(
        error=MagicMock(), call=MagicMock(),
        failure=failure, request_id="req-abc",
    )
    crit_service.mutate_ad_group_criteria.side_effect = ex

    with pytest.raises(ToolError, match="req-abc"):
        add_keywords(
            customer_id="123", ad_group_id="789",
            keywords=[{"text": "ok", "match_type": "PHRASE"}],
        )


def test_google_ads_exception_multi_batch_soft_fails_one_batch(mock_utils):
    """201 ключ: перший батч падає GoogleAdsException → 200 API_FAILED;
    другий батч успіх → 1 SUCCESS. Загалом тул не raise."""
    _, _, _, crit_service = mock_utils

    err = MagicMock()
    err.message = "QUOTA_ERROR"
    failure = MagicMock()
    failure.errors = [err]
    ex = GoogleAdsException(
        error=MagicMock(), call=MagicMock(),
        failure=failure, request_id="req-xyz",
    )
    crit_service.mutate_ad_group_criteria.side_effect = [
        ex,
        _make_mutate_response(1),
    ]

    keywords = [
        {"text": f"kw{i}", "match_type": "EXACT"} for i in range(201)
    ]
    out = add_keywords(
        customer_id="123", ad_group_id="789",
        keywords=keywords,
    )

    assert out["batches"] == 2
    assert out["succeeded"] == 1
    assert out["failed"] == 200
    # Перевіримо, що error-меседж записаний у result одного з провалених
    sample = next(r for r in out["results"] if r["result"] == "API_FAILED")
    assert any("QUOTA_ERROR" in e for e in sample["errors"])
    assert any("req-xyz" in e for e in sample["errors"])


# ---------------------------------------------------------------------------
# _is_already_exists_error helper
# ---------------------------------------------------------------------------

def test_is_already_exists_via_mutate_error_enum():
    err = MagicMock()
    err.error_code.mutate_error.name = "RESOURCE_ALREADY_EXISTS"
    err.message = ""
    assert _is_already_exists_error(err) is True


def test_is_already_exists_via_message_fallback():
    err = MagicMock()
    # error_code не виставлений як enum — імітуємо реальну ситуацію
    err.error_code.mutate_error.name = "SOMETHING_ELSE"
    err.message = "The keyword already exists in ad group."
    assert _is_already_exists_error(err) is True


def test_is_already_exists_returns_false_for_unrelated():
    err = MagicMock()
    err.error_code.mutate_error.name = "OTHER"
    err.message = "Invalid keyword text"
    assert _is_already_exists_error(err) is False


# ---------------------------------------------------------------------------
# validate_only flag passes through
# ---------------------------------------------------------------------------

def test_validate_only_false_passes_through(mock_utils):
    """Якщо явно validate_only=False — параметр летить в API як False."""
    _, _, _, crit_service = mock_utils

    out = add_keywords(
        customer_id="123", ad_group_id="789",
        keywords=[{"text": "kw", "match_type": "EXACT"}],
        validate_only=False,
    )
    assert out["validate_only"] is False
    kwargs = crit_service.mutate_ad_group_criteria.call_args.kwargs
    assert kwargs["validate_only"] is False
