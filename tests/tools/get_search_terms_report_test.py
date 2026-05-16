# tests/tools/get_search_terms_report_test.py
#
# Покриває: GAQL sanity (FROM search_term_view, SEARCH-only),
# date_range parser (preset, custom, invalid, inverted),
# status_filter (ALL — без фільтра, NONE_ONLY / ADDED_ONLY / EXCLUDED_ONLY),
# campaign_id / ad_group_id фільтри + non-digit валідація,
# search_term + matched_keyword поля (text, status, match_type),
# match_type_to_keyword (включно з NEAR_PHRASE),
# derived metrics (cpa=None при 0 conv, cpc=None при 0 cost),
# sort_by всі чотири варіанти (cost/imp/clicks/conv desc),
# limit (top-N + валідація),
# empty results, GoogleAdsException → ToolError.

from unittest.mock import MagicMock, patch
import pytest

from fastmcp.exceptions import ToolError
from google.ads.googleads.errors import GoogleAdsException

from ads_mcp.tools.get_search_terms_report import get_search_terms_report


# ---------------------------------------------------------------------------
# Test fixtures
# ---------------------------------------------------------------------------

def _make_row(
    campaign_id=1234567890,
    campaign_name="Asian Search R3",
    ad_group_id=9876543210,
    ad_group_name="Asian — General",
    search_term="asian dating sites",
    st_status="NONE",
    st_match_type="PHRASE",
    matched_keyword_text="asian dating",
    matched_keyword_match_type="BROAD",
    impressions=1240,
    clicks=42,
    cost_micros=95_000_000,
    conversions=2.0,
    conversions_value=600.0,
    all_conversions=3.0,
    all_conversions_value=750.0,
    ctr=0.0339,
    average_cpc=2_261_000,
):
    """Будує MagicMock-row, що відповідає proto-plus row з search_term_view."""
    row = MagicMock()
    row.campaign.id = campaign_id
    row.campaign.name = campaign_name
    row.ad_group.id = ad_group_id
    row.ad_group.name = ad_group_name

    row.search_term_view.search_term = search_term
    row.search_term_view.status.name = st_status
    row.segments.search_term_match_type.name = st_match_type
    row.segments.keyword.info.text = matched_keyword_text
    row.segments.keyword.info.match_type.name = matched_keyword_match_type

    row.metrics.impressions = impressions
    row.metrics.clicks = clicks
    row.metrics.cost_micros = cost_micros
    row.metrics.conversions = conversions
    row.metrics.conversions_value = conversions_value
    row.metrics.all_conversions = all_conversions
    row.metrics.all_conversions_value = all_conversions_value
    row.metrics.ctr = ctr
    row.metrics.average_cpc = average_cpc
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
        "ads_mcp.tools.get_search_terms_report.utils"
    ) as u:
        ga_service = MagicMock()
        u.get_googleads_service.return_value = ga_service
        yield u, ga_service


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_success_basic_single_term(mock_utils):
    """Дефолтні параметри. LAST_7_DAYS, ALL, sort cost_desc."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([_make_row()])

    out = get_search_terms_report(customer_id="123")

    assert out["customer_id"] == "123"
    assert out["campaign_id"] is None
    assert out["ad_group_id"] is None
    assert out["date_range"] == "LAST_7_DAYS"
    assert out["status_filter"] == "ALL"
    assert out["sort_by"] == "cost_desc"
    assert out["limit"] is None
    assert out["total_rows"] == 1

    row = out["rows"][0]
    assert row["campaign_id"] == "1234567890"
    assert row["campaign_name"] == "Asian Search R3"
    assert row["ad_group_id"] == "9876543210"
    assert row["ad_group_name"] == "Asian — General"

    assert row["search_term"]["text"] == "asian dating sites"
    assert row["search_term"]["status"] == "NONE"
    assert row["search_term"]["match_type_to_keyword"] == "PHRASE"

    assert row["matched_keyword"]["text"] == "asian dating"
    assert row["matched_keyword"]["match_type"] == "BROAD"

    assert row["volume"]["impressions"] == 1240
    assert row["volume"]["clicks"] == 42
    assert row["volume"]["cost_micros"] == 95_000_000

    # CPA: 95$ / 2 conv = 47.5
    assert row["performance"]["cpa"] == 47.5
    # CPC avg: 2_261_000 / 1e6 = 2.261 → 2.26
    assert row["performance"]["cpc_avg"] == 2.26
    # conv_rate: 2/42 ≈ 0.0476
    assert row["performance"]["conv_rate"] == round(2 / 42, 4)
    assert row["performance"]["ctr"] == 0.0339

    # GAQL санітарка: search_term_view + SEARCH + DURING (без status — ALL)
    sent_query = ga.search_stream.call_args.kwargs["query"]
    assert "FROM search_term_view" in sent_query
    assert "campaign.advertising_channel_type = 'SEARCH'" in sent_query
    assert "DURING LAST_7_DAYS" in sent_query
    # На ALL фільтра status у WHERE не має бути. SELECT містить
    # search_term_view.status — тому шукаємо саме фільтр-форму "X = '...'".
    assert "search_term_view.status = " not in sent_query


def test_near_phrase_match_type_preserved(mock_utils):
    """NEAR_* варіанти — критично для класифікації під негативи."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(
            search_term="asian massage near me",
            st_match_type="NEAR_PHRASE",
            matched_keyword_text="asian dating",
            matched_keyword_match_type="BROAD",
        ),
    ])
    out = get_search_terms_report(customer_id="123")
    assert (
        out["rows"][0]["search_term"]["match_type_to_keyword"]
        == "NEAR_PHRASE"
    )


