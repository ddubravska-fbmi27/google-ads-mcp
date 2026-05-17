# tests/tools/get_ads_performance_test.py
#
# Покриває: GAQL sanity (FROM ad_group_ad, SEARCH-only, RSA-only),
# date_range parser (preset, custom, invalid, inverted),
# status_filter (ENABLED default, PAUSED, ALL — без фільтра),
# campaign_id / ad_group_id фільтри + non-digit валідація,
# headlines/descriptions parsing (text + pinned position),
# paths + final_url,
# derived metrics (cpa=None при 0 conv, cpc=None при 0 cost, etc),
# sort_by всі чотири варіанти (cost/imp/clicks/conv desc),
# limit (top-N + валідація),
# empty results, GoogleAdsException у main → ToolError,
# include_asset_performance:
#   False → жодного другого запиту;
#   True → asset_query побудований правильно, merge headline + description,
#   exception у asset-запиті → graceful degradation з warning.

from unittest.mock import MagicMock, patch
import pytest

from fastmcp.exceptions import ToolError
from google.ads.googleads.errors import GoogleAdsException

from ads_mcp.tools.get_ads_performance import get_ads_performance


# ---------------------------------------------------------------------------
# Test fixtures
# ---------------------------------------------------------------------------

def _make_asset(text, pinned="UNSPECIFIED"):
    """Мок одного AdTextAsset (headline або description)."""
    a = MagicMock()
    a.text = text
    a.pinned_field.name = pinned
    return a


def _make_main_row(
    campaign_id=1234567890,
    campaign_name="Asian Search R3",
    ad_group_id=9876543210,
    ad_group_name="Asian — General",
    ad_id=55667788,
    ad_type="RESPONSIVE_SEARCH_AD",
    ad_status="ENABLED",
    approval_status="APPROVED",
    ad_strength="GOOD",
    headlines=None,
    descriptions=None,
    path1="asian-dating",
    path2="reviews",
    final_urls=("https://the-top-match.com/asian",),
    impressions=8200,
    clicks=245,
    cost_micros=612_000_000,
    conversions=11.0,
    conversions_value=3300.0,
    all_conversions=14.0,
    all_conversions_value=4200.0,
    ctr=0.0299,
    average_cpc=2_500_000,
):
    """Будує MagicMock-row, що відповідає proto-plus row з ad_group_ad."""
    if headlines is None:
        headlines = [
            _make_asset("Top Asian Dating Sites", pinned="HEADLINE_1"),
            _make_asset("Meet Asian Women", pinned="UNSPECIFIED"),
        ]
    if descriptions is None:
        descriptions = [
            _make_asset("Compare top Asian dating sites with reviews."),
        ]

    row = MagicMock()
    row.campaign.id = campaign_id
    row.campaign.name = campaign_name
    row.ad_group.id = ad_group_id
    row.ad_group.name = ad_group_name

    row.ad_group_ad.ad.id = ad_id
    row.ad_group_ad.ad.type_.name = ad_type
    row.ad_group_ad.status.name = ad_status
    row.ad_group_ad.policy_summary.approval_status.name = approval_status
    row.ad_group_ad.ad_strength.name = ad_strength
    row.ad_group_ad.ad.responsive_search_ad.headlines = headlines
    row.ad_group_ad.ad.responsive_search_ad.descriptions = descriptions
    row.ad_group_ad.ad.responsive_search_ad.path1 = path1
    row.ad_group_ad.ad.responsive_search_ad.path2 = path2
    row.ad_group_ad.ad.final_urls = list(final_urls)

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


def _make_asset_view_row(
    ad_id=55667788,
    field_type="HEADLINE",
    performance_label="BEST",
    asset_id=1001,
    asset_text="Top Asian Dating Sites",
    impressions=3200,
    clicks=187,
):
    """Мок одного row з ad_group_ad_asset_view."""
    row = MagicMock()
    row.ad_group_ad.ad.id = ad_id
    row.ad_group_ad_asset_view.field_type.name = field_type
    row.ad_group_ad_asset_view.performance_label.name = performance_label
    row.asset.id = asset_id
    row.asset.text_asset.text = asset_text
    row.metrics.impressions = impressions
    row.metrics.clicks = clicks
    return row


