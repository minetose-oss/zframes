import asyncio
import json
import unittest
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from risk29_engine.daily_recovery import (
    PublicationInputs, coverage_receipt, real_csv, real_points, reconcile, sofr_points,
)
from risk29_engine.scoring import SeriesPoint, spread_series


def point(day, value=2.5):
    return SeriesPoint(date(2026, 12, day), value)


BASE = [point(23), point(24)]
XML = """<feed xmlns:m="meta" xmlns:d="data"><entry><content><m:properties>
<d:NEW_DATE>2026-12-28T00:00:00</d:NEW_DATE>
<d:BC_10YEAR>4.1</d:BC_10YEAR><d:TC_10YEAR>1.9</d:TC_10YEAR>
</m:properties></content></entry></feed>"""


class Checks(unittest.TestCase):
    def test_real_only(self):
        self.assertEqual(real_points(XML)[0].value, 1.9)
        self.assertEqual(real_points(XML.replace("TC_10YEAR", "TC_5YEAR")), [])

    def test_real_csv_rejects_nominal(self):
        with self.assertRaises(ValueError):
            real_csv("Date,2 YR,5 YR,10 YR\n12/28/2026,1,2,3")

    def test_no_splicing(self):
        for extra in [[], [point(24)], BASE + [point(24)], [point(23), point(24, 3)],
                      BASE + [point(29)], BASE + [point(28, float("nan"))]]:
            with self.assertRaises(ValueError):
                reconcile(BASE, extra, point(28).date)

    def test_no_partial_spx(self):
        with self.assertRaises(ValueError):
            reconcile(BASE, BASE + [point(29)], point(29).date,
                      {point(i).date for i in (23, 24, 28, 29)})

    def test_no_substitute_rate(self):
        with self.assertRaises(ValueError):
            sofr_points({"refRates": [{"type": "BGCR"}]})

    def test_no_cross_date_spread(self):
        row = {"type": "SOFR", "effectiveDate": "2026-12-28", "percentRate": 4}
        left = reconcile(BASE, BASE + sofr_points({"refRates": [row]}), point(28).date)
        self.assertEqual(spread_series(left, BASE)[-1].date, point(24).date)

    def test_safe_diagnostics(self):
        s = SimpleNamespace(id="vix", freshness="error", state="unavailable", asOf=None,
                            reason="PRIVATE", sourceUrl="SECRET")
        ok = SimpleNamespace(id="curve", freshness="delayed", state="normal", value=0, riskScore=0)
        report = coverage_receipt(SimpleNamespace(signals=[s, ok], generatedAt="time"), {})
        self.assertEqual(report["usable"], 1)
        self.assertEqual(report["excluded"][0]["id"], "vix")
        self.assertNotRegex(json.dumps(report), "PRIVATE|SECRET")


class Recovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = Mock()
        self.client.fred = AsyncMock(return_value=BASE)
        self.client._fred_api = AsyncMock(return_value=BASE + [point(28)])
        self.feed = PublicationInputs(self.client, datetime(2026, 12, 29, 6, tzinfo=timezone.utc),
                                      point(28).date, lambda start, end: {point(i).date for i in (23, 24, 28)})

    async def test_oil_consumers_share_completed_release_record(self):
        from risk29_engine.scoring import hold_until_scheduled_release

        self.client.provider_health = {}

        async def oil(series):
            record = {"releaseStatus": "UNKNOWN"}
            self.client.provider_health[series] = record
            await asyncio.sleep(0)
            record.update(releaseStatus="AWAITING_RELEASE", nextReleaseDate="2026-12-30")
            return BASE

        self.client.fred.side_effect = oil
        first, second = await asyncio.gather(self.feed.fred("DCOILWTICO"), self.feed.fred("DCOILWTICO"))
        self.assertIs(first, second)
        self.client.fred.assert_awaited_once_with("DCOILWTICO")
        record = self.feed.provider_health["DCOILWTICO"]
        for today, expected in [(date(2026, 12, 29), "delayed"), (date(2026, 12, 31), "stale")]:
            status, _ = hold_until_scheduled_release("stale", record["releaseStatus"],
                                                   date.fromisoformat(record["nextReleaseDate"]), today)
            self.assertEqual(status, expected)

    async def test_identical_short_spx_window_is_no_update(self):
        self.client._fred_api.return_value = BASE
        self.assertEqual(await self.feed.fred("SP500"), BASE)
        self.assertEqual(self.feed.checks["SP500"]["status"], "no_new_observation")

    async def test_spx_one_read_per_run(self):
        outcomes = await asyncio.gather(*(self.feed.fred("SP500") for _ in range(3)))
        self.assertIs(outcomes[0], outcomes[2])
        self.assertEqual(outcomes[0][-1].date, point(28).date)
        self.client.fred.assert_awaited_once()
        self.client._fred_api.assert_awaited_once()

    async def test_conflict_keeps_original_dates(self):
        self.client._fred_api.return_value = [point(23), point(24, 9), point(28)]
        self.assertEqual(await self.feed.fred("BAA10Y"), BASE)
        self.assertEqual(self.feed.checks["BAA10Y"]["status"], "secondary_unverified")

    async def test_secondary_failure(self):
        self.client._get_json = AsyncMock(side_effect=TimeoutError("private"))
        self.assertEqual(await self.feed.fred("SOFR"), BASE)
        self.assertNotIn("private", json.dumps(self.feed.checks))

    async def test_verified_real_yield_extension(self):
        self.client._get_text = AsyncMock(return_value=(
            "Date,5 YR,7 YR,10 YR,20 YR,30 YR\n"
            "12/28/2026,2,2,2.6,3,3\n12/24/2026,2,2,2.5,3,3\n12/23/2026,2,2,2.5,3,3"
        ))
        points = await self.feed.fred("DFII10")
        self.assertEqual(points[-1].value, 2.6)
        self.assertEqual(points[-1].date, point(28).date)
        self.assertEqual(self.feed.checks["DFII10"]["status"], "extended")

    async def test_no_retry_current(self):
        self.client.fred.return_value = BASE + [point(28)]
        await self.feed.fred("SP500")
        self.client._fred_api.assert_not_awaited()

    async def test_retry_primary(self):
        self.client.fred.side_effect = [ValueError(), BASE]
        self.client._fred_api.return_value = BASE
        self.assertEqual(await self.feed.fred("BAMLC0A0CM"), BASE)
        self.assertEqual(self.feed.checks["BAMLC0A0CM"]["status"], "no_new_observation")