def test_zero_conversions_cpa_is_none(mock_utils):
    """Нуль конверсій → cpa=None."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(conversions=0.0, conversions_value=0.0)
    ])
    out = get_search_terms_report(customer_id="123")
    assert out["rows"][0]["performance"]["cpa"] is None


def test_zero_cost_cpc_is_none(mock_utils):
    """Нуль витрат → cpc_avg=None. CPA при cost=0, conv>0 → 0.0 (не None)."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(cost_micros=0, average_cpc=0)
    ])
    out = get_search_terms_report(customer_id="123")
    assert out["rows"][0]["performance"]["cpc_avg"] is None
    assert out["rows"][0]["performance"]["cpa"] == 0.0


def test_zero_clicks_conv_rate_is_none(mock_utils):
    """Нуль кліків → conv_rate=None (а не нуль)."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(clicks=0, conversions=0.0)
    ])
    out = get_search_terms_report(customer_id="123")
    assert out["rows"][0]["performance"]["conv_rate"] is None


def test_custom_date_range_valid(mock_utils):
    """Custom 'YYYY-MM-DD,YYYY-MM-DD' → BETWEEN у GAQL."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([])

    out = get_search_terms_report(
        customer_id="123", date_range="2026-05-01,2026-05-14",
    )
    sent_query = ga.search_stream.call_args.kwargs["query"]
    assert "BETWEEN '2026-05-01' AND '2026-05-14'" in sent_query
    assert out["total_rows"] == 0
    assert out["rows"] == []


def test_invalid_date_range_raises():
    """Сміттєвий date_range → ToolError, API навіть не викликається."""
    with patch(
        "ads_mcp.tools.get_search_terms_report.utils"
    ) as u:
        ga = MagicMock()
        u.get_googleads_service.return_value = ga
        with pytest.raises(ToolError, match="Invalid date_range"):
            get_search_terms_report(
                customer_id="123", date_range="last week pls",
            )
        ga.search_stream.assert_not_called()


def test_inverted_custom_date_range_raises():
    """start > end → ToolError."""
    with patch(
        "ads_mcp.tools.get_search_terms_report.utils"
    ) as u:
        ga = MagicMock()
        u.get_googleads_service.return_value = ga
        with pytest.raises(ToolError, match="start > end"):
            get_search_terms_report(
                customer_id="123", date_range="2026-05-14,2026-05-01",
            )
        ga.search_stream.assert_not_called()


def test_status_filter_all_no_status_clause(mock_utils):
    """ALL → жодного WHERE-clause на search_term_view.status.

    SELECT завжди містить `search_term_view.status` як поле, тому
    шукаємо саме форму фільтра 'search_term_view.status = '.
    """
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([])
    get_search_terms_report(customer_id="123", status_filter="ALL")
    sent_query = ga.search_stream.call_args.kwargs["query"]
    assert "search_term_view.status = " not in sent_query


def test_status_filter_none_only_in_query(mock_utils):
    """NONE_ONLY → typical use-case для очищення під негативи."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([])
    get_search_terms_report(customer_id="123", status_filter="NONE_ONLY")
    sent_query = ga.search_stream.call_args.kwargs["query"]
    assert "search_term_view.status = 'NONE'" in sent_query


def test_status_filter_added_only_in_query(mock_utils):
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([])
    get_search_terms_report(customer_id="123", status_filter="ADDED_ONLY")
    sent_query = ga.search_stream.call_args.kwargs["query"]
    assert "search_term_view.status = 'ADDED'" in sent_query


def test_status_filter_excluded_only_in_query(mock_utils):
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([])
    get_search_terms_report(
        customer_id="123", status_filter="EXCLUDED_ONLY",
    )
    sent_query = ga.search_stream.call_args.kwargs["query"]
    assert "search_term_view.status = 'EXCLUDED'" in sent_query


def test_campaign_id_filter_in_query(mock_utils):
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([])
    out = get_search_terms_report(customer_id="123", campaign_id="111222")
    sent_query = ga.search_stream.call_args.kwargs["query"]
    assert "campaign.id = 111222" in sent_query
    assert out["campaign_id"] == "111222"


def test_ad_group_id_filter_in_query(mock_utils):
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([])
    out = get_search_terms_report(customer_id="123", ad_group_id="999888")
    sent_query = ga.search_stream.call_args.kwargs["query"]
    assert "ad_group.id = 999888" in sent_query
    assert out["ad_group_id"] == "999888"


def test_campaign_id_non_digits_raises():
    with patch(
        "ads_mcp.tools.get_search_terms_report.utils"
    ) as u:
        ga = MagicMock()
        u.get_googleads_service.return_value = ga
        with pytest.raises(
            ToolError, match="campaign_id must be digits only"
        ):
            get_search_terms_report(customer_id="123", campaign_id="abc")
        ga.search_stream.assert_not_called()


def test_ad_group_id_non_digits_raises():
    with patch(
        "ads_mcp.tools.get_search_terms_report.utils"
    ) as u:
        ga = MagicMock()
        u.get_googleads_service.return_value = ga
        with pytest.raises(
            ToolError, match="ad_group_id must be digits only"
        ):
            get_search_terms_report(customer_id="123", ad_group_id="xy_z")
        ga.search_stream.assert_not_called()


def test_sort_by_cost_desc_default(mock_utils):
    """Default — cost_desc."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(search_term="a", cost_micros=100_000_000),
        _make_row(search_term="b", cost_micros=900_000_000),
        _make_row(search_term="c", cost_micros=500_000_000),
    ])
    out = get_search_terms_report(customer_id="123")
    texts = [r["search_term"]["text"] for r in out["rows"]]
    assert texts == ["b", "c", "a"]