def _make_stream(rows):
    """Імітує search_stream → ітератор батчів з .results."""
    batch = MagicMock()
    batch.results = rows
    return [batch]


@pytest.fixture
def mock_utils():
    """Патчить utils.get_googleads_service у модулі тула."""
    with patch("ads_mcp.tools.get_ads_performance.utils") as u:
        ga_service = MagicMock()
        u.get_googleads_service.return_value = ga_service
        yield u, ga_service


# ---------------------------------------------------------------------------
# Tests — happy path + базова GAQL санітарка
# ---------------------------------------------------------------------------

def test_success_basic_single_ad(mock_utils):
    """Дефолтні параметри. LAST_7_DAYS, ENABLED, cost_desc.

    include_asset_performance=True за дефолтом — другий запит виконається.
    Перевіряємо що результат містить очікувані поля верхнього рівня.
    """
    _, ga = mock_utils
    # Перший виклик search_stream — main; другий — asset_view (порожній).
    ga.search_stream.side_effect = [
        _make_stream([_make_main_row()]),
        _make_stream([]),
    ]

    out = get_ads_performance(customer_id="123")

    assert out["customer_id"] == "123"
    assert out["campaign_id"] is None
    assert out["ad_group_id"] is None
    assert out["date_range"] == "LAST_7_DAYS"
    assert out["status_filter"] == "ENABLED"
    assert out["include_asset_performance"] is True
    assert out["sort_by"] == "cost_desc"
    assert out["limit"] is None
    assert out["total_rows"] == 1
    assert out["warnings"] == []
    assert out["asset_query"] is not None

    row = out["rows"][0]
    assert row["campaign_id"] == "1234567890"
    assert row["campaign_name"] == "Asian Search R3"
    assert row["ad_group_id"] == "9876543210"
    assert row["ad_group_name"] == "Asian — General"
    assert row["ad_id"] == "55667788"
    assert row["ad"]["type"] == "RESPONSIVE_SEARCH_AD"
    assert row["ad"]["status"] == "ENABLED"
    assert row["ad"]["approval_status"] == "APPROVED"
    assert row["ad"]["ad_strength"] == "GOOD"
    assert row["ad"]["path1"] == "asian-dating"
    assert row["ad"]["path2"] == "reviews"
    assert row["ad"]["final_url"] == "https://the-top-match.com/asian"

    assert row["volume"]["impressions"] == 8200
    assert row["volume"]["clicks"] == 245
    assert row["volume"]["cost_micros"] == 612_000_000

    # CPA: 612$ / 11 ≈ 55.64
    assert row["performance"]["cpa"] == 55.64
    # CPC: 2_500_000 / 1e6 = 2.5 → 2.5
    assert row["performance"]["cpc_avg"] == 2.5
    assert row["performance"]["ctr"] == 0.0299
    # conv_rate: 11/245 ≈ 0.0449
    assert row["performance"]["conv_rate"] == round(11 / 245, 4)


def test_main_gaql_has_search_and_rsa_filters(mock_utils):
    """Search-only + RSA-only filters мають бути у WHERE main-запиту."""
    _, ga = mock_utils
    ga.search_stream.side_effect = [
        _make_stream([]),  # main empty → asset query не викликається
    ]
    get_ads_performance(customer_id="123", include_asset_performance=False)
    sent_query = ga.search_stream.call_args_list[0].kwargs["query"]
    assert "FROM ad_group_ad" in sent_query
    assert "campaign.advertising_channel_type = 'SEARCH'" in sent_query
    assert "ad_group_ad.ad.type = 'RESPONSIVE_SEARCH_AD'" in sent_query
    assert "DURING LAST_7_DAYS" in sent_query


def test_default_status_filter_enabled(mock_utils):
    """Дефолт — ENABLED (а не ALL як у других read-tools)."""
    _, ga = mock_utils
    ga.search_stream.side_effect = [_make_stream([])]
    get_ads_performance(customer_id="123", include_asset_performance=False)
    sent_query = ga.search_stream.call_args_list[0].kwargs["query"]
    assert "ad_group_ad.status = 'ENABLED'" in sent_query


