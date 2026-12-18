from datetime import date, datetime, timezone

from risk29_engine.market_calendar import market_freshness


def test_latest_close():
    now = datetime(2026, 11, 25, 2, tzinfo=timezone.utc)
    assert market_freshness(date(2026, 11, 24), now, "fresh") == ("fresh", None)
    assert market_freshness(date(2026, 11, 23), now, "fresh")[0] == "delayed"
    assert market_freshness(date(2026, 11, 20), now, "fresh")[0] == "stale"


def test_thanksgiving_and_early_close():
    now = datetime(2026, 11, 27, 17, tzinfo=timezone.utc)
    assert market_freshness(date(2026, 11, 25), now, "fresh") == ("fresh", None)
    now = datetime(2026, 11, 27, 20, tzinfo=timezone.utc)
    assert market_freshness(date(2026, 11, 25), now, "fresh")[0] == "delayed"


def test_publication_grace():
    now = datetime(2026, 11, 24, 21, 30, tzinfo=timezone.utc)
    assert market_freshness(date(2026, 11, 23), now, "fresh") == ("fresh", None)


def test_unclosed_or_non_session_is_not_fresh():
    import pytest

    now = datetime(2026, 12, 17, 20, 35, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="unfinished"):
        market_freshness(date(2026, 12, 17), now, "fresh")
    with pytest.raises(ValueError, match="Invalid"):
        market_freshness(date(2026, 12, 13), now, "fresh")
