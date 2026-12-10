from datetime import timedelta
from functools import lru_cache

import exchange_calendars as xcals
import pandas as pd

@lru_cache(maxsize=1)
def _calendar():
    return xcals.get_calendar("XNYS")


def completed_market_session(now):
    """Latest completed regular US equity session, including early closes."""
    cal = _calendar()
    cutoff = pd.Timestamp(now)
    session = cal.date_to_session(pd.Timestamp(cutoff.date()), direction="previous")
    return cal.previous_session(session) if cal.session_close(session) > cutoff else session


def regular_session_dates(start, end):
    return [session.date() for session in _calendar().sessions_in_range(start, end)]


def market_freshness(as_of, now, freshness):
    """Daily US index observations must cover the last completed session.
    Allow 60 minutes after scheduled close for publication.
    """
    cal = _calendar()
    session = completed_market_session(now - timedelta(hours=1))
    expected = session.date()
    if as_of >= expected:
        return freshness, None
    prior = cal.previous_session(session).date()
    status = "stale" if as_of < prior or freshness == "stale" else "delayed"
    return status, f"Market close coverage: expected {expected}, observed {as_of}"
