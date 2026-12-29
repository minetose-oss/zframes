from unittest.mock import AsyncMock

from datetime import date, datetime, timezone

import httpx
import pytest

from risk29_engine.scoring import SeriesPoint
from risk29_engine.sources import FRED_API_URL, FRED_URL, PublicSourceClient


def test_shiller_excess_cape_yield_is_normalized_to_percent():
    assert PublicSourceClient._normalize_shiller_value(
        "excess_cape_yield",
        0.0056,
    ) == pytest.approx(0.56)


def test_shiller_cape_is_not_rescaled():
    assert PublicSourceClient._normalize_shiller_value(
        "cape",
        40.7,
    ) == pytest.approx(40.7)



def test_policy_event_severity_is_conservative_and_deterministic():
    client = PublicSourceClient()
    assert client._policy_event_severity("Routine research publication") == 10
    assert client._policy_event_severity("Federal Reserve issues FOMC statement") == 35
    assert client._policy_event_severity("Central bank changes policy rate") == 70
    assert client._policy_event_severity("Emergency rate cut and swap line") == 90


def test_policy_feed_parser_reads_rss_and_atom_dates():
    rss = """<rss><channel><item>
      <title>Emergency rate cut</title>
      <description>Policy action</description>
      <pubDate>Fri, 09 Oct 2026 12:00:00 GMT</pubDate>
    </item></channel></rss>"""
    events = PublicSourceClient._parse_policy_feed_events(rss)
    assert len(events) == 1
    assert events[0][0].isoformat() == "2026-10-09"
    assert events[0][1] == 90



def test_gpr_date_parser_supports_yyyymmdd_and_iso_text():
    assert PublicSourceClient._parse_gpr_date(20261009, 0).isoformat() == "2026-10-09"
    assert PublicSourceClient._parse_gpr_date("2026-10-09", 0).isoformat() == "2026-10-09"


def test_market_breadth_parsers_validate_percent_and_directional_coverage():
    breadth_csv = """date,above_50d,above_200d
2026-10-01,40.0,41.15
2026-10-02,42.0,42.54
"""
    ad_csv = """date,advancers,unchanged,decliners
2026-10-01,296,3,204
2026-10-02,293,3,208
"""
    breadth = PublicSourceClient._parse_market_breadth_csv(breadth_csv)
    advancing = PublicSourceClient._parse_market_ad_csv(ad_csv)

    assert breadth[next(iter(breadth))] == pytest.approx(41.15)
    assert advancing[next(iter(advancing))] == pytest.approx(59.2)


def test_forward_pe_parser_and_percentile_points():
    raw = "date,forward_pe\n" + "\n".join(
        f"2020-01-{day:02d},{10 + day}" for day in range(1, 11)
    ) + "\n"
    points = PublicSourceClient._parse_forward_pe_csv(raw)
    assert len(points) == 10
    scored = PublicSourceClient._forward_pe_percentile_points(
        points,
        lookback=5,
        min_observations=5,
        output_points=3,
    )
    assert len(scored) == 3
    assert scored[-1].value == pytest.approx(90.0)


def test_forward_pe_percentile_fails_closed_on_short_history():
    points = PublicSourceClient._parse_forward_pe_csv(
        "date,forward_pe\n2026-10-08,20.1\n2026-10-09,20.2\n"
    )
    with pytest.raises(ValueError, match="insufficient history"):
        PublicSourceClient._forward_pe_percentile_points(
            points,
            lookback=5,
            min_observations=5,
        )


def test_cftc_parser_normalizes_leveraged_net_by_open_interest():
    raw = """date,all,am_long,am_short,am_net,lev_long,lev_short,lev_net
2026-09-29,2000000,1100000,-200000,900000,120000,-500000,-380000
2026-10-06,1900000,1090000,-190000,900000,110000,-530000,-420000
"""
    points = PublicSourceClient._parse_cftc_sp500_tff_csv(raw)
    assert len(points) == 2
    assert points[0].value == pytest.approx(-19.0)
    assert points[1].value == pytest.approx(-22.1052631579)