def test_status_filter_paused_in_query(mock_utils):
    _, ga = mock_utils
    ga.search_stream.side_effect = [_make_stream([])]
    get_ads_performance(
        customer_id="123", status_filter="PAUSED",
        include_asset_performance=False,
    )
    sent_query = ga.search_stream.call_args_list[0].kwargs["query"]
    assert "ad_group_ad.status = 'PAUSED'" in sent_query


def test_status_filter_all_no_status_clause(mock_utils):
    """ALL → жодного WHERE-clause на ad_group_ad.status.

    SELECT завжди містить `ad_group_ad.status`, тому шукаємо саме
    форму фільтра 'ad_group_ad.status = '.
    """
    _, ga = mock_utils
    ga.search_stream.side_effect = [_make_stream([])]
    get_ads_performance(
        customer_id="123", status_filter="ALL",
        include_asset_performance=False,
    )
    sent_query = ga.search_stream.call_args_list[0].kwargs["query"]
    assert "ad_group_ad.status = " not in sent_query


# ---------------------------------------------------------------------------
# Tests — date_range, validators
# ---------------------------------------------------------------------------

def test_custom_date_range_valid(mock_utils):
    """Custom 'YYYY-MM-DD,YYYY-MM-DD' → BETWEEN у GAQL."""
    _, ga = mock_utils
    ga.search_stream.side_effect = [_make_stream([])]

    out = get_ads_performance(
        customer_id="123", date_range="2026-05-01,2026-05-14",
        include_asset_performance=False,
    )
    sent_query = ga.search_stream.call_args_list[0].kwargs["query"]
    assert "BETWEEN '2026-05-01' AND '2026-05-14'" in sent_query
    assert out["total_rows"] == 0
    assert out["rows"] == []


def test_invalid_date_range_raises():
    """Сміттєвий date_range → ToolError, API навіть не викликається."""
    with patch("ads_mcp.tools.get_ads_performance.utils") as u:
        ga = MagicMock()
        u.get_googleads_service.return_value = ga
        with pytest.raises(ToolError, match="Invalid date_range"):
            get_ads_performance(
                customer_id="123", date_range="last week pls",
            )
        ga.search_stream.assert_not_called()


def test_inverted_custom_date_range_raises():
    """start > end → ToolError."""
    with patch("ads_mcp.tools.get_ads_performance.utils") as u:
        ga = MagicMock()
        u.get_googleads_service.return_value = ga
        with pytest.raises(ToolError, match="start > end"):
            get_ads_performance(
                customer_id="123", date_range="2026-05-14,2026-05-01",
            )
        ga.search_stream.assert_not_called()


def test_campaign_id_filter_in_query(mock_utils):
    _, ga = mock_utils
    ga.search_stream.side_effect = [_make_stream([])]
    out = get_ads_performance(
        customer_id="123", campaign_id="111222",
        include_asset_performance=False,
    )
    sent_query = ga.search_stream.call_args_list[0].kwargs["query"]
    assert "campaign.id = 111222" in sent_query
    assert out["campaign_id"] == "111222"


def test_ad_group_id_filter_in_query(mock_utils):
    _, ga = mock_utils
    ga.search_stream.side_effect = [_make_stream([])]
    out = get_ads_performance(
        customer_id="123", ad_group_id="999888",
        include_asset_performance=False,
    )
    sent_query = ga.search_stream.call_args_list[0].kwargs["query"]
    assert "ad_group.id = 999888" in sent_query
    assert out["ad_group_id"] == "999888"


def test_campaign_id_non_digits_raises():
    with patch("ads_mcp.tools.get_ads_performance.utils") as u:
        ga = MagicMock()
        u.get_googleads_service.return_value = ga
        with pytest.raises(
            ToolError, match="campaign_id must be digits only"
        ):
            get_ads_performance(customer_id="123", campaign_id="abc")
        ga.search_stream.assert_not_called()


def test_ad_group_id_non_digits_raises():
    with patch("ads_mcp.tools.get_ads_performance.utils") as u:
        ga = MagicMock()
        u.get_googleads_service.return_value = ga
        with pytest.raises(
            ToolError, match="ad_group_id must be digits only"
        ):
            get_ads_performance(customer_id="123", ad_group_id="xy_z")
        ga.search_stream.assert_not_called()


