"""One immutable set of daily inputs per live publication, with dated evidence."""
from __future__ import annotations

import asyncio
import csv
import io
import math
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from .scoring import SeriesPoint

SOFR_URL = "https://markets.newyorkfed.org/api/rates/secured/sofr/last/10.json"
REAL_URL = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
            "pages/xml?data=daily_treasury_real_yield_curve&field_tdr_date_value=")
REAL_CSV = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
            "daily-treasury-rates.csv/{year}/all?type=daily_treasury_real_yield_curve"
            "&field_tdr_date_value={year}&page&_format=csv")
REAL_SOURCE = "US Treasury 10Y par real yield"
DAILY = frozenset({"SP500", "DFII10", "SOFR", "IORB", "BAA10Y", "BAMLH0A0HYM2",
                   "BAMLC0A0CM", "BAMLH0A3HYC", "BAMLH0A1HYBB"})
FETCH_ERRORS = (httpx.HTTPError, OSError, ValueError, TypeError, KeyError, ET.ParseError)


def real_points(body):
    # Reject the nominal BC_10YEAR field and the long-term real average.
    points = []
    for row in ET.fromstring(body).findall(".//{*}properties"):
        stamp = row.findtext("{*}NEW_DATE")
        value = row.findtext("{*}TC_10YEAR")
        if stamp and value and value.strip():
            points.append(SeriesPoint(date.fromisoformat(stamp[:10]), float(value), REAL_SOURCE))
    return points


def real_csv(body):
    rows = csv.DictReader(io.StringIO(body.lstrip("\ufeff")))
    if rows.fieldnames != ["Date", "5 YR", "7 YR", "10 YR", "20 YR", "30 YR"]:
        raise ValueError("Unexpected Treasury real yield schema")
    return [SeriesPoint(datetime.strptime(row["Date"], "%m/%d/%Y").date(),
                        float(row["10 YR"]), REAL_SOURCE) for row in rows
            if row.get("10 YR") not in ("", "N/A", "NA", None)]


def sofr_points(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("refRates"), list):
        raise ValueError("Invalid NY Fed response")
    points = []
    for row in payload["refRates"]:
        if not isinstance(row, dict) or row.get("type") != "SOFR" or isinstance(row.get("percentRate"), bool):
            raise ValueError("Unexpected reference rate")
        points.append(SeriesPoint(date.fromisoformat(row["effectiveDate"]),
                                  float(row["percentRate"]), "NY Fed SOFR"))
    return points


def reconcile(base, extra, end, sessions=None):
    """Append actual observations only. Reject conflicts, gaps in SPX, and thin anchors."""
    if len(base) < 2 or not extra:
        raise ValueError("No overlap")
    by_day = {}
    for point in extra:
        if point.date in by_day or point.date > end or not math.isfinite(point.value):
            raise ValueError("Invalid observation")
        if sessions is not None and (point.date not in sessions or point.value <= 0):
            raise ValueError("Invalid close")
        by_day[point.date] = point
    last = base[-1].date
    for point in base[-2:]:
        if point.date not in by_day:
            raise ValueError("Missing anchor")
    for point in base:
        if point.date in by_day and not math.isclose(
                point.value, by_day[point.date].value, rel_tol=0, abs_tol=1e-8):
            raise ValueError("Conflicting overlap")
    days = sorted(day for day in by_day if day > last)
    if sessions is not None and days and set(days) != {d for d in sessions if last < d <= end}:
        raise ValueError("Incomplete session coverage")
    return [*base, *(by_day[day] for day in days)]


class PublicationInputs:
    """Wrap the publisher's short-lived client. Never share results across runs."""

    def __init__(self, client, now, session, sessions):
        self.client = client
        self.now = now.astimezone(ZoneInfo("America/New_York"))
        self.session = session
        self.sessions = sessions
        self.tasks = {}
        self.checks = {}

    def __getattr__(self, name):
        return getattr(self.client, name)

    async def fred(self, series):
        # Oil shock and cross-asset correlation share the EIA release record.
        # A second request could reset provider_health while the first returns.
        if series not in DAILY and series != "DCOILWTICO":
            return await self.client.fred(series)
        if series not in self.tasks:
            fetch = self.client.fred if series == "DCOILWTICO" else self._daily
            self.tasks[series] = asyncio.create_task(fetch(series))
        return await self.tasks[series]

    async def _daily(self, series):
        check = self.checks[series] = {"status": "primary_error"}
        try:
            base = await self.client.fred(series)
        except FETCH_ERRORS:
            # Retry once through the existing client, retaining full lookback.
            base = await self.client.fred(series)
        if not base:
            return base
        last = base[-1].date
        check.update(primaryAsOf=last.isoformat(), status="primary", asOf=last.isoformat())
        # XNYS controls SPX only. Reference rates have their own publication days.
        end = self.session if series == "SP500" else self.now.date()
        if series != "SP500" and (series == "SOFR" or self.now.hour < 18):
            end -= timedelta(days=1)
        while end.weekday() >= 5:
            end -= timedelta(days=1)
        if last >= end or (end - last).days > 21 or len(base) < 2 or base[-2].date >= last:
            return base
        try:
            async with asyncio.timeout(12):
                if series == "SOFR":
                    check["route"] = "NY Fed SOFR"
                    extra = sofr_points(await self.client._get_json(SOFR_URL))
                elif series == "DFII10":
                    check["route"] = REAL_SOURCE
                    extra = []
                    for year in sorted({base[-2].date.year, end.year}):
                        try:
                            yearly = real_csv(await self.client._get_text(REAL_CSV.format(year=year)))
                        except FETCH_ERRORS + (csv.Error,):
                            yearly = []
                        if not yearly or max(p.date for p in yearly) <= last:
                            try:
                                xml = real_points(await self.client._get_text(REAL_URL + str(year)))
                                if xml and (not yearly or max(p.date for p in xml) > max(p.date for p in yearly)):
                                    yearly = xml
                            except FETCH_ERRORS:
                                pass
                        extra.extend(yearly)
                    extra = [p for p in extra if p.date <= end]
                elif self.client._fred_api_key():
                    # Recheck a short observation window, avoiding a cached 550-day response.
                    check["route"] = "FRED recent observations"
                    extra = await self.client._fred_api(series, base[-2].date, end)
                else:
                    return base
                if series in {"DFII10", "SOFR"} and any(abs(p.value) > 100 for p in extra):
                    raise ValueError("Invalid rate units")
                sessions = self.sessions(base[-2].date, end) if series == "SP500" else None
                result = reconcile(base, extra, end, sessions)
        except FETCH_ERRORS:
            check["status"] = "secondary_unverified"
            return base
        check.update(status="extended" if len(result) > len(base) else "no_new_observation",
                     asOf=result[-1].date.isoformat())
        return result


def usable(signal):
    return (signal.state != "unavailable" and signal.freshness in {"fresh", "delayed"}
            and signal.value is not None and signal.riskScore is not None)


def coverage_receipt(snapshot, checks):
    # Include only registry identifiers, observation dates and fixed labels.
    # Never serialize exceptions, URLs with parameters, payloads or credentials.
    return {
        "generatedAt": snapshot.generatedAt,
        "usable": sum(usable(s) for s in snapshot.signals),
        "excluded": [{"id": s.id, "asOf": s.asOf, "freshness": s.freshness}
                     for s in snapshot.signals if not usable(s)],
        "dailySources": checks,
    }
