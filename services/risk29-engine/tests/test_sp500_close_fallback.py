from datetime import date, datetime, timezone
from unittest.mock import AsyncMock

import pytest

from risk29_engine.market_calendar import completed_market_session
from risk29_engine.scoring import SeriesPoint
from risk29_engine.sources import FMP_SP500_SOURCE, PublicSourceClient


NOW = datetime(2026, 12, 10, 1, 30, tzinfo=timezone.utc)
BASE = [SeriesPoint(date(2026, 12, 7), 7222.54), SeriesPoint(date(2026, 12, 8), 7257.08)]


def row(day, close, symbol="^GSPC"):
    return {"symbol": symbol, "date": day, "close": close}


ROWS = [row("2026-12-09", 7258.07), row("2026-12-08", 7257.08), row("2026-12-07", 7222.54)]


def test_regular_close_calendar_checks_cutoff_and_early_close():
    assert completed_market_session(NOW).date() == date(2026, 12, 9)
    assert completed_market_session(datetime(2026, 12, 9, 20, 59, tzinfo=timezone.utc)).date() == date(2026, 12, 8)
    assert completed_market_session(datetime(2026, 11, 27, 18, tzinfo=timezone.utc)).date() == date(2026, 11, 27)


async def test_spx_lag_is_reconciled_and_labeled(monkeypatch):
    monkeypatch.setenv("RISK29_SP500_FMP_PUBLISH_KEY", "mock-key")
    client = PublicSourceClient()
    fetch = AsyncMock(return_value=ROWS)
    monkeypatch.setattr(client, "_get_json", fetch)
    points = await client._extend_sp500(BASE, NOW)
    assert points == [*BASE, SeriesPoint(date(2026, 12, 9), 7258.07, FMP_SP500_SOURCE)]
    assert fetch.call_args.kwargs["params"]["to"] == "2026-12-09"
    assert client.provider_health["SP500"]["fallbackStatus"] == "reconciled"
    assert "mock-key" not in str(client.provider_health)
    assert await client._extend_sp500(points, NOW) == points
    assert fetch.call_count == 1


@pytest.mark.parametrize("rows", [ROWS[:2], ROWS[1:],
    [*ROWS[:2], row("2026-12-07", 7200)],
    [row("2026-12-09", 7258.07, "SPY"), *ROWS[1:]],
    [row("2026-12-09", float("nan")), *ROWS[1:]],
    [*ROWS, row("2026-12-10", 7259)], [*ROWS, ROWS[0]]])
async def test_spx_bad_fallback_does_not_mark_fresh(monkeypatch, rows):
    monkeypatch.setenv("RISK29_SP500_FMP_PUBLISH_KEY", "mock-key")
    client = PublicSourceClient()
    monkeypatch.setattr(client, "_get_json", AsyncMock(return_value=rows))
    assert await client._extend_sp500(BASE, NOW) == BASE
    assert client.provider_health["SP500"]["closeCoverage"] == "delayed"
    assert client.provider_health["SP500"]["fallbackStatus"] == "unverified"


async def test_spx_fallback_is_opt_in(monkeypatch):
    monkeypatch.delenv("RISK29_SP500_FMP_PUBLISH_KEY", raising=False)
    client = PublicSourceClient()
    fetch = AsyncMock()
    monkeypatch.setattr(client, "_get_json", fetch)
    assert await client._extend_sp500(BASE, NOW) == BASE
    fetch.assert_not_called()
    assert client.provider_health["SP500"]["fallbackStatus"] == "not_configured"
