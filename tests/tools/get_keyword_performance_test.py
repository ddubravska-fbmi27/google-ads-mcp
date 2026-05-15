# tests/tools/get_keyword_performance_test.py
#
# Покриває: GAQL sanity (FROM keyword_view, type=KEYWORD, SEARCH-only),
# date_range parser (preset, custom, invalid, inverted),
# status_filter (ENABLED / PAUSED / ALL — на ad_group_criterion.status),
# campaign_id / ad_group_id фільтри + non-digit валідація,
# nullable поля (cpc_bid_micros, quality_score) — 0 → None,
# derived metrics (cpa=None при 0 conv, cpc=None при 0 cost),
# sort_by всі п'ять варіантів (включно з None-у-хвіст для cpa_asc, qs_asc),
# limit (top-N + валідація),
# empty results, GoogleAdsException → ToolError.

from unittest.mock import MagicMock, patch
import pytest

from fastmcp.exceptions import ToolError
from google.ads.googleads.errors import GoogleAdsException

from ads_mcp.tools.get_keyword_performance import get_keyword_performance


# ---------------------------------------------------------------------------
# Test fixtures
# ---------------------------------------------------------------------------

def _make_row(
    campaign_id=1234567890,
    campaign_name="Asian Search R3",
    ad_group_id=9876543210,
    ad_group_name="Asian — General",
    criterion_id=555000111,
    keyword_text="asian dating sites",
    match_type="PHRASE",
    status="ENABLED",
    cpc_bid_micros=0,           # 0 = inherit з ad group
    quality_score=7,            # 0 = ще не порахований
    impressions=1240,
    clicks=42,
    cost_micros=95_000_000,
    conversions=2.0,
    conversions_value=600.0,
    all_conversions=3.0,
    all_conversions_value=750.0,
    ctr=0.0339,
    average_cpc=2_261_000,
    search_is=0.55,
    lost_budget=0.10,
    lost_rank=0.35,
    top_is=0.70,
    abs_top_is=0.40,
):
    """Будує MagicMock-row, що відповідає proto-plus row з keyword_view."""
    row = MagicMock()
    row.campaign.id = campaign_id
    row.campaign.name = campaign_name
    row.ad_group.id = ad_group_id
    row.ad_group.name = ad_group_name

    row.ad_group_criterion.criterion_id = criterion_id
    row.ad_group_criterion.keyword.text = keyword_text
    row.ad_group_criterion.keyword.match_type.name = match_type
    row.ad_group_criterion.status.name = status
    row.ad_group_criterion.cpc_bid_micros = cpc_bid_micros
    row.ad_group_criterion.quality_info.quality_score = quality_score

    row.metrics.impressions = impressions
    row.metrics.clicks = clicks
    row.metrics.cost_micros = cost_micros
    row.metrics.conversions = conversions
    row.metrics.conversions_value = conversions_value
    row.metrics.all_conversions = all_conversions
    row.metrics.all_conversions_value = all_conversions_value
    row.metrics.ctr = ctr
    row.metrics.average_cpc = average_cpc
    row.metrics.search_impression_share = search_is
    row.metrics.search_budget_lost_impression_share = lost_budget
    row.metrics.search_rank_lost_impression_share = lost_rank
    row.metrics.search_top_impression_share = top_is
    row.metrics.search_absolute_top_impression_share = abs_top_is
    return row


def _make_stream(rows):
    """Імітує search_stream → ітератор батчів з .results."""
    batch = MagicMock()
    batch.results = rows
    return [batch]