def test_rolling_zscore_points_returns_signed_zscore():
    raw = "date,all,am_long,am_short,am_net,lev_long,lev_short,lev_net\n"
    rows = []
    for i in range(1, 61):
        # Keep open interest fixed and move leveraged net lower each week.
        rows.append(
            f"2025-{1 + (i - 1)//5:02d}-{1 + (i - 1)%5:02d},1000000,0,0,0,0,0,{-100000 - i*1000}"
        )
    points = PublicSourceClient._parse_cftc_sp500_tff_csv(raw + "\n".join(rows) + "\n")
    scored = PublicSourceClient._rolling_zscore_points(
        points,
        lookback=52,
        min_observations=20,
        output_points=3,
    )
    assert len(scored) == 3
    assert scored[-1].value < 0


def test_cboe_put_call_parser_reads_official_table_and_session_date():
    page = """
    <div data-date="2026-10-09"></div>
    <table>
      <tr><td>TOTAL PUT/CALL RATIO</td><td class="value">0.82</td></tr>
      <tr><td>INDEX PUT/CALL RATIO</td><td>1.13</td></tr>
    </table>
    """
    points = PublicSourceClient._parse_cboe_put_call_html(page)
    assert len(points) == 1
    assert points[0].date.isoformat() == "2026-10-09"
    assert points[0].value == pytest.approx(0.82)


def test_cboe_put_call_parser_fails_closed_without_total_ratio():
    with pytest.raises(ValueError, match="total ratio not found"):
        PublicSourceClient._parse_cboe_put_call_html(
            '<div data-date="2026-10-09">INDEX PUT/CALL RATIO 1.13</div>'
        )


def test_aaii_parser_returns_bull_minus_bear_spread():
    page = """
    <table>
      <tr><td>Oct 7</td><td>40.3%</td><td>20.8%</td><td>39.0%</td></tr>
      <tr><td>Sep 30</td><td>34.6%</td><td>18.9%</td><td>46.5%</td></tr>
      <tr><td>Sep 23</td><td>32.7%</td><td>19.2%</td><td>48.1%</td></tr>
    </table>
    """
    from datetime import date

    points = PublicSourceClient._parse_aaii_sentiment_html(
        page,
        today=date(2026, 10, 11),
    )
    assert [point.date.isoformat() for point in points] == [
        "2026-09-23",
        "2026-09-30",
        "2026-10-07",
    ]
    assert points[-1].value == pytest.approx(1.3)


def test_aaii_parser_handles_year_boundary():
    page = """
    <table>
      <tr><td>Jan 7</td><td>40.0%</td><td>20.0%</td><td>40.0%</td></tr>
      <tr><td>Dec 31</td><td>30.0%</td><td>20.0%</td><td>50.0%</td></tr>
    </table>
    """
    from datetime import date

    points = PublicSourceClient._parse_aaii_sentiment_html(
        page,
        today=date(2027, 1, 8),
    )
    assert points[0].date.isoformat() == "2026-12-31"
    assert points[1].date.isoformat() == "2027-01-07"


def test_nasdaq_composite_parser_reads_official_closes():
    from datetime import date

    from risk29_engine.scoring import SeriesPoint

    body = {
        "data": {
            "tradesTable": {
                "rows": [
                    {"date": "11/20/2026", "close": "22,617.73"},
                    {"date": "11/19/2026", "close": "23,879.20"},
                ]
            }
        }
    }
    points = PublicSourceClient._parse_nasdaq_composite_history(body)
    assert [point.date for point in points] == [
        date(2026, 11, 19),
        date(2026, 11, 20),
    ]
    assert points[-1].value == pytest.approx(22617.73)

    base = [SeriesPoint(date(2026, 11, 19), 23879.20)]
    extended = PublicSourceClient._extend_with_newer_closes(base, points)
    assert extended[-1].date == date(2026, 11, 20)

    mismatched = PublicSourceClient._extend_with_newer_closes(
        [SeriesPoint(date(2026, 11, 19), 100.0)],
        points,
    )
    assert len(mismatched) == 1
    assert mismatched[0].date == date(2026, 11, 19)
    assert mismatched[0].value == pytest.approx(100.0)


def _observations():
    return {
        "observations": [
            {"date": "2026-11-26", "value": "."},
            {"date": "2026-11-27", "value": "7100.5"},
            {"date": "2026-11-25", "value": "7000"},
        ]
    }