def test_invalid_limit_zero_raises():
    with patch("ads_mcp.tools.get_ads_performance.utils") as u:
        ga = MagicMock()
        u.get_googleads_service.return_value = ga
        with pytest.raises(
            ToolError, match="limit must be a positive integer"
        ):
            get_ads_performance(customer_id="123", limit=0)
        ga.search_stream.assert_not_called()


def test_invalid_limit_negative_raises():
    with patch("ads_mcp.tools.get_ads_performance.utils") as u:
        ga = MagicMock()
        u.get_googleads_service.return_value = ga
        with pytest.raises(
            ToolError, match="limit must be a positive integer"
        ):
            get_ads_performance(customer_id="123", limit=-5)
        ga.search_stream.assert_not_called()


# ---------------------------------------------------------------------------
# Tests — derived metrics edge cases
# ---------------------------------------------------------------------------

def test_zero_conversions_cpa_is_none(mock_utils):
    """Нуль конверсій → cpa=None."""
    _, ga = mock_utils
    ga.search_stream.side_effect = [
        _make_stream([_make_main_row(conversions=0.0, conversions_value=0.0)])
    ]
    out = get_ads_performance(
        customer_id="123", include_asset_performance=False,
    )
    assert out["rows"][0]["performance"]["cpa"] is None


def test_zero_cost_cpc_is_none(mock_utils):
    """Нуль витрат → cpc_avg=None. CPA при cost=0, conv>0 → 0.0 (не None)."""
    _, ga = mock_utils
    ga.search_stream.side_effect = [
        _make_stream([_make_main_row(cost_micros=0, average_cpc=0)])
    ]
    out = get_ads_performance(
        customer_id="123", include_asset_performance=False,
    )
    assert out["rows"][0]["performance"]["cpc_avg"] is None
    assert out["rows"][0]["performance"]["cpa"] == 0.0


def test_zero_clicks_conv_rate_is_none(mock_utils):
    """Нуль кліків → conv_rate=None (а не нуль)."""
    _, ga = mock_utils
    ga.search_stream.side_effect = [
        _make_stream([_make_main_row(clicks=0, conversions=0.0)])
    ]
    out = get_ads_performance(
        customer_id="123", include_asset_performance=False,
    )
    assert out["rows"][0]["performance"]["conv_rate"] is None


# ---------------------------------------------------------------------------
# Tests — sorting / limit
# ---------------------------------------------------------------------------

def test_sort_by_cost_desc_default(mock_utils):
    _, ga = mock_utils
    ga.search_stream.side_effect = [
        _make_stream([
            _make_main_row(ad_id=1, cost_micros=100_000_000),
            _make_main_row(ad_id=2, cost_micros=900_000_000),
            _make_main_row(ad_id=3, cost_micros=500_000_000),
        ])
    ]
    out = get_ads_performance(
        customer_id="123", include_asset_performance=False,
    )
    ids = [r["ad_id"] for r in out["rows"]]
    assert ids == ["2", "3", "1"]


def test_sort_by_impressions_desc(mock_utils):
    _, ga = mock_utils
    ga.search_stream.side_effect = [
        _make_stream([
            _make_main_row(ad_id=1, impressions=100),
            _make_main_row(ad_id=2, impressions=900),
            _make_main_row(ad_id=3, impressions=500),
        ])
    ]
    out = get_ads_performance(
        customer_id="123", sort_by="impressions_desc",
        include_asset_performance=False,
    )
    ids = [r["ad_id"] for r in out["rows"]]
    assert ids == ["2", "3", "1"]


def test_sort_by_clicks_desc(mock_utils):
    _, ga = mock_utils
    ga.search_stream.side_effect = [
        _make_stream([
            _make_main_row(ad_id=1, clicks=2),
            _make_main_row(ad_id=2, clicks=20),
            _make_main_row(ad_id=3, clicks=10),
        ])
    ]
    out = get_ads_performance(
        customer_id="123", sort_by="clicks_desc",
        include_asset_performance=False,
    )
    ids = [r["ad_id"] for r in out["rows"]]
    assert ids == ["2", "3", "1"]