@pytest.fixture
def mock_utils():
    """Патчить utils.get_googleads_service у модулі тула."""
    with patch(
        "ads_mcp.tools.get_keyword_performance.utils"
    ) as u:
        ga_service = MagicMock()
        u.get_googleads_service.return_value = ga_service
        yield u, ga_service


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_success_basic_single_keyword(mock_utils):
    """Дефолтні параметри. LAST_7_DAYS, ENABLED, sort cost_desc."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([_make_row()])

    out = get_keyword_performance(customer_id="123")

    assert out["customer_id"] == "123"
    assert out["campaign_id"] is None
    assert out["ad_group_id"] is None
    assert out["date_range"] == "LAST_7_DAYS"
    assert out["status_filter"] == "ENABLED"
    assert out["sort_by"] == "cost_desc"
    assert out["limit"] is None
    assert out["total_rows"] == 1

    row = out["rows"][0]
    assert row["campaign_id"] == "1234567890"
    assert row["campaign_name"] == "Asian Search R3"
    assert row["ad_group_id"] == "9876543210"
    assert row["ad_group_name"] == "Asian — General"
    assert row["criterion_id"] == "555000111"
    assert row["keyword"]["text"] == "asian dating sites"
    assert row["keyword"]["match_type"] == "PHRASE"
    assert row["keyword"]["status"] == "ENABLED"
    assert row["keyword"]["cpc_bid_micros"] is None   # 0 → inherit
    assert row["quality"]["quality_score"] == 7
    # CPA: 95$ / 2 conv = 47.5
    assert row["performance"]["cpa"] == 47.5
    # CPC avg: 2_261_000 / 1e6 = 2.261 → 2.26
    assert row["performance"]["cpc_avg"] == 2.26
    # conv_rate: 2/42 ≈ 0.0476
    assert row["performance"]["conv_rate"] == round(2 / 42, 4)
    assert row["performance"]["search_impression_share"] == 0.55

    # GAQL санітарка: keyword_view + KEYWORD + SEARCH + ENABLED + DURING
    sent_query = ga.search_stream.call_args.kwargs["query"]
    assert "FROM keyword_view" in sent_query
    assert "ad_group_criterion.type = 'KEYWORD'" in sent_query
    assert "campaign.advertising_channel_type = 'SEARCH'" in sent_query
    assert "ad_group_criterion.status = 'ENABLED'" in sent_query
    assert "DURING LAST_7_DAYS" in sent_query


def test_cpc_bid_explicit_value_preserved(mock_utils):
    """cpc_bid_micros > 0 → не None, реальне значення."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(cpc_bid_micros=3_500_000),
    ])
    out = get_keyword_performance(customer_id="123")
    assert out["rows"][0]["keyword"]["cpc_bid_micros"] == 3_500_000


def test_quality_score_zero_is_none(mock_utils):
    """quality_score=0 у proto → None у row (Google ще не порахував)."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(quality_score=0),
    ])
    out = get_keyword_performance(customer_id="123")
    assert out["rows"][0]["quality"]["quality_score"] is None


def test_zero_conversions_cpa_is_none(mock_utils):
    """Нуль конверсій → cpa=None."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(conversions=0.0, conversions_value=0.0)
    ])
    out = get_keyword_performance(customer_id="123")
    assert out["rows"][0]["performance"]["cpa"] is None


def test_zero_cost_cpc_is_none(mock_utils):
    """Нуль витрат → cpc_avg=None."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(cost_micros=0, average_cpc=0)
    ])
    out = get_keyword_performance(customer_id="123")
    assert out["rows"][0]["performance"]["cpc_avg"] is None
    # CPA теж None (бо cost=0, але формула cost/conv = 0/2 = 0 → але
    # _safe_div повертає 0.0 не None бо denom=2 != 0).
    # Розрахунок: cpa = 0/2 = 0.0
    assert out["rows"][0]["performance"]["cpa"] == 0.0


def test_custom_date_range_valid(mock_utils):
    """Custom 'YYYY-MM-DD,YYYY-MM-DD' → BETWEEN у GAQL."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([])

    out = get_keyword_performance(
        customer_id="123", date_range="2026-05-01,2026-05-14",
    )
    sent_query = ga.search_stream.call_args.kwargs["query"]
    assert "BETWEEN '2026-05-01' AND '2026-05-14'" in sent_query
    assert out["total_rows"] == 0
    assert out["rows"] == []


