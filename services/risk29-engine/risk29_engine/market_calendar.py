from datetime import timedelta
from functools import lru_cache

import exchange_calendars as xcals
import pandas as pd

@lru_cache(maxsize=1)
def _calendar():
    return xcals.get_calendar("XNYS")

def completed_session(now, *, grace_hours=0):
    """Last completed XNYS session; includes holidays, DST and early closes."""
    cal = _calendar()
    cutoff = pd.Timestamp(now - timedelta(hours=grace_hours))
    day = pd.Timestamp(cutoff.date())
    session = cal.date_to_session(day, direction="previous")
    if cal.session_close(session) > cutoff:
        session = cal.previous_session(session)
    return session.date()


def market_freshness(as_of, now, freshness):
    """Allow one hour for publication, never accept an unclosed session."""
    completed = completed_session(now)
    expected = completed_session(now, grace_hours=1)
    if as_of > completed or not _calendar().is_session(pd.Timestamp(as_of)):
        raise ValueError(f"Invalid or unfinished market session: {as_of}")
    if as_of >= expected:
        return freshness, None
    prior = _calendar().previous_session(pd.Timestamp(expected)).date()
    status = "stale" if as_of < prior or freshness == "stale" else "delayed"
    return status, f"Market close coverage: expected {expected}, observed {as_of}"
