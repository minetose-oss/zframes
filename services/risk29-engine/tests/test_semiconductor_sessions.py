import io
import sys
from pathlib import Path
from unittest.mock import patch

import exchange_calendars as xcals
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "risk29"))
import live_semiconductor as semi


def test_exact_220_sessions_or_gap(tmp_path, monkeypatch):
    end = pd.Timestamp("2026-12-17")
    cal = xcals.get_calendar("XNYS")
    dates = [d.date().isoformat() for d in cal.sessions_in_range(cal.session_offset(end, -219), end)]
    monkeypatch.setattr(semi, "ROOT", tmp_path)

    def response(rows):
        return io.BytesIO(("Date,Close,Volume\n" + "\n".join(f"{d},100,1000" for d in rows)).encode())

    with patch.object(semi.urllib.request, "urlopen", return_value=response(dates)):
        out = semi.fetch_stooq("SMH", "2026-12-17")
    assert out["cutoff"] == "2026-12-17"
    assert out["sessions"] == 220

    with patch.object(semi.urllib.request, "urlopen", return_value=response(dates[:-1])):
        with pytest.raises(ValueError, match="coverage incomplete"):
            semi.fetch_stooq("SMH", "2026-12-17")