def test_sort_by_conversions_desc(mock_utils):
    _, ga = mock_utils
    ga.search_stream.side_effect = [
        _make_stream([
            _make_main_row(ad_id=1, conversions=1.0),
            _make_main_row(ad_id=2, conversions=5.0),
            _make_main_row(ad_id=3, conversions=3.0),
        ])
    ]
    out = get_ads_performance(
        customer_id="123", sort_by="conversions_desc",
        include_asset_performance=False,
    )
    ids = [r["ad_id"] for r in out["rows"]]
    assert ids == ["2", "3", "1"]


def test_limit_applied_after_sort(mock_utils):
    """limit=2 + sort cost_desc → top-2 за вартістю."""
    _, ga = mock_utils
    ga.search_stream.side_effect = [
        _make_stream([
            _make_main_row(ad_id=1, cost_micros=100_000_000),
            _make_main_row(ad_id=2, cost_micros=900_000_000),
            _make_main_row(ad_id=3, cost_micros=500_000_000),
            _make_main_row(ad_id=4, cost_micros=300_000_000),
        ])
    ]
    out = get_ads_performance(
        customer_id="123", limit=2, include_asset_performance=False,
    )
    assert out["limit"] == 2
    assert out["total_rows"] == 2
    ids = [r["ad_id"] for r in out["rows"]]
    assert ids == ["2", "3"]


# ---------------------------------------------------------------------------
# Tests — headlines / descriptions parsing
# ---------------------------------------------------------------------------

def test_headlines_descriptions_parsed_with_positions(mock_utils):
    """pinned HEADLINE_1 → position 1. UNSPECIFIED → None.
    Без include_asset_performance — performance_label лишається None,
    impressions/clicks = 0.
    """
    _, ga = mock_utils
    ga.search_stream.side_effect = [
        _make_stream([
            _make_main_row(
                headlines=[
                    _make_asset("Pinned First", pinned="HEADLINE_1"),
                    _make_asset("Pinned Third", pinned="HEADLINE_3"),
                    _make_asset("Free", pinned="UNSPECIFIED"),
                ],
                descriptions=[
                    _make_asset("Desc Pinned 2", pinned="DESCRIPTION_2"),
                    _make_asset("Desc Free", pinned="UNSPECIFIED"),
                ],
            )
        ])
    ]
    out = get_ads_performance(
        customer_id="123", include_asset_performance=False,
    )
    headlines = out["rows"][0]["ad"]["headlines"]
    descriptions = out["rows"][0]["ad"]["descriptions"]

    assert [h["text"] for h in headlines] == [
        "Pinned First", "Pinned Third", "Free",
    ]
    assert [h["position"] for h in headlines] == [1, 3, None]
    assert all(h["performance_label"] is None for h in headlines)
    assert all(h["impressions"] == 0 and h["clicks"] == 0 for h in headlines)

    assert [d["position"] for d in descriptions] == [2, None]


def test_unknown_pinned_field_becomes_none_position(mock_utils):
    """Невідомий name (UNKNOWN, garbage) → position=None."""
    _, ga = mock_utils
    ga.search_stream.side_effect = [
        _make_stream([
            _make_main_row(
                headlines=[
                    _make_asset("HL", pinned="UNKNOWN"),
                    _make_asset("HL2", pinned="SOMETHING_NEW"),
                ]
            )
        ])
    ]
    out = get_ads_performance(
        customer_id="123", include_asset_performance=False,
    )
    headlines = out["rows"][0]["ad"]["headlines"]
    assert [h["position"] for h in headlines] == [None, None]


def test_empty_final_urls_returns_none(mock_utils):
    """final_urls=[] → final_url=None."""
    _, ga = mock_utils
    ga.search_stream.side_effect = [
        _make_stream([_make_main_row(final_urls=())]),
    ]
    out = get_ads_performance(
        customer_id="123", include_asset_performance=False,
    )
    assert out["rows"][0]["ad"]["final_url"] is None


# ---------------------------------------------------------------------------
# Tests — асет-запит (include_asset_performance)
# ---------------------------------------------------------------------------

def test_asset_query_skipped_when_disabled(mock_utils):
    """include_asset_performance=False → тільки один виклик search_stream."""
    _, ga = mock_utils
    ga.search_stream.side_effect = [_make_stream([_make_main_row()])]
    out = get_ads_performance(
        customer_id="123", include_asset_performance=False,
    )
    assert ga.search_stream.call_count == 1
    assert out["asset_query"] is None