def test_invalid_date_range_raises():
    """Сміттєвий date_range → ToolError, API навіть не викликається."""
    with patch(
        "ads_mcp.tools.get_keyword_performance.utils"
    ) as u:
        ga = MagicMock()
        u.get_googleads_service.return_value = ga
        with pytest.raises(ToolError, match="Invalid date_range"):
            get_keyword_performance(
                customer_id="123", date_range="last week pls",
            )
        ga.search_stream.assert_not_called()


def test_inverted_custom_date_range_raises():
    """start > end → ToolError."""
    with patch(
        "ads_mcp.tools.get_keyword_performance.utils"
    ) as u:
        ga = MagicMock()
        u.get_googleads_service.return_value = ga
        with pytest.raises(ToolError, match="start > end"):
            get_keyword_performance(
                customer_id="123", date_range="2026-05-14,2026-05-01",
            )
        ga.search_stream.assert_not_called()


def test_status_filter_paused_in_query(mock_utils):
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([])
    get_keyword_performance(customer_id="123", status_filter="PAUSED")
    sent_query = ga.search_stream.call_args.kwargs["query"]
    assert "ad_group_criterion.status = 'PAUSED'" in sent_query


def test_status_filter_all_in_query(mock_utils):
    """ALL → ENABLED + PAUSED, без REMOVED."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([])
    get_keyword_performance(customer_id="123", status_filter="ALL")
    sent_query = ga.search_stream.call_args.kwargs["query"]
    assert "ad_group_criterion.status IN ('ENABLED', 'PAUSED')" in sent_query
    assert "REMOVED" not in sent_query


def test_campaign_id_filter_in_query(mock_utils):
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([])
    out = get_keyword_performance(customer_id="123", campaign_id="111222")
    sent_query = ga.search_stream.call_args.kwargs["query"]
    assert "campaign.id = 111222" in sent_query
    assert out["campaign_id"] == "111222"


def test_ad_group_id_filter_in_query(mock_utils):
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([])
    out = get_keyword_performance(customer_id="123", ad_group_id="999888")
    sent_query = ga.search_stream.call_args.kwargs["query"]
    assert "ad_group.id = 999888" in sent_query
    assert out["ad_group_id"] == "999888"


def test_campaign_id_non_digits_raises():
    with patch(
        "ads_mcp.tools.get_keyword_performance.utils"
    ) as u:
        ga = MagicMock()
        u.get_googleads_service.return_value = ga
        with pytest.raises(ToolError, match="campaign_id must be digits only"):
            get_keyword_performance(customer_id="123", campaign_id="abc")
        ga.search_stream.assert_not_called()


def test_ad_group_id_non_digits_raises():
    with patch(
        "ads_mcp.tools.get_keyword_performance.utils"
    ) as u:
        ga = MagicMock()
        u.get_googleads_service.return_value = ga
        with pytest.raises(ToolError, match="ad_group_id must be digits only"):
            get_keyword_performance(customer_id="123", ad_group_id="xy_z")
        ga.search_stream.assert_not_called()


def test_sort_by_cost_desc_default(mock_utils):
    """Default — cost_desc."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(criterion_id=1, cost_micros=100_000_000),
        _make_row(criterion_id=2, cost_micros=900_000_000),
        _make_row(criterion_id=3, cost_micros=500_000_000),
    ])
    out = get_keyword_performance(customer_id="123")
    ids = [r["criterion_id"] for r in out["rows"]]
    assert ids == ["2", "3", "1"]


def test_sort_by_conversions_desc(mock_utils):
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(criterion_id=1, conversions=1.0),
        _make_row(criterion_id=2, conversions=5.0),
        _make_row(criterion_id=3, conversions=3.0),
    ])
    out = get_keyword_performance(
        customer_id="123", sort_by="conversions_desc",
    )
    ids = [r["criterion_id"] for r in out["rows"]]
    assert ids == ["2", "3", "1"]


