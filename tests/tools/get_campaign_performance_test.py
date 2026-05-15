# tests/tools/get_campaign_performance_test.py
#
# Покриває: date_range parser (preset, custom, invalid),
# status_filter (ENABLED / PAUSED / ALL), campaign_ids фільтр,
# group_by (day, device), sort_by (conversions/cost/cpa/roas/name),
# derived metrics (cpa=None при 0 conversions, roas=None при 0 cost),
# empty results, GoogleAdsException → ToolError.

from unittest.mock import MagicMock, patch
import pytest

from fastmcp.exceptions import ToolError
from google.ads.googleads.errors import GoogleAdsException

from ads_mcp.tools.get_campaign_performance import get_campaign_performance


# ---------------------------------------------------------------------------
# Test fixtures
# ---------------------------------------------------------------------------

def _make_row(
    campaign_id=1234567890,
    name="Asian Search R3",
    status="ENABLED",
    bidding_strategy_type="TARGET_CPA",
    daily_budget_micros=50_000_000,
    target_cpa_micros=300_000_000,
    impressions=12_450,
    clicks=387,
    cost_micros=980_000_000,
    conversions=14.0,
    conversions_value=4200.0,
    all_conversions=18.0,
    all_conversions_value=5400.0,
    ctr=0.0311,
    average_cpc=2_531_000,
    search_is=0.42,
    lost_budget=0.18,
    lost_rank=0.40,
    top_is=0.65,
    abs_top_is=0.30,
    date_segment=None,
    device_segment=None,
):
    """Будує MagicMock-row, що відповідає proto-plus row з GAQL результату."""
    row = MagicMock()
    row.campaign.id = campaign_id
    row.campaign.name = name
    row.campaign.status.name = status
    row.campaign.bidding_strategy_type.name = bidding_strategy_type
    row.campaign.target_cpa.target_cpa_micros = target_cpa_micros
    row.campaign_budget.amount_micros = daily_budget_micros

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

    if date_segment is not None:
        row.segments.date = date_segment
    if device_segment is not None:
        row.segments.device.name = device_segment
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
        "ads_mcp.tools.get_campaign_performance.utils"
    ) as u:
        ga_service = MagicMock()
        u.get_googleads_service.return_value = ga_service
        yield u, ga_service


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_success_basic_single_campaign(mock_utils):
    """Дефолтні параметри. LAST_7_DAYS, ENABLED, sort conversions_desc."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([_make_row()])

    out = get_campaign_performance(customer_id="123")

    assert out["customer_id"] == "123"
    assert out["date_range"] == "LAST_7_DAYS"
    assert out["status_filter"] == "ENABLED"
    assert out["group_by"] is None
    assert out["sort_by"] == "conversions_desc"
    assert out["total_rows"] == 1

    row = out["rows"][0]
    assert row["campaign_id"] == "1234567890"
    assert row["campaign_name"] == "Asian Search R3"
    assert row["status"] == "ENABLED"
    assert row["bidding_strategy_type"] == "TARGET_CPA"
    assert row["daily_budget_micros"] == 50_000_000
    assert row["target_cpa_micros"] == 300_000_000
    assert row["date_segment"] is None
    # 980$ / 14 conv = 70.0
    assert row["performance"]["cpa"] == 70.0
    # 4200 / 980 = 4.2857...
    assert row["performance"]["roas"] == 4.29
    # CPC 2_531_000 / 1e6 = 2.531 → 2.53
    assert row["performance"]["cpc_avg"] == 2.53
    # conv_rate 14/387 = 0.0362 (4 знаки)
    assert row["performance"]["conv_rate"] == round(14 / 387, 4)
    assert row["performance"]["search_impression_share"] == 0.42

    # GAQL санітарка: SEARCH і ENABLED у where
    sent_query = ga.search_stream.call_args.kwargs["query"]
    assert "campaign.advertising_channel_type = 'SEARCH'" in sent_query
    assert "campaign.status = 'ENABLED'" in sent_query
    assert "DURING LAST_7_DAYS" in sent_query


def test_zero_conversions_cpa_is_none(mock_utils):
    """Нуль конверсій → cpa=None, не падає на DivisionByZero."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(conversions=0.0, conversions_value=0.0)
    ])
    out = get_campaign_performance(customer_id="123")
    assert out["rows"][0]["performance"]["cpa"] is None
    # roas все ще обчислюється (conversion_value=0 → 0.0, не None бо cost>0)
    assert out["rows"][0]["performance"]["roas"] == 0.0


def test_zero_cost_roas_is_none(mock_utils):
    """Нуль витрат → roas=None."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(cost_micros=0, average_cpc=0)
    ])
    out = get_campaign_performance(customer_id="123")
    assert out["rows"][0]["performance"]["roas"] is None
    assert out["rows"][0]["performance"]["cpc_avg"] is None


def test_custom_date_range_valid(mock_utils):
    """Custom 'YYYY-MM-DD,YYYY-MM-DD' → BETWEEN у GAQL."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([])

    out = get_campaign_performance(
        customer_id="123", date_range="2026-05-01,2026-05-14",
    )
    sent_query = ga.search_stream.call_args.kwargs["query"]
    assert "BETWEEN '2026-05-01' AND '2026-05-14'" in sent_query
    assert out["total_rows"] == 0
    assert out["rows"] == []