def test_asset_query_skipped_when_main_empty(mock_utils):
    """Порожній main → asset-запит не запускаємо. asset_query=None."""
    _, ga = mock_utils
    ga.search_stream.side_effect = [_make_stream([])]
    out = get_ads_performance(customer_id="123")
    assert ga.search_stream.call_count == 1
    assert out["asset_query"] is None


def test_asset_query_built_with_field_type_filter(mock_utils):
    """Перевіряємо WHERE другого запиту: field_type IN (HEADLINE, DESCRIPTION),
    enabled=TRUE, RSA-only.
    """
    _, ga = mock_utils
    ga.search_stream.side_effect = [
        _make_stream([_make_main_row()]),
        _make_stream([]),
    ]
    get_ads_performance(customer_id="123")
    asset_q = ga.search_stream.call_args_list[1].kwargs["query"]
    assert "FROM ad_group_ad_asset_view" in asset_q
    assert "ad_group_ad_asset_view.enabled = TRUE" in asset_q
    assert (
        "ad_group_ad_asset_view.field_type IN ('HEADLINE', 'DESCRIPTION')"
        in asset_q
    )
    assert "campaign.advertising_channel_type = 'SEARCH'" in asset_q
    assert "ad_group_ad.ad.type = 'RESPONSIVE_SEARCH_AD'" in asset_q


def test_asset_query_passes_campaign_and_ad_group_filters(mock_utils):
    """campaign_id / ad_group_id мають дублюватись в asset-запит."""
    _, ga = mock_utils
    ga.search_stream.side_effect = [
        _make_stream([_make_main_row()]),
        _make_stream([]),
    ]
    get_ads_performance(
        customer_id="123", campaign_id="111", ad_group_id="222",
    )
    asset_q = ga.search_stream.call_args_list[1].kwargs["query"]
    assert "campaign.id = 111" in asset_q
    assert "ad_group.id = 222" in asset_q


def test_asset_performance_merges_into_headlines_and_descriptions(mock_utils):
    """Asset rows мерджаться в headlines/descriptions по (ad_id, field_type, text).
    Те, що не знайшлося в asset_view — лишається з performance_label=None.
    """
    _, ga = mock_utils
    ga.search_stream.side_effect = [
        _make_stream([
            _make_main_row(
                ad_id=55667788,
                headlines=[
                    _make_asset("Top Asian Dating Sites", pinned="HEADLINE_1"),
                    _make_asset("Meet Asian Women"),
                ],
                descriptions=[
                    _make_asset("Compare top Asian dating sites."),
                ],
            )
        ]),
        _make_stream([
            _make_asset_view_row(
                ad_id=55667788, field_type="HEADLINE",
                performance_label="BEST",
                asset_text="Top Asian Dating Sites",
                impressions=3200, clicks=187,
            ),
            _make_asset_view_row(
                ad_id=55667788, field_type="HEADLINE",
                performance_label="LOW",
                asset_text="Meet Asian Women",
                impressions=890, clicks=0,
            ),
            _make_asset_view_row(
                ad_id=55667788, field_type="DESCRIPTION",
                performance_label="GOOD",
                asset_text="Compare top Asian dating sites.",
                impressions=2100, clicks=94,
            ),
        ]),
    ]
    out = get_ads_performance(customer_id="123")
    headlines = out["rows"][0]["ad"]["headlines"]
    descriptions = out["rows"][0]["ad"]["descriptions"]

    assert headlines[0]["performance_label"] == "BEST"
    assert headlines[0]["impressions"] == 3200
    assert headlines[0]["clicks"] == 187

    assert headlines[1]["performance_label"] == "LOW"
    assert headlines[1]["impressions"] == 890
    assert headlines[1]["clicks"] == 0

    assert descriptions[0]["performance_label"] == "GOOD"
    assert descriptions[0]["impressions"] == 2100
    assert descriptions[0]["clicks"] == 94

    assert out["warnings"] == []