def test_sort_by_impressions_desc(mock_utils):
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(search_term="a", impressions=100),
        _make_row(search_term="b", impressions=900),
        _make_row(search_term="c", impressions=500),
    ])
    out = get_search_terms_report(
        customer_id="123", sort_by="impressions_desc",
    )
    texts = [r["search_term"]["text"] for r in out["rows"]]
    assert texts == ["b", "c", "a"]


def test_sort_by_clicks_desc(mock_utils):
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(search_term="a", clicks=2),
        _make_row(search_term="b", clicks=20),
        _make_row(search_term="c", clicks=10),
    ])
    out = get_search_terms_report(customer_id="123", sort_by="clicks_desc")
    texts = [r["search_term"]["text"] for r in out["rows"]]
    assert texts == ["b", "c", "a"]


def test_sort_by_conversions_desc(mock_utils):
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(search_term="a", conversions=1.0),
        _make_row(search_term="b", conversions=5.0),
        _make_row(search_term="c", conversions=3.0),
    ])
    out = get_search_terms_report(
        customer_id="123", sort_by="conversions_desc",
    )
    texts = [r["search_term"]["text"] for r in out["rows"]]
    assert texts == ["b", "c", "a"]


def test_limit_applied_after_sort(mock_utils):
    """limit=2 + sort cost_desc → top-2 за вартістю."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(search_term="a", cost_micros=100_000_000),
        _make_row(search_term="b", cost_micros=900_000_000),
        _make_row(search_term="c", cost_micros=500_000_000),
        _make_row(search_term="d", cost_micros=300_000_000),
    ])
    out = get_search_terms_report(customer_id="123", limit=2)
    assert out["limit"] == 2
    assert out["total_rows"] == 2
    texts = [r["search_term"]["text"] for r in out["rows"]]
    assert texts == ["b", "c"]


def test_invalid_limit_zero_raises():
    """limit=0 → ToolError."""
    with patch(
        "ads_mcp.tools.get_search_terms_report.utils"
    ) as u:
        ga = MagicMock()
        u.get_googleads_service.return_value = ga
        with pytest.raises(
            ToolError, match="limit must be a positive integer"
        ):
            get_search_terms_report(customer_id="123", limit=0)
        ga.search_stream.assert_not_called()


def test_invalid_limit_negative_raises():
    with patch(
        "ads_mcp.tools.get_search_terms_report.utils"
    ) as u:
        ga = MagicMock()
        u.get_googleads_service.return_value = ga
        with pytest.raises(
            ToolError, match="limit must be a positive integer"
        ):
            get_search_terms_report(customer_id="123", limit=-5)
        ga.search_stream.assert_not_called()


def test_empty_results_returns_empty_rows(mock_utils):
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([])
    out = get_search_terms_report(customer_id="123")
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
        get_search_terms_report(customer_id="123")


def test_same_search_term_two_matched_keywords(mock_utils):
    """Один і той самий search term матчиться двома різними ключами →
    два окремі рядки. Перевіряємо, що обидва є."""
    _, ga = mock_utils
    ga.search_stream.return_value = _make_stream([
        _make_row(
            search_term="asian dating site",
            matched_keyword_text="asian dating",
            matched_keyword_match_type="BROAD",
            cost_micros=500_000_000,
        ),
        _make_row(
            search_term="asian dating site",
            matched_keyword_text="asian dating sites",
            matched_keyword_match_type="PHRASE",
            cost_micros=200_000_000,
        ),
    ])
    out = get_search_terms_report(customer_id="123")
    assert out["total_rows"] == 2
    keywords = [r["matched_keyword"]["text"] for r in out["rows"]]
    # cost_desc → BROAD ($500) перший, PHRASE ($200) другий
    assert keywords == ["asian dating", "asian dating sites"]