def test_sort_by_cpa_asc_none_at_bottom(mock_utils):
    """cpa_asc: None CPA (нуль конверсій) — в кінці."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(criterion_id=1,
                  cost_micros=140_000_000, conversions=2.0),    # cpa=70
        _make_row(criterion_id=2,
                  cost_micros=100_000_000, conversions=0.0),    # cpa=None
        _make_row(criterion_id=3,
                  cost_micros=120_000_000, conversions=4.0),    # cpa=30
    ])
    out = get_keyword_performance(customer_id="123", sort_by="cpa_asc")
    ids = [r["criterion_id"] for r in out["rows"]]
    assert ids == ["3", "1", "2"]


def test_sort_by_ctr_desc(mock_utils):
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(criterion_id=1, ctr=0.02),
        _make_row(criterion_id=2, ctr=0.08),
        _make_row(criterion_id=3, ctr=0.05),
    ])
    out = get_keyword_performance(customer_id="123", sort_by="ctr_desc")
    ids = [r["criterion_id"] for r in out["rows"]]
    assert ids == ["2", "3", "1"]


def test_sort_by_qs_asc_none_at_bottom(mock_utils):
    """qs_asc: None QS (нема даних) — в кінці, нагорі слабкі ключі."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(criterion_id=1, quality_score=7),
        _make_row(criterion_id=2, quality_score=0),   # → None
        _make_row(criterion_id=3, quality_score=3),
        _make_row(criterion_id=4, quality_score=5),
    ])
    out = get_keyword_performance(customer_id="123", sort_by="qs_asc")
    ids = [r["criterion_id"] for r in out["rows"]]
    assert ids == ["3", "4", "1", "2"]


def test_limit_applied_after_sort(mock_utils):
    """limit=2 + sort cost_desc → top-2 за вартістю."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(criterion_id=1, cost_micros=100_000_000),
        _make_row(criterion_id=2, cost_micros=900_000_000),
        _make_row(criterion_id=3, cost_micros=500_000_000),
        _make_row(criterion_id=4, cost_micros=300_000_000),
    ])
    out = get_keyword_performance(customer_id="123", limit=2)
    assert out["limit"] == 2
    assert out["total_rows"] == 2
    ids = [r["criterion_id"] for r in out["rows"]]
    assert ids == ["2", "3"]


def test_invalid_limit_zero_raises():
    """limit=0 → ToolError."""
    with patch(
        "ads_mcp.tools.get_keyword_performance.utils"
    ) as u:
        ga = MagicMock()
        u.get_googleads_service.return_value = ga
        with pytest.raises(ToolError, match="limit must be a positive integer"):
            get_keyword_performance(customer_id="123", limit=0)
        ga.search_stream.assert_not_called()


def test_invalid_limit_negative_raises():
    with patch(
        "ads_mcp.tools.get_keyword_performance.utils"
    ) as u:
        ga = MagicMock()
        u.get_googleads_service.return_value = ga
        with pytest.raises(ToolError, match="limit must be a positive integer"):
            get_keyword_performance(customer_id="123", limit=-5)
        ga.search_stream.assert_not_called()


def test_empty_results_returns_empty_rows(mock_utils):
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([])
    out = get_keyword_performance(customer_id="123")
    assert out["total_rows"] == 0
    assert out["rows"] == []


def test_google_ads_exception_raises_tool_error(mock_utils):
    """search_stream викидає GoogleAdsException → ToolError з request_id."""
    _, ga = mock_utils

    err = MagicMock()
    err.message = "QUERY_ERROR"
    failure = MagicMock()
    failure.errors = [err]
    ex = GoogleAdsException(
        error=MagicMock(),
        call=MagicMock(),
        failure=failure,
        request_id="req-xyz",
    )
    ga.search_stream.side_effect = ex
    with pytest.raises(ToolError, match="req-xyz"):
        get_keyword_performance(customer_id="123")