def test_invalid_date_range_raises():
    """Сміттєвий date_range → ToolError, API навіть не викликається."""
    with patch(
        "ads_mcp.tools.get_campaign_performance.utils"
    ) as u:
        ga = MagicMock()
        u.get_googleads_service.return_value = ga
        with pytest.raises(ToolError, match="Invalid date_range"):
            get_campaign_performance(
                customer_id="123", date_range="last week pls",
            )
        ga.search_stream.assert_not_called()


def test_inverted_custom_date_range_raises():
    """start > end → ToolError."""
    with patch(
        "ads_mcp.tools.get_campaign_performance.utils"
    ) as u:
        ga = MagicMock()
        u.get_googleads_service.return_value = ga
        with pytest.raises(ToolError, match="start > end"):
            get_campaign_performance(
                customer_id="123", date_range="2026-05-14,2026-05-01",
            )
        ga.search_stream.assert_not_called()


def test_status_filter_paused_in_query(mock_utils):
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([])
    get_campaign_performance(customer_id="123", status_filter="PAUSED")
    sent_query = ga.search_stream.call_args.kwargs["query"]
    assert "campaign.status = 'PAUSED'" in sent_query


def test_status_filter_all_in_query(mock_utils):
    """ALL → ENABLED + PAUSED, без REMOVED."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([])
    get_campaign_performance(customer_id="123", status_filter="ALL")
    sent_query = ga.search_stream.call_args.kwargs["query"]
    assert "campaign.status IN ('ENABLED', 'PAUSED')" in sent_query
    assert "REMOVED" not in sent_query


def test_campaign_ids_filter_in_query(mock_utils):
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([])
    get_campaign_performance(
        customer_id="123", campaign_ids=["111", "222", "333"],
    )
    sent_query = ga.search_stream.call_args.kwargs["query"]
    assert "campaign.id IN (111, 222, 333)" in sent_query


def test_campaign_ids_non_digits_raises():
    with patch(
        "ads_mcp.tools.get_campaign_performance.utils"
    ) as u:
        ga = MagicMock()
        u.get_googleads_service.return_value = ga
        with pytest.raises(ToolError, match="digits only"):
            get_campaign_performance(
                customer_id="123", campaign_ids=["111", "abc"],
            )
        ga.search_stream.assert_not_called()


def test_group_by_day_adds_segment(mock_utils):
    """group_by='day' → segments.date у SELECT і date_segment у row."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(date_segment="2026-05-13"),
    ])
    out = get_campaign_performance(customer_id="123", group_by="day")
    sent_query = ga.search_stream.call_args.kwargs["query"]
    assert "segments.date" in sent_query
    assert out["rows"][0]["date_segment"] == "2026-05-13"


def test_group_by_device_adds_segment(mock_utils):
    """group_by='device' → segments.device у SELECT і MOBILE у row."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(device_segment="MOBILE"),
    ])
    out = get_campaign_performance(customer_id="123", group_by="device")
    sent_query = ga.search_stream.call_args.kwargs["query"]
    assert "segments.device" in sent_query
    assert out["rows"][0]["date_segment"] == "MOBILE"


def test_sort_by_cost_desc(mock_utils):
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(campaign_id=1, name="A", cost_micros=100_000_000),
        _make_row(campaign_id=2, name="B", cost_micros=900_000_000),
        _make_row(campaign_id=3, name="C", cost_micros=500_000_000),
    ])
    out = get_campaign_performance(customer_id="123", sort_by="cost_desc")
    ids = [r["campaign_id"] for r in out["rows"]]
    assert ids == ["2", "3", "1"]


def test_sort_by_cpa_asc_none_at_bottom(mock_utils):
    """cpa_asc: None CPA (нуль конверсій) — в кінці."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(campaign_id=1, name="A",
                  cost_micros=140_000_000, conversions=2.0),   # cpa=70
        _make_row(campaign_id=2, name="B",
                  cost_micros=100_000_000, conversions=0.0),  # cpa=None
        _make_row(campaign_id=3, name="C",
                  cost_micros=120_000_000, conversions=4.0),   # cpa=30
    ])
    out = get_campaign_performance(customer_id="123", sort_by="cpa_asc")
    ids = [r["campaign_id"] for r in out["rows"]]
    assert ids == ["3", "1", "2"]


def test_sort_by_name_asc(mock_utils):
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(campaign_id=1, name="Zeta"),
        _make_row(campaign_id=2, name="alpha"),  # case-insensitive
        _make_row(campaign_id=3, name="Mid"),
    ])
    out = get_campaign_performance(customer_id="123", sort_by="name_asc")
    names = [r["campaign_name"] for r in out["rows"]]
    assert names == ["alpha", "Mid", "Zeta"]


def test_empty_results_returns_empty_rows(mock_utils):
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([])
    out = get_campaign_performance(customer_id="123")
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
        get_campaign_performance(customer_id="123")


def test_non_target_cpa_strategy_returns_none_target_cpa(mock_utils):
    """MAXIMIZE_CONVERSIONS → target_cpa_micros=None у row."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(bidding_strategy_type="MAXIMIZE_CONVERSIONS"),
    ])
    out = get_campaign_performance(customer_id="123")
    assert out["rows"][0]["target_cpa_micros"] is None
    assert out["rows"][0]["bidding_strategy_type"] == "MAXIMIZE_CONVERSIONS"