@pytest.mark.asyncio
async def test_fred_uses_official_api_when_key_is_set(monkeypatch):
    monkeypatch.setenv("FRED_API_KEY", "test-key-not-real")
    monkeypatch.delenv("EULERPOOL_API_KEY", raising=False)
    client = PublicSourceClient()
    seen = {}

    async def fake_json(url, *, params=None):
        if "api.stlouisfed.org" in str(url):
            seen["url"] = url
            seen["params"] = dict(params or {})
            return _observations()
        raise httpx.ConnectError("official close append unavailable")

    monkeypatch.setattr(client, "_get_json", fake_json)
    monkeypatch.setattr(
        client,
        "_get_text",
        AsyncMock(side_effect=AssertionError("fredgraph should not be called")),
    )

    points = await client.fred("SP500")

    assert seen["url"] == FRED_API_URL
    assert seen["params"]["series_id"] == "SP500"
    assert seen["params"]["api_key"] == "test-key-not-real"
    assert seen["params"]["observation_start"]
    assert [point.value for point in points] == pytest.approx([7000.0, 7100.5])


@pytest.mark.asyncio
async def test_fred_graph_remains_keyless_without_secret(monkeypatch):
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    monkeypatch.delenv("EULERPOOL_API_KEY", raising=False)
    client = PublicSourceClient()
    seen = {}

    async def fake_text(url, *, params=None):
        seen["url"] = url
        seen["params"] = dict(params or {})
        return "observation_date,SP500\n2026-11-27,7100.5\n2026-11-26,.\n"

    monkeypatch.setattr(client, "_get_text", fake_text)
    async def fake_json(url, *, params=None):
        if "api.stlouisfed.org" in str(url):
            raise AssertionError("FRED API should not be called")
        raise httpx.ConnectError("official close append unavailable")

    monkeypatch.setattr(client, "_get_json", fake_json)

    points = await client.fred("SP500")

    assert seen["url"] == FRED_URL
    assert seen["params"]["id"] == "SP500"
    assert points[-1].value == pytest.approx(7100.5)


@pytest.mark.asyncio
async def test_fred_api_error_omits_secret(monkeypatch):
    secret = "super-secret-value"
    monkeypatch.setenv("FRED_API_KEY", secret)
    monkeypatch.delenv("EULERPOOL_API_KEY", raising=False)
    client = PublicSourceClient()
    request = httpx.Request(
        "GET",
        f"{FRED_API_URL}?series_id=SP500&api_key={secret}",
    )
    response = httpx.Response(403, request=request, text='{"error_code":403}')

    async def fake_json(url, *, params=None):
        raise httpx.HTTPStatusError("boom", request=request, response=response)

    monkeypatch.setattr(client, "_get_json", fake_json)

    with pytest.raises(ValueError, match="FRED API SP500: HTTP 403") as exc_info:
        await client.fred("SP500")

    assert secret not in str(exc_info.value)


def test_fred_api_parser_skips_missing_and_sorts():
    points = PublicSourceClient._parse_fred_api_observations("SP500", _observations())
    assert [point.date.isoformat() for point in points] == ["2026-11-25", "2026-11-27"]


def test_treasury_csv_spread_skips_missing_tenors():
    text = (
        'Date,"2 Yr","10 Yr"\n'
        "11/28/2026,4.70,4.90\n"
        "12/01/2026,4.84,5.06\n"
        "12/02/2026,N/A,5.10\n"
    )
    points = PublicSourceClient._parse_treasury_csv(text)
    assert [point.date.isoformat() for point in points] == ["2026-11-28", "2026-12-01"]
    assert points[-1].value == pytest.approx(0.22)