def test_asset_no_match_keeps_default_values(mock_utils):
    """Asset_view не містить такого (ad_id, field_type, text) →
    headline лишається з performance_label=None, impressions=0, clicks=0.
    """
    _, ga = mock_utils
    ga.search_stream.side_effect = [
        _make_stream([
            _make_main_row(
                ad_id=55667788,
                headlines=[_make_asset("Brand New Headline")],
                descriptions=[],
            )
        ]),
        _make_stream([
            # asset_view має HEADLINE з іншим текстом — не зматчиться
            _make_asset_view_row(
                ad_id=55667788, field_type="HEADLINE",
                performance_label="BEST",
                asset_text="Different text entirely",
                impressions=100, clicks=5,
            ),
        ]),
    ]
    out = get_ads_performance(customer_id="123")
    h = out["rows"][0]["ad"]["headlines"][0]
    assert h["performance_label"] is None
    assert h["impressions"] == 0
    assert h["clicks"] == 0


def test_asset_field_type_isolation_headline_vs_description(mock_utils):
    """Той самий текст і в headline, і в description — мерджимо незалежно
    через field_type у ключі.
    """
    _, ga = mock_utils
    ga.search_stream.side_effect = [
        _make_stream([
            _make_main_row(
                ad_id=42,
                headlines=[_make_asset("Free Shipping")],
                descriptions=[_make_asset("Free Shipping")],
            )
        ]),
        _make_stream([
            _make_asset_view_row(
                ad_id=42, field_type="HEADLINE",
                performance_label="BEST",
                asset_text="Free Shipping",
                impressions=1000, clicks=50,
            ),
            _make_asset_view_row(
                ad_id=42, field_type="DESCRIPTION",
                performance_label="LOW",
                asset_text="Free Shipping",
                impressions=500, clicks=5,
            ),
        ]),
    ]
    out = get_ads_performance(customer_id="123")
    h = out["rows"][0]["ad"]["headlines"][0]
    d = out["rows"][0]["ad"]["descriptions"][0]
    assert h["performance_label"] == "BEST"
    assert h["clicks"] == 50
    assert d["performance_label"] == "LOW"
    assert d["clicks"] == 5


def test_asset_query_failure_graceful_degradation(mock_utils):
    """Asset-запит впав → main rows повертаються, warning додається,
    головний запит НЕ перевиконується.
    """
    _, ga = mock_utils
    err = MagicMock()
    err.message = "FIELD_ERROR"
    failure = MagicMock()
    failure.errors = [err]
    ex = GoogleAdsException(
        error=MagicMock(),
        call=MagicMock(),
        failure=failure,
        request_id="req-asset-fail",
    )
    ga.search_stream.side_effect = [
        _make_stream([_make_main_row()]),
        ex,
    ]
    out = get_ads_performance(customer_id="123")
    # Main row є
    assert out["total_rows"] == 1
    assert out["rows"][0]["ad_id"] == "55667788"
    # performance_label лишається None бо merge не відбувся
    assert all(
        h["performance_label"] is None
        for h in out["rows"][0]["ad"]["headlines"]
    )
    # Warning з request_id
    assert len(out["warnings"]) == 1
    assert "req-asset-fail" in out["warnings"][0]
    assert "asset_performance_query_failed" in out["warnings"][0]


# ---------------------------------------------------------------------------
# Tests — порожній main + помилка main
# ---------------------------------------------------------------------------

def test_empty_results_returns_empty_rows(mock_utils):
    _, ga = mock_utils
    ga.search_stream.side_effect = [_make_stream([])]
    out = get_ads_performance(customer_id="123")
    assert out["total_rows"] == 0
    assert out["rows"] == []
    assert out["warnings"] == []


def test_main_google_ads_exception_raises_tool_error(mock_utils):
    """Головний запит кидає GoogleAdsException → ToolError з request_id.
    Asset-запит НЕ виконується.
    """
    _, ga = mock_utils
    err = MagicMock()
    err.message = "QUERY_ERROR"
    failure = MagicMock()
    failure.errors = [err]
    ex = GoogleAdsException(
        error=MagicMock(),
        call=MagicMock(),
        failure=failure,
        request_id="req-main-fail",
    )
    ga.search_stream.side_effect = [ex]
    with pytest.raises(ToolError, match="req-main-fail"):
        get_ads_performance(customer_id="123")
    assert ga.search_stream.call_count == 1