def _http_status(url: str, status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", url)
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError("missing", request=request, response=response)


@pytest.mark.asyncio
async def test_treasury_curve_reads_new_artifacts_when_month_xml_404s(monkeypatch):
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    client = PublicSourceClient()
    csv_body = 'Date,"2 Yr","10 Yr"\n11/28/2026,4.70,4.90\n12/01/2026,4.84,5.06\n'

    async def fake_text(url, *, params=None):
        if "par-yield-curve-rates-" in url or url.endswith("current-month.csv"):
            return csv_body
        raise _http_status(url, 404)

    async def fake_json(url, *, params=None):
        return {"current": {"Date": "12/01/2026", "2 Yr": "4.84", "10 Yr": "5.06"}}

    monkeypatch.setattr(client, "_get_text", fake_text)
    monkeypatch.setattr(client, "_get_json", fake_json)

    points = await client.treasury_curve()

    assert points[-1].date.isoformat() == "2026-12-01"
    assert points[-1].value == pytest.approx(0.22)


@pytest.mark.asyncio
async def test_treasury_month_404_falls_back_to_previous_month(monkeypatch):
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    client = PublicSourceClient()
    now = datetime.now(timezone.utc)
    current = f"{now.year:04d}{now.month:02d}"
    month = now.month - 1
    year = now.year
    if month <= 0:
        year -= 1
        month += 12
    previous = f"{year:04d}{month:02d}"
    xml = (
        "<m:properties>"
        "<d:NEW_DATE>2026-11-28T00:00:00</d:NEW_DATE>"
        "<d:BC_2YEAR>4.10</d:BC_2YEAR>"
        "<d:BC_10YEAR>4.40</d:BC_10YEAR>"
        "</m:properties>"
    )

    async def fake_text(url, *, params=None):
        if "pages/xml" in url and previous in url:
            return xml
        raise _http_status(url, 404)

    async def fake_json(url, *, params=None):
        raise _http_status(url, 404)

    monkeypatch.setattr(client, "_get_text", fake_text)
    monkeypatch.setattr(client, "_get_json", fake_json)

    points = await client.treasury_curve()

    assert current != previous
    assert points[-1].date == date(2026, 11, 28)
    assert points[-1].value == pytest.approx(0.30)


@pytest.mark.asyncio
async def test_treasury_curve_uses_fred_spread_when_treasury_is_down(monkeypatch):
    monkeypatch.setenv("FRED_API_KEY", "test-key-not-real")
    client = PublicSourceClient()

    async def fake_text(url, *, params=None):
        raise _http_status(url, 404)

    async def fake_json(url, *, params=None):
        raise _http_status(url, 404)

    async def fake_fred(series_id):
        assert series_id == "T10Y2Y"
        return [SeriesPoint(date(2026, 12, 1), 0.22)]

    monkeypatch.setattr(client, "_get_text", fake_text)
    monkeypatch.setattr(client, "_get_json", fake_json)
    monkeypatch.setattr(client, "fred", fake_fred)

    points = await client.treasury_curve()

    assert points[-1].value == pytest.approx(0.22)
    assert "test-key-not-real" not in str(points)


def test_fred_api_parser_fails_closed_without_observations():
    with pytest.raises(ValueError, match="no usable observations"):
        PublicSourceClient._parse_fred_api_observations(
            "SP500",
            {"observations": [{"date": "2026-11-27", "value": "."}]},
        )


def _official_cftc_row(observed="2026-12-14", short="500"):
    return {"cftc_contract_market_code": "13874+", "report_date_as_yyyy_mm_dd": observed + "T00:00:00.000",
            "open_interest_all": "2000", "lev_money_positions_long": "100", "lev_money_positions_short": short}


def test_cftc_official_contract_and_normalization():
    row = _official_cftc_row()
    parse = PublicSourceClient._parse_cftc_official
    points = parse([row], date(2026, 12, 18))
    assert points[0].value == -20
    with pytest.raises(ValueError, match="invalid contract"):
        parse([{**row, "cftc_contract_market_code": "13874A"}], date(2026, 12, 18))
    with pytest.raises(ValueError, match="duplicate"):
        parse([row, row], date(2026, 12, 18))
    with pytest.raises(ValueError, match="duplicate"):
        parse([_official_cftc_row(short="NaN")], date(2026, 12, 18))


@pytest.mark.asyncio
async def test_cftc_official_api_uses_exact_contract_and_full_lookback(monkeypatch):
    from datetime import timedelta

    client = PublicSourceClient()
    rows = [_official_cftc_row((date(2026, 12, 14) - timedelta(weeks=i)).isoformat(), str(500 + i))
            for i in range(220)]
    # A second observation in the same ISO week must not shorten the 3Y lookback.
    rows.append(_official_cftc_row("2026-12-16", "550"))
    load = AsyncMock(return_value=rows)
    monkeypatch.setattr(client, "_get_json", load)
    result = await client.cftc_equity_positioning()
    assert result[-1].date == date(2026, 12, 16)
    assert result[-2].date == date(2026, 12, 7)
    assert load.call_args.args[0] == "https://publicreporting.cftc.gov/resource/gpe5-46if.json"
    assert load.call_args.kwargs["params"]["cftc_contract_market_code"] == "13874+"
    load.return_value = rows[:155]
    with pytest.raises(ValueError, match="insufficient history"):
        await client.cftc_equity_positioning()


def test_treasury_real_yield_csv_reads_10y_column():
    text = (
        'Date,"5 YR","7 YR","10 YR","20 YR","30 YR"\n'
        "12/28/2026,2.70,2.77,2.87,3.12,3.27\n"
        "12/24/2026,2.70,2.77,2.87,3.13,3.27\n"
        "12/23/2026,N/A,2.77,N/A,3.11,3.26\n"
    )
    points = PublicSourceClient._parse_treasury_real_yield_csv(text)
    assert [point.date.isoformat() for point in points] == ["2026-12-24", "2026-12-28"]
    assert points[-1].value == pytest.approx(2.87)
    assert points[-1].source == "U.S. Treasury"


def test_treasury_real_yield_xml_reads_tc_10year():
    xml = (
        "<m:properties>"
        "<d:NEW_DATE>2026-12-28T00:00:00</d:NEW_DATE>"
        "<d:TC_10YEAR>2.87</d:TC_10YEAR>"
        "</m:properties>"
    )
    points = PublicSourceClient._parse_treasury_real_yield_xml(xml)
    assert points[-1].date == date(2026, 12, 28)
    assert points[-1].value == pytest.approx(2.87)


@pytest.mark.asyncio
async def test_treasury_real_yield_fetches_previous_year_csv(monkeypatch):
    client = PublicSourceClient()
    seen: list[str] = []

    async def fake_text(url, *, params=None):
        seen.append(url)
        if "daily-treasury-rates.csv/2025/" in url:
            return 'Date,"10 YR"\n12/31/2025,1.93\n'
        if "daily-treasury-rates.csv/2026/" in url:
            return 'Date,"10 YR"\n01/02/2026,1.94\n'
        raise _http_status(url, 404)

    monkeypatch.setattr(client, "_get_text", fake_text)
    monkeypatch.setattr(
        "risk29_engine.sources.datetime",
        type("FrozenDateTime", (), {
            "now": staticmethod(lambda tz=None: datetime(2026, 1, 5, tzinfo=timezone.utc)),
            "strptime": datetime.strptime,
        }),
    )

    points = await client.treasury_real_yield()
    assert any("daily-treasury-rates.csv/2025/" in url for url in seen)
    assert any("daily-treasury-rates.csv/2026/" in url for url in seen)
    assert points[-1].date == date(2026, 1, 2)


@pytest.mark.asyncio
async def test_dfii10_falls_back_to_fred_when_treasury_real_yield_fails(monkeypatch):
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    client = PublicSourceClient()

    async def fake_text(url, *, params=None):
        if "fredgraph.csv" in url or "id=DFII10" in str(params):
            return "observation_date,DFII10\n2026-12-24,2.86\n"
        raise _http_status(url, 503)

    monkeypatch.setattr(client, "_get_text", fake_text)
    points = await client.fred("DFII10")
    assert points[-1].date == date(2026, 12, 24)
    assert points[-1].value == pytest.approx(2.86)


def _eulerpool_body():
    return {
        "symbol": "^GSPC",
        "name": "S&P 500",
        "currency": "USD",
        "variant": "price",
        "latest": {"timestamp": 1798416000000, "price": 7418.97},
        "quotes": [
            {"timestamp": 1798070400000, "price": 7430.93},
            {"timestamp": 1798416000000, "price": 7418.97},
        ],
    }


def test_eulerpool_sp500_parser_reads_utc_session_dates():
    points = PublicSourceClient._parse_eulerpool_sp500(_eulerpool_body(), date(2026, 12, 29))
    assert [point.date.isoformat() for point in points] == ["2026-12-24", "2026-12-28"]
    assert points[-1].value == pytest.approx(7418.97)


@pytest.mark.asyncio
async def test_sp500_appends_eulerpool_closes_when_overlap_matches(monkeypatch):
    monkeypatch.setenv("EULERPOOL_API_KEY", "eulerpool-test-key")
    client = PublicSourceClient()
    base = [SeriesPoint(date(2026, 12, 24), 7430.93)]
    seen = {}

    async def fake_json(url, *, params=None, headers=None, retry_attempts=None):
        seen["url"] = url
        seen["headers"] = dict(headers or {})
        seen["retry_attempts"] = retry_attempts
        seen["params"] = params
        return _eulerpool_body()

    monkeypatch.setattr(client, "_get_json", fake_json)
    points = await client._extend_sp500(base, date(2026, 12, 29))
    assert seen["url"] == "https://api.eulerpool.com/api/1/index/quotes/sp500"
    assert seen["headers"]["Authorization"] == "Bearer eulerpool-test-key"
    assert seen["params"] is None
    assert seen["retry_attempts"] == 1
    assert points[-1].date == date(2026, 12, 28)
    assert points[-1].value == pytest.approx(7418.97)


@pytest.mark.asyncio
async def test_sp500_skips_eulerpool_when_key_is_unset(monkeypatch):
    monkeypatch.delenv("EULERPOOL_API_KEY", raising=False)
    client = PublicSourceClient()
    base = [SeriesPoint(date(2026, 12, 24), 7430.93)]

    async def fake_json(url, *, params=None, headers=None, retry_attempts=None):
        raise AssertionError("Eulerpool should not be called without a key")

    monkeypatch.setattr(client, "_get_json", fake_json)
    points = await client._extend_sp500(base, date(2026, 12, 29))
    assert points == base


@pytest.mark.asyncio
async def test_sp500_eulerpool_outage_leaves_fred_series_unchanged(monkeypatch):
    monkeypatch.setenv("EULERPOOL_API_KEY", "eulerpool-test-key")
    client = PublicSourceClient()
    base = [SeriesPoint(date(2026, 12, 24), 7430.93)]

    async def fake_json(url, *, params=None, headers=None, retry_attempts=None):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(client, "_get_json", fake_json)
    points = await client._extend_sp500(base, date(2026, 12, 29))
    assert points == base


@pytest.mark.asyncio
async def test_sp500_overlap_mismatch_does_not_splice_eulerpool(monkeypatch):
    monkeypatch.setenv("EULERPOOL_API_KEY", "eulerpool-test-key")
    client = PublicSourceClient()
    base = [SeriesPoint(date(2026, 12, 24), 100.0)]

    async def fake_json(url, *, params=None, headers=None, retry_attempts=None):
        return _eulerpool_body()

    monkeypatch.setattr(client, "_get_json", fake_json)
    points = await client._extend_sp500(base, date(2026, 12, 29))
    assert points == base


@pytest.mark.asyncio
async def test_eulerpool_is_requested_once_per_run(monkeypatch):
    monkeypatch.setenv("EULERPOOL_API_KEY", "eulerpool-test-key")
    client = PublicSourceClient()
    calls = {"count": 0}

    async def fake_json(url, *, params=None, headers=None, retry_attempts=None):
        calls["count"] += 1
        return _eulerpool_body()

    monkeypatch.setattr(client, "_get_json", fake_json)
    first = await client._extend_sp500(
        [SeriesPoint(date(2026, 12, 24), 7430.93)],
        date(2026, 12, 29),
    )
    second = await client._extend_sp500(
        [SeriesPoint(date(2026, 12, 24), 7430.93)],
        date(2026, 12, 29),
    )
    assert calls["count"] == 1
    assert first[-1].date == date(2026, 12, 28)
    assert second[-1].date == date(2026, 12, 28)


@pytest.mark.asyncio
async def test_eulerpool_error_omits_secret(monkeypatch, caplog):
    secret = "eulerpool-super-secret"
    monkeypatch.setenv("EULERPOOL_API_KEY", secret)
    client = PublicSourceClient()
    request = httpx.Request(
        "GET",
        "https://api.eulerpool.com/api/1/index/quotes/sp500",
        headers={"Authorization": f"Bearer {secret}"},
    )
    response = httpx.Response(401, request=request, text="unauthorized")

    async def fake_json(url, *, params=None, headers=None, retry_attempts=None):
        raise httpx.HTTPStatusError("boom", request=request, response=response)

    monkeypatch.setattr(client, "_get_json", fake_json)
    with caplog.at_level("WARNING"):
        points = await client._extend_sp500(
            [SeriesPoint(date(2026, 12, 24), 7430.93)],
            date(2026, 12, 29),
        )
    assert points[-1].value == pytest.approx(7430.93)
    assert secret not in caplog.text
    assert "HTTP 401" in caplog.text
