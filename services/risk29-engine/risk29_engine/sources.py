from __future__ import annotations

import asyncio
import csv
import html
import io
import logging
import math
import os
import re
import time
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Protocol
from zoneinfo import ZoneInfo

import httpx
import xlrd

from .scoring import SeriesPoint

logger = logging.getLogger(__name__)

FRED_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"
# Official observations API. fredgraph.csv is keyless, but Akamai holds that
# download open from GitHub-hosted runners (TLS completes, no body). This host
# answers. The key is the FRED_API_KEY env var and is never logged.
FRED_API_URL = "https://api.stlouisfed.org/fred/series/observations"
# Official Nasdaq Composite daily closes. FRED's NASDAQCOM reprint of this
# same index can stop several sessions behind Nasdaq's own history.
NASDAQ_COMPOSITE_HISTORY_URL = "https://api.nasdaq.com/api/quote/COMP/historical"
# Eulerpool S&P 500 daily closes. FRED SP500 can lag the cash close. The key
# is the EULERPOOL_API_KEY env var, sent as a Bearer header, and is never logged.
EULERPOOL_SP500_URL = "https://api.eulerpool.com/api/1/index/quotes/sp500"
OFR_URL = "https://www.financialresearch.gov/financial-stress-index/data/fsi.csv"
LBMA_GOLD_URL = "https://prices.lbma.org.uk/json/gold_pm.json"
SHILLER_PAGE_URL = "https://shillerdata.com/"
GPR_DAILY_URL = "https://www.matteoiacoviello.com/gpr_files/data_gpr_daily_recent.xls"
GPR_DAILY_MIRROR_URL = "https://raw.githubusercontent.com/iacoviel/iacoviel.github.io/master/gpr_files/data_gpr_daily_recent.xls"
GPR_DAILY_URLS = (GPR_DAILY_URL, GPR_DAILY_MIRROR_URL)
MARKET_BREADTH_CSV_URL = (
    "https://raw.githubusercontent.com/AlphaLabX1/forward-pe-viewer/"
    "main/data/sp500_breadth.csv"
)
MARKET_AD_CSV_URL = (
    "https://raw.githubusercontent.com/AlphaLabX1/forward-pe-viewer/"
    "main/data/sp500_ad.csv"
)
MARKET_BREADTH_SOURCE_URL = (
    "https://github.com/AlphaLabX1/forward-pe-viewer/tree/main/data"
)
FORWARD_PE_CSV_URL = (
    "https://raw.githubusercontent.com/AlphaLabX1/forward-pe-viewer/"
    "main/data/20052_sandp_500.csv"
)
FORWARD_PE_SOURCE_URL = (
    "https://github.com/AlphaLabX1/forward-pe-viewer/blob/main/"
    "data/20052_sandp_500.csv"
)
CFTC_SP500_TFF_API_URL = "https://publicreporting.cftc.gov/resource/gpe5-46if.json"
CFTC_SP500_TFF_SOURCE_URL = (
    "https://publicreporting.cftc.gov/Commitments-of-Traders/TFF-Futures-Only/gpe5-46if"
)
CBOE_DAILY_STATS_URL = "https://www.cboe.com/markets/us/options/market-statistics/daily"
AAII_SENTIMENT_URL = "https://www.aaii.com/sentimentsurvey/sent_results"
FED_POLICY_RSS_URL = "https://www.federalreserve.gov/feeds/press_monetary.xml"
ECB_POLICY_RSS_URL = "https://www.ecb.europa.eu/rss/press.html"
BOJ_POLICY_RSS_URL = "https://www.boj.or.jp/en/rss/whatsnew.xml"
POLICY_RSS_URLS = (FED_POLICY_RSS_URL, ECB_POLICY_RSS_URL, BOJ_POLICY_RSS_URL)
TREASURY_URL = (
    "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml"
    "?data=daily_treasury_yield_curve&field_tdr_date_value_month={yyyymm}"
)
# The month XML feed now 404s (including months that have data). The TextView
# app publishes these artifacts instead.
TREASURY_PAGE_URL = (
    "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
    "TextView?type=daily_treasury_yield_curve"
)
TREASURY_RATES_ROOT = (
    "https://home.treasury.gov/resource-center/data-chart-center/interest-rates"
)
TREASURY_CURRENT_URL = (
    "https://home.treasury.gov/api/rates/daily_treasury_yield_curve/current.json"
)
TREASURY_REAL_YIELD_CSV_URL = (
    "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
    "daily-treasury-rates.csv/{year}/all?type=daily_treasury_real_yield_curve"
    "&field_tdr_date_value={year}&page&_format=csv"
)
TREASURY_REAL_YIELD_XML_URL = (
    "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
    "pages/xml?data=daily_treasury_real_yield_curve&field_tdr_date_value_month={yyyymm}"
)
TREASURY_REAL_YIELD_PAGE_URL = (
    "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
    "TextView?type=daily_treasury_real_yield_curve"
)


class SourceClient(Protocol):
    async def fred(self, series_id: str) -> list[SeriesPoint]: ...
    async def treasury_curve(self) -> list[SeriesPoint]: ...
    async def treasury_real_yield(self) -> list[SeriesPoint]: ...
    async def ofr(self) -> list[SeriesPoint]: ...
    async def lbma_gold(self) -> list[SeriesPoint]: ...
    async def shiller(self, metric: str) -> list[SeriesPoint]: ...
    async def gpr_geopolitical_shock(self) -> list[SeriesPoint]: ...
    async def policy_regime_shock(self) -> list[SeriesPoint]: ...
    async def market_breadth(self) -> list[SeriesPoint]: ...
    async def sp500_forward_pe_percentile(self) -> list[SeriesPoint]: ...
    async def cftc_equity_positioning(self) -> list[SeriesPoint]: ...
    async def cboe_put_call_ratio(self) -> list[SeriesPoint]: ...
    async def aaii_bull_bear_spread(self) -> list[SeriesPoint]: ...


@dataclass
class PublicSourceClient:
    provider_health: dict = field(default_factory=dict, init=False)
    timeout_seconds: float = 20.0
    retry_attempts: int = 2
    # Fetch FRED series concurrently. The request-level timeout is deliberately
    # much lower on Vercel, so queuing seven series behind a small semaphore can
    # exceed the serverless invocation limit even when each request times out
    # correctly. Eight slots cover the current seven FRED-backed signals.
    _fred_semaphore: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(8), init=False, repr=False
    )
    _shiller_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock, init=False, repr=False
    )
    _shiller_cache: dict[str, list[SeriesPoint]] | None = field(
        default=None, init=False, repr=False
    )
    _shiller_cache_loaded_at: float = field(default=0.0, init=False, repr=False)
    _gpr_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock, init=False, repr=False
    )
    _gpr_cache: list[SeriesPoint] | None = field(default=None, init=False, repr=False)
    _gpr_cache_loaded_at: float = field(default=0.0, init=False, repr=False)
    _fred_api_announced: bool = field(default=False, init=False, repr=False)
    _eulerpool_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock, init=False, repr=False
    )
    _eulerpool_sp500_attempted: bool = field(default=False, init=False, repr=False)
    _eulerpool_sp500_cache: list[SeriesPoint] | None = field(
        default=None, init=False, repr=False
    )

    async def _get_text(self, url: str, *, params: dict[str, str] | None = None) -> str:
        timeout = httpx.Timeout(self.timeout_seconds, connect=min(10.0, self.timeout_seconds))
        last_error: Exception | None = None
        for attempt in range(max(1, self.retry_attempts)):
            try:
                async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
                    response = await client.get(
                        url,
                        params=params,
                        headers={
                            "User-Agent": "risk29-engine/0.1",
                            "Accept": "text/html,text/csv,text/plain,*/*",
                        },
                    )
                    response.raise_for_status()
                    return response.text
            except httpx.TransportError as exc:
                last_error = exc
                if attempt + 1 >= max(1, self.retry_attempts):
                    raise
                await asyncio.sleep(0.35 * (attempt + 1))
        assert last_error is not None
        raise last_error

    async def _get_browser_text(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
    ) -> str:
        timeout = httpx.Timeout(
            self.timeout_seconds,
            connect=min(10.0, self.timeout_seconds),
        )
        last_error: Exception | None = None
        for attempt in range(max(1, self.retry_attempts)):
            try:
                async with httpx.AsyncClient(
                    timeout=timeout,
                    follow_redirects=True,
                ) as client:
                    response = await client.get(
                        url,
                        params=params,
                        headers={
                            "User-Agent": (
                                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                "AppleWebKit/537.36 (KHTML, like Gecko) "
                                "Chrome/140.0.0.0 Safari/537.36"
                            ),
                            "Accept": (
                                "text/html,application/xhtml+xml,"
                                "application/xml;q=0.9,*/*;q=0.8"
                            ),
                            "Accept-Language": "en-US,en;q=0.9",
                            "Cache-Control": "no-cache",
                        },
                    )
                    response.raise_for_status()
                    return response.text
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt + 1 >= max(1, self.retry_attempts):
                    raise
                await asyncio.sleep(0.35 * (attempt + 1))
        assert last_error is not None
        raise last_error

    async def _get_json(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        retry_attempts: int | None = None,
    ):
        timeout = httpx.Timeout(self.timeout_seconds, connect=min(10.0, self.timeout_seconds))
        last_error: Exception | None = None
        attempts = self.retry_attempts if retry_attempts is None else retry_attempts
        request_headers = {
            "User-Agent": "risk29-engine/0.1",
            "Accept": "application/json,*/*",
        }
        if headers:
            request_headers.update(headers)
        for attempt in range(max(1, attempts)):
            try:
                async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
                    response = await client.get(
                        url,
                        params=params,
                        headers=request_headers,
                    )
                    response.raise_for_status()
                    return response.json()
            except httpx.TransportError as exc:
                last_error = exc
                if attempt + 1 >= max(1, attempts):
                    raise
                await asyncio.sleep(0.35 * (attempt + 1))
        assert last_error is not None
        raise last_error

    async def _get_bytes(self, url: str) -> bytes:
        timeout = httpx.Timeout(self.timeout_seconds, connect=min(10.0, self.timeout_seconds))
        last_error: Exception | None = None
        for attempt in range(max(1, self.retry_attempts)):
            try:
                async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
                    response = await client.get(
                        url,
                        headers={
                            "User-Agent": "risk29-engine/0.3",
                            "Accept": "application/vnd.ms-excel,application/octet-stream,*/*",
                        },
                    )
                    response.raise_for_status()
                    return response.content
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt + 1 >= max(1, self.retry_attempts):
                    raise
                await asyncio.sleep(0.35 * (attempt + 1))
        assert last_error is not None
        raise last_error

    @staticmethod
    def _shiller_column_map(sheet) -> dict[str, int]:
        headers: dict[int, str] = {}
        upper = min(8, sheet.nrows)
        for column in range(sheet.ncols):
            parts = [
                str(sheet.cell_value(row, column)).strip()
                for row in range(1, upper)
                if str(sheet.cell_value(row, column)).strip()
            ]
            headers[column] = re.sub(r"\s+", " ", " ".join(parts)).strip().lower()

        def find(required: tuple[str, ...], forbidden: tuple[str, ...] = ()) -> int:
            matches = [
                column
                for column, text in headers.items()
                if text
                and all(token in text for token in required)
                and not any(token in text for token in forbidden)
            ]
            if not matches:
                raise ValueError(
                    "Shiller workbook layout changed; required column not found: "
                    + ", ".join(required)
                )
            return matches[0]

        return {
            "date": find(("date",), ("fraction",)),
            "cape": find(
                ("cyclically adjusted", "cape"),
                ("total return", "tr cape", "excess"),
            ),
            "excess_cape_yield": find(("excess cape yield",)),
        }

    @staticmethod
    def _normalize_shiller_value(metric: str, value: float) -> float:
        # Shiller stores Excess CAPE Yield as a decimal fraction in ie_data.xls
        # (for example 0.0056 means 0.56%). Risk29's percent unit is expressed
        # in percentage points, matching the rest of the engine.
        if metric == "excess_cape_yield":
            return value * 100.0
        return value

    async def _load_shiller_metrics(self) -> dict[str, list[SeriesPoint]]:
        # The workbook is monthly. Cache it for six hours so CAPE and ECY share
        # one download, while a long-lived process still picks up new releases.
        now_mono = time.monotonic()
        if (
            self._shiller_cache is not None
            and now_mono - self._shiller_cache_loaded_at < 6 * 60 * 60
        ):
            return self._shiller_cache

        async with self._shiller_lock:
            now_mono = time.monotonic()
            if (
                self._shiller_cache is not None
                and now_mono - self._shiller_cache_loaded_at < 6 * 60 * 60
            ):
                return self._shiller_cache

            page = await self._get_text(SHILLER_PAGE_URL)
            candidates = re.findall(
                r'href=["\']([^"\']*ie_data\.xls[^"\']*)["\']',
                page,
                flags=re.IGNORECASE,
            )
            if not candidates:
                raise ValueError("Shiller data page: ie_data.xls download link not found")

            download_url = urljoin(
                SHILLER_PAGE_URL,
                html.unescape(candidates[0]),
            )
            workbook_bytes = await self._get_bytes(download_url)
            workbook = xlrd.open_workbook(file_contents=workbook_bytes)
            sheet = workbook.sheet_by_name("Data")
            columns = self._shiller_column_map(sheet)

            metrics: dict[str, list[SeriesPoint]] = {
                "cape": [],
                "excess_cape_yield": [],
            }
            for row in range(sheet.nrows):
                raw_date = sheet.cell_value(row, columns["date"])
                if not isinstance(raw_date, (int, float)):
                    continue
                encoded = float(raw_date)
                year = int(encoded)
                month = int(round((encoded - year) * 100))
                if year < 1871 or not 1 <= month <= 12:
                    continue
                observed = date(year, month, 1)

                for metric in metrics:
                    raw_value = sheet.cell_value(row, columns[metric])
                    if not isinstance(raw_value, (int, float)):
                        continue
                    value = self._normalize_shiller_value(
                        metric,
                        float(raw_value),
                    )
                    if metric == "cape" and not 3.0 <= value <= 80.0:
                        continue
                    if metric == "excess_cape_yield" and not -20.0 <= value <= 40.0:
                        continue
                    metrics[metric].append(SeriesPoint(observed, value))

            if len(metrics["cape"]) < 1000:
                raise ValueError("Shiller CAPE: too few usable observations")
            if len(metrics["excess_cape_yield"]) < 1000:
                raise ValueError("Shiller Excess CAPE Yield: too few usable observations")

            self._shiller_cache = metrics
            self._shiller_cache_loaded_at = time.monotonic()
            return metrics

    async def shiller(self, metric: str) -> list[SeriesPoint]:
        metrics = await self._load_shiller_metrics()
        if metric not in metrics:
            raise ValueError(f"unknown Shiller metric {metric}")
        return metrics[metric]


    @staticmethod
    def _gpr_column_map(sheet) -> tuple[int, int, int]:
        for row in range(min(20, sheet.nrows)):
            labels = {
                column: re.sub(
                    r"\s+",
                    " ",
                    str(sheet.cell_value(row, column)).strip(),
                ).upper()
                for column in range(sheet.ncols)
            }
            gpr_columns = [
                column for column, label in labels.items() if label == "GPRD"
            ]
            date_columns = [
                column
                for column, label in labels.items()
                if label in {"DATE", "DAY", "OBSERVATION DATE", "OBSERVATION_DATE"}
                or (label.endswith("DATE") and "UPDATE" not in label)
            ]
            if gpr_columns and date_columns:
                return row, date_columns[0], gpr_columns[0]
        raise ValueError("GPR workbook layout changed; DATE/GPRD columns not found")

    @staticmethod
    def _parse_gpr_date(raw: object, datemode: int) -> date | None:
        if isinstance(raw, (int, float)):
            numeric = float(raw)
            if numeric >= 10_000_000:
                text = str(int(round(numeric)))
                try:
                    return datetime.strptime(text, "%Y%m%d").date()
                except ValueError:
                    return None
            try:
                return xlrd.xldate_as_datetime(numeric, datemode).date()
            except (ValueError, OverflowError, TypeError):
                return None

        text = str(raw or "").strip()
        for fmt in ("%Y-%m-%d", "%Y%m%d", "%m/%d/%Y", "%d/%m/%Y"):
            try:
                return datetime.strptime(text[:10] if fmt == "%Y-%m-%d" else text, fmt).date()
            except ValueError:
                continue
        return None

    async def gpr_geopolitical_shock(self) -> list[SeriesPoint]:
        """
        Load the Caldara-Iacoviello daily Geopolitical Risk index (GPRD).

        This is preferable to an ad-hoc news keyword count for production:
        the published index is academically documented, newspaper-normalized,
        and updated weekly. A GitHub mirror is used only as a transport fallback
        for the same source workbook.
        """
        now_mono = time.monotonic()
        if (
            self._gpr_cache is not None
            and now_mono - self._gpr_cache_loaded_at < 6 * 60 * 60
        ):
            return self._gpr_cache

        async with self._gpr_lock:
            now_mono = time.monotonic()
            if (
                self._gpr_cache is not None
                and now_mono - self._gpr_cache_loaded_at < 6 * 60 * 60
            ):
                return self._gpr_cache

            workbook = None
            last_error: Exception | None = None
            for url in GPR_DAILY_URLS:
                try:
                    workbook_bytes = await self._get_bytes(url)
                    workbook = xlrd.open_workbook(file_contents=workbook_bytes)
                    break
                except Exception as exc:
                    last_error = exc
            if workbook is None:
                if last_error is not None:
                    raise ValueError(
                        f"GPR daily workbook unavailable: {type(last_error).__name__}: {last_error}"
                    ) from last_error
                raise ValueError("GPR daily workbook unavailable")

            chosen = None
            for sheet in workbook.sheets():
                try:
                    header_row, date_column, gpr_column = self._gpr_column_map(sheet)
                    chosen = (sheet, header_row, date_column, gpr_column)
                    break
                except ValueError:
                    continue
            if chosen is None:
                raise ValueError("GPR workbook layout changed; usable sheet not found")

            sheet, header_row, date_column, gpr_column = chosen
            points: list[SeriesPoint] = []
            for row in range(header_row + 1, sheet.nrows):
                observed = self._parse_gpr_date(
                    sheet.cell_value(row, date_column),
                    workbook.datemode,
                )
                raw_value = sheet.cell_value(row, gpr_column)
                try:
                    value = float(raw_value)
                except (TypeError, ValueError):
                    continue
                if observed is None or value < 0:
                    continue
                points.append(SeriesPoint(observed, value))

            points.sort(key=lambda point: point.date)
            if len(points) < 60:
                raise ValueError("GPR daily workbook: too few usable observations")

            self._gpr_cache = points
            self._gpr_cache_loaded_at = time.monotonic()
            return points

    @staticmethod
    def _parse_feed_date(raw: str) -> date | None:
        text = raw.strip()
        if not text:
            return None
        try:
            parsed = parsedate_to_datetime(text)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc).date()
        except (TypeError, ValueError, OverflowError):
            pass
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc).date()
        except ValueError:
            return None

    @staticmethod
    def _policy_event_severity(text: str) -> float:
        normalized = re.sub(r"\s+", " ", html.unescape(text)).lower()
        high = (
            "emergency",
            "unscheduled",
            "intervention",
            "swap line",
            "quantitative easing",
            "quantitative tightening",
            "yield curve control",
            "rate cut",
            "rate hike",
            "cuts interest rate",
            "raises interest rate",
            "lowers interest rate",
            "raised the target range",
            "lowered the target range",
            "asset purchase programme",
            "asset purchase program",
        )
        medium = (
            "balance sheet",
            "taper",
            "standing repo",
            "liquidity facility",
            "negative interest rate",
            "forward guidance",
            "policy rate",
            "interest rate decision",
        )
        routine = (
            "fomc statement",
            "monetary policy decision",
            "monetary policy decisions",
            "monetary policy meeting",
            "policy board meeting",
            "press conference",
        )
        if any(term in normalized for term in high):
            return 90.0
        if any(term in normalized for term in medium):
            return 70.0
        if any(term in normalized for term in routine):
            return 35.0
        return 10.0

    @classmethod
    def _parse_policy_feed_events(cls, body: str) -> list[tuple[date, float]]:
        try:
            root = ET.fromstring(body)
        except ET.ParseError as exc:
            raise ValueError(f"official policy RSS parse error: {exc}") from exc

        events: list[tuple[date, float]] = []
        for item in root.iter():
            local = item.tag.rsplit("}", 1)[-1].lower()
            if local not in {"item", "entry"}:
                continue
            text_parts: list[str] = []
            observed: date | None = None
            for child in item.iter():
                child_local = child.tag.rsplit("}", 1)[-1].lower()
                raw = "".join(child.itertext()).strip()
                if not raw:
                    continue
                if child_local in {
                    "title",
                    "description",
                    "summary",
                    "content",
                    "category",
                }:
                    text_parts.append(raw)
                if observed is None and child_local in {
                    "pubdate",
                    "published",
                    "updated",
                    "date",
                }:
                    observed = cls._parse_feed_date(raw)
            if observed is None:
                continue
            joined = re.sub(r"<[^>]+>", " ", " ".join(text_parts))
            events.append((observed, cls._policy_event_severity(joined)))
        return events

    async def policy_regime_shock(self) -> list[SeriesPoint]:
        """
        Build a conservative event-risk score from official Fed/ECB/BoJ feeds.

        The classifier is intentionally deterministic and headline/summary based.
        A severe policy event starts high and decays for seven days; routine
        meetings create only a mild bump. If one central-bank feed is down, the
        remaining official feeds still keep the signal live.
        """
        results = await asyncio.gather(
            *(self._get_text(url) for url in POLICY_RSS_URLS),
            return_exceptions=True,
        )
        successful = [result for result in results if isinstance(result, str)]
        if not successful:
            raise ValueError("official policy RSS: all feeds unavailable")

        events: list[tuple[date, float]] = []
        for body in successful:
            try:
                events.extend(self._parse_policy_feed_events(body))
            except ValueError:
                continue
        if not events:
            raise ValueError("official policy RSS: no dated events parsed")

        today = datetime.now(timezone.utc).date()
        decay = (1.0, 0.85, 0.70, 0.55, 0.40, 0.30, 0.20, 0.15)
        points: list[SeriesPoint] = []
        for offset in range(44, -1, -1):
            observed = today - timedelta(days=offset)
            score = 10.0
            for event_date, severity in events:
                age = (observed - event_date).days
                if 0 <= age < len(decay):
                    candidate = 10.0 + (severity - 10.0) * decay[age]
                    score = max(score, candidate)
            points.append(SeriesPoint(observed, round(score, 2)))
        return points

    async def fred(self, series_id: str) -> list[SeriesPoint]:
        if series_id == "DFII10":
            try:
                points = await self.treasury_real_yield()
                if points:
                    return points
            except (httpx.HTTPError, ValueError, TypeError, OSError, KeyError) as exc:
                logger.warning(
                    "Treasury real yield primary failed error_type=%s; falling back to FRED DFII10",
                    type(exc).__name__,
                )
        try:
            return await self._fred_primary(series_id)
        except (httpx.HTTPError, ValueError, OSError) as exc:
            # Type only. HTTP error text can carry the request URL, which
            # includes FRED_API_KEY when the official API is in use.
            logger.warning(
                "FRED primary failed series=%s error_type=%s",
                series_id,
                type(exc).__name__,
            )
            if series_id not in {"VIXCLS", "DCOILWTICO"}:
                raise
            points = await self._extend_official_history(series_id, [], datetime.now(timezone.utc).date())
            if len(points) < 220:
                raise ValueError(f"{series_id}: insufficient official fallback history")
            return points

    @staticmethod
    def _fred_api_key() -> str:
        return os.getenv("FRED_API_KEY", "").strip()

    @staticmethod
    def _eulerpool_api_key() -> str:
        return os.getenv("EULERPOOL_API_KEY", "").strip()

    async def _fred_primary(self, series_id: str) -> list[SeriesPoint]:
        # Risk29 only needs enough daily history for MA200 / 20-session momentum.
        # Asking FRED for the full lifetime of each series is needlessly heavy in
        # a serverless function and was observed to cause ReadTimeouts on Vercel.
        today = datetime.now(timezone.utc).date()
        start = today - timedelta(days=550)
        if self._fred_api_key():
            points = await self._fred_api(series_id, start, today)
        else:
            points = await self._fred_graph(series_id, start, today)
        if series_id == "NASDAQCOM":
            points = await self._extend_nasdaq_composite(points, today)
        if series_id == "SP500":
            points = await self._extend_sp500(points, today)
        if series_id in {"VIXCLS", "DCOILWTICO"}:
            points = await self._extend_official_history(series_id, points, today)
        return points

    async def _fred_graph(self, series_id: str, start: date, today: date) -> list[SeriesPoint]:
        async with self._fred_semaphore:
            text = await self._get_text(
                FRED_URL,
                params={
                    "id": series_id,
                    "cosd": start.isoformat(),
                    "coed": today.isoformat(),
                },
            )
        rows = csv.reader(io.StringIO(text))
        header = next(rows, None)
        if not header or len(header) < 2:
            raise ValueError(f"FRED {series_id}: unexpected CSV header")
        points: list[SeriesPoint] = []
        for row in rows:
            if len(row) < 2 or row[1].strip() in {"", "."}:
                continue
            try:
                observed = date.fromisoformat(row[0].strip())
                value = float(row[1])
            except (ValueError, TypeError):
                continue
            points.append(SeriesPoint(observed, value))
        if not points:
            raise ValueError(f"FRED {series_id}: no usable observations")
        points.sort(key=lambda point: point.date)
        return points

    async def _fred_api(self, series_id: str, start: date, today: date) -> list[SeriesPoint]:
        """Fetch one series from api.stlouisfed.org. The key stays out of errors."""
        if not self._fred_api_announced:
            logger.warning("FRED observations source=api.stlouisfed.org")
            self._fred_api_announced = True
        try:
            async with self._fred_semaphore:
                payload = await self._get_json(
                    FRED_API_URL,
                    params={
                        "series_id": series_id,
                        "api_key": self._fred_api_key(),
                        "file_type": "json",
                        "observation_start": start.isoformat(),
                        "observation_end": today.isoformat(),
                        "sort_order": "asc",
                        "limit": "100000",
                    },
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            response = getattr(exc, "response", None)
            status = getattr(response, "status_code", None)
            detail = f"HTTP {status}" if status else type(exc).__name__
            raise ValueError(f"FRED API {series_id}: {detail}") from None
        return self._parse_fred_api_observations(series_id, payload)

    @staticmethod
    def _parse_fred_api_observations(series_id: str, payload: object) -> list[SeriesPoint]:
        if not isinstance(payload, dict):
            raise ValueError(f"FRED API {series_id}: unexpected payload")
        error_code = payload.get("error_code")
        if error_code:
            raise ValueError(f"FRED API {series_id}: error {error_code}")
        observations = payload.get("observations")
        if not isinstance(observations, list):
            raise ValueError(f"FRED API {series_id}: unexpected payload")
        points: list[SeriesPoint] = []
        for row in observations:
            if not isinstance(row, dict):
                continue
            raw_value = str(row.get("value", "")).strip()
            if raw_value in {"", "."}:
                continue
            try:
                observed = date.fromisoformat(str(row.get("date", "")).strip())
                value = float(raw_value)
            except (ValueError, TypeError):
                continue
            points.append(SeriesPoint(observed, value))
        if not points:
            raise ValueError(f"FRED API {series_id}: no usable observations")
        points.sort(key=lambda point: point.date)
        return points

    async def _extend_official_history(self, series_id, points, today):
        """Extend only matching official series; retain primary on failure."""
        try:
            if series_id == "VIXCLS":
                raw = await self._get_text("https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv")
                extra = []
                for row in csv.DictReader(io.StringIO(raw)):
                    try:
                        d = datetime.strptime(row["DATE"], "%m/%d/%Y").date()
                        v = float(row["CLOSE"])
                        if d <= today and 0 < v < 200:
                            extra.append(SeriesPoint(d, v, "CBOE Official"))
                    except (KeyError, ValueError, TypeError):
                        continue
            else:
                extra = []
                health = {"provider": "EIA", "series": series_id,
                          "releaseTimezone": "America/New_York",
                          "nextReleaseAt": None, "releaseStatus": "UNKNOWN",
                          "sources": {"xls": "UNKNOWN", "html": "NOT_CHECKED"}}
                self.provider_health[series_id] = health
                local_today = datetime.now(ZoneInfo("America/New_York")).date()
                try:
                    raw = await self._get_bytes("https://www.eia.gov/dnav/pet/hist_xls/RWTCd.xls")
                    extra = self._parse_eia_wti_workbook(raw, today)
                    health["sources"]["xls"] = "HEALTHY"
                    book = xlrd.open_workbook(file_contents=raw)
                    for sheet in book.sheets():
                        if sheet.name.strip().lower() == "contents" and sheet.ncols >= 3:
                            for row in range(min(20, sheet.nrows)):
                                if str(sheet.cell_value(row, 1)).strip().lower() == "next release date:":
                                    release = str(sheet.cell_value(row, 2))
                                    health.update(self._eia_release_metadata("Next Release Date: " + release, local_today, extra[-1].date))
                    logger.warning("EIA XLS provider_health=HEALTHY latest=%s", extra[-1].date)
                except (httpx.HTTPError, ValueError, TypeError, xlrd.XLRDError, OSError) as exc:
                    reason = str(exc) if isinstance(exc, ValueError) and str(exc).startswith("EIA WTI:") else type(exc).__name__
                    health["sources"]["xls"] = "DEGRADED"
                    logger.warning("EIA XLS failed reason=%s provider_health=DEGRADED", reason)
                if not extra or (points and extra[-1].date <= points[-1].date):
                    try:
                        raw_html = await self._get_text("https://www.eia.gov/dnav/pet/hist/RWTCD.htm")
                        html_points = self._parse_eia_wti_html(raw_html, today)
                        if not extra or html_points[-1].date > extra[-1].date:
                            extra = html_points
                        health["sources"]["html"] = "HEALTHY"
                        metadata = self._eia_release_metadata(raw_html, local_today, html_points[-1].date)
                        if metadata["nextReleaseDate"] is not None:
                            health.update(metadata)
                        logger.warning("EIA HTML observations=%d latest=%s provider_health=HEALTHY release_status=%s", len(html_points), html_points[-1].date, self._eia_release_status(raw_html, local_today, html_points[-1].date))
                    except (httpx.HTTPError, ValueError, TypeError, OSError) as exc:
                        reason = str(exc) if isinstance(exc, ValueError) and str(exc).startswith("EIA WTI:") else type(exc).__name__
                        health["sources"]["html"] = "DEGRADED"
                        logger.warning("EIA HTML failed reason=%s", reason)
            extra = sorted({p.date: p for p in extra}.values(), key=lambda p: p.date)
            result = self._extend_with_newer_closes(points, extra, tolerance=0.01) if points else extra
            primary_last = points[-1].date if points else None
            backup_last = extra[-1].date if extra else None
            overlap = next((p.value for p in extra if p.date == primary_last), None)
            if not extra:
                status = "no_valid_observations"
            elif not points:
                status = "fallback_history"
            elif overlap is None:
                status = "overlap_missing"
            elif abs(overlap - points[-1].value) > 0.01:
                status = "overlap_mismatch"
            elif len(result) == len(points):
                status = "no_new_data"
            else:
                status = "extended"
            if series_id == "DCOILWTICO":
                health["providerHealth"] = ("DEGRADED" if "DEGRADED" in health["sources"].values() or status in {"overlap_missing", "overlap_mismatch", "no_valid_observations"} else "HEALTHY")
                health["lastObservation"] = result[-1].date.isoformat() if result else None
                health["mergeStatus"] = status
            logger.warning(
                "official_provider series=%s status=%s primary_last=%s backup_last=%s observations=%d appended=%d",
                series_id, status, primary_last, backup_last, len(extra), len(result) - len(points),
            )
            return result
        except (httpx.HTTPError, ValueError, TypeError, xlrd.XLRDError, KeyError, OSError) as exc:
            logger.warning("official_provider series=%s status=error error_type=%s", series_id, type(exc).__name__)
            return points

    @staticmethod
    def _eia_release_metadata(raw: str, today: date, latest: date) -> dict:
        plain = " ".join(html.unescape(re.sub(r"<[^>]*>", " ", raw)).split())
        match = re.search(r"Next Release Date\s*:\s*(\d{1,2}/\d{1,2}/\d{4})", plain, re.I)
        release = None
        if match:
            try:
                release = datetime.strptime(match[1], "%m/%d/%Y").date().isoformat()
            except ValueError:
                pass
        return {"nextReleaseDate": release, "nextReleaseAt": None,
                "releaseStatus": PublicSourceClient._eia_release_status(raw, today, latest)}

    @staticmethod
    def _eia_release_status(raw: str, today: date, latest: date) -> str:
        """Use advertised dates only; never infer a holiday release schedule."""
        plain = " ".join(html.unescape(re.sub(r"<[^>]*>", " ", raw)).split())
        match = re.search(r"Next Release Date\s*:\s*(\d{1,2}/\d{1,2}/\d{4})", plain, re.I)
        if not match:
            return "UNKNOWN"
        try:
            next_release = datetime.strptime(match[1], "%m/%d/%Y").date()
        except ValueError:
            return "UNKNOWN"
        if latest > today:
            return "UNKNOWN"
        if today < next_release:
            return "AWAITING_RELEASE"
        if today == next_release:
            return "RELEASE_DAY"
        return "OVERDUE"

    @staticmethod
    def _parse_eia_wti_html(raw: str, today: date) -> list[SeriesPoint]:
        from html.parser import HTMLParser

        class Rows(HTMLParser):
            def __init__(self):
                super().__init__()
                self.rows = []
                self.row = None
                self.cell = None

            def handle_starttag(self, tag, attrs):
                if tag == "tr":
                    self.row = []
                elif tag in {"td", "th"} and self.row is not None:
                    self.cell = []

            def handle_data(self, data):
                if self.cell is not None:
                    self.cell.append(data)

            def handle_endtag(self, tag):
                if tag in {"td", "th"} and self.cell is not None and self.row is not None:
                    self.row.append(" ".join("".join(self.cell).split()))
                    self.cell = None
                elif tag == "tr" and self.row is not None:
                    self.rows.append(self.row)
                    self.row = None

        plain = html.unescape(re.sub(r"<[^>]*>", " ", raw))
        if not re.search(r"Cushing,?\s+OK\s+WTI\s+Spot\s+Price\s+FOB", plain, re.I):
            raise ValueError("EIA WTI: HTML benchmark missing")
        parser = Rows()
        parser.feed(raw)
        points = {}
        for row in parser.rows:
            if len(row) != 6:
                continue
            match = re.fullmatch(r"(\d{4})\s+([A-Za-z]{3})-\s*(\d{1,2})\s+to\s+([A-Za-z]{3})-\s*(\d{1,2})", row[0])
            if not match:
                continue
            try:
                monday = datetime.strptime(" ".join(match.groups()[:3]), "%Y %b %d").date()
                friday = monday + timedelta(days=4)
                if monday.weekday() != 0 or friday.strftime("%b").lower() != match[4].lower() or friday.day != int(match[5]):
                    continue
            except ValueError:
                continue
            for offset, cell in enumerate(row[1:]):
                d = monday + timedelta(days=offset)
                try:
                    v = float(cell.replace(",", ""))
                except ValueError:
                    continue
                if not (date(1986, 1, 1) <= d <= today and -100 < v < 300):
                    continue
                if d in points and points[d].value != v:
                    raise ValueError("EIA WTI: conflicting HTML observation")
                points[d] = SeriesPoint(d, v, "EIA Official")
        if not points:
            raise ValueError("EIA WTI: no valid HTML observations")
        return [points[d] for d in sorted(points)]

    @staticmethod
    def _parse_eia_wti_workbook(raw: bytes, today: date) -> list[SeriesPoint]:
        book = xlrd.open_workbook(file_contents=raw)
        # Verified EIA workbook: Contents repeats the benchmark title;
        # the actual data sheet has adjacent Sourcekey/RWTC and Date/title rows.
        candidates = []
        for sheet in book.sheets():
            if sheet.name.strip().lower() == "contents" or sheet.ncols != 2:
                continue
            for row in range(1, min(12, sheet.nrows)):
                key = str(sheet.cell_value(row - 1, 1)).strip().upper()
                label = str(sheet.cell_value(row, 1)).strip().lower()
                if (str(sheet.cell_value(row - 1, 0)).strip().lower() == "sourcekey"
                    and key == "RWTC"
                    and str(sheet.cell_value(row, 0)).strip().lower() == "date"
                    and label == "cushing, ok wti spot price fob (dollars per barrel)"):
                    candidates.append((sheet, row))
                    break
        if len(candidates) != 1:
            raise ValueError("EIA WTI: missing or ambiguous series header")
        sheet, header_row = candidates[0]
        logger.warning("EIA WTI workbook rows=%d datemode=%d", sheet.nrows, book.datemode)
        points = {}
        for i in range(header_row + 1, sheet.nrows):
            try:
                cell = sheet.cell_value(i, 0)
                d = (date.fromisoformat(cell.strip()) if isinstance(cell, str)
                     else xlrd.xldate_as_datetime(cell, book.datemode).date())
                v = float(sheet.cell_value(i, 1))
            except (ValueError, TypeError, OverflowError):
                continue
            if not (date(1986, 1, 1) <= d <= today and -100 < v < 300):
                continue
            if d in points and points[d].value != v:
                raise ValueError("EIA WTI: conflicting duplicate observation")
            points[d] = SeriesPoint(d, v, "EIA Official")
        if not points:
            raise ValueError("EIA WTI: no valid observations")
        return [points[d] for d in sorted(points)]

    async def _extend_nasdaq_composite(
        self,
        points: list[SeriesPoint],
        today: date,
    ) -> list[SeriesPoint]:
        """Append official Nasdaq closes that FRED has not reprinted yet.

        The overlapping session must match, so a different index cannot be
        spliced onto the FRED history. A Nasdaq outage leaves the FRED series
        unchanged.
        """
        start = max(points[-1].date - timedelta(days=14), today - timedelta(days=800))
        try:
            body = await self._get_json(
                NASDAQ_COMPOSITE_HISTORY_URL,
                params={
                    "assetclass": "index",
                    "fromdate": start.isoformat(),
                    "todate": today.isoformat(),
                    "limit": "500",
                },
            )
            extra = self._parse_nasdaq_composite_history(body)
        except (httpx.HTTPError, ValueError, TypeError):
            return points
        return self._extend_with_newer_closes(points, extra)

    async def _extend_sp500(
        self,
        points: list[SeriesPoint],
        today: date,
    ) -> list[SeriesPoint]:
        """Append Eulerpool S&P 500 closes that FRED has not reprinted yet.

        The overlapping session must match. If the key is unset or Eulerpool
        fails, the FRED series is left unchanged. One Eulerpool request is
        reused for every SP500 consumer in the same run.
        """
        extra = await self._eulerpool_sp500(today)
        if not extra:
            return points
        return self._extend_with_newer_closes(points, extra)

    async def _eulerpool_sp500(self, today: date) -> list[SeriesPoint] | None:
        if not self._eulerpool_api_key():
            return None
        async with self._eulerpool_lock:
            if self._eulerpool_sp500_attempted:
                return self._eulerpool_sp500_cache
            self._eulerpool_sp500_attempted = True
            try:
                payload = await self._get_json(
                    EULERPOOL_SP500_URL,
                    headers={
                        "Authorization": f"Bearer {self._eulerpool_api_key()}",
                    },
                    retry_attempts=1,
                )
                self._eulerpool_sp500_cache = self._parse_eulerpool_sp500(payload, today)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                response = getattr(exc, "response", None)
                status = getattr(response, "status_code", None)
                detail = f"HTTP {status}" if status else type(exc).__name__
                logger.warning("Eulerpool SP500 failed error=%s", detail)
                self._eulerpool_sp500_cache = None
            return self._eulerpool_sp500_cache

    @staticmethod
    def _parse_eulerpool_sp500(body: object, today: date) -> list[SeriesPoint]:
        if not isinstance(body, dict):
            raise ValueError("Eulerpool SP500: unexpected response")
        quotes = body.get("quotes")
        if not isinstance(quotes, list):
            raise ValueError("Eulerpool SP500: no quotes")
        by_date: dict[date, float] = {}
        for row in quotes:
            if not isinstance(row, dict):
                continue
            try:
                observed = datetime.fromtimestamp(
                    int(row.get("timestamp")) / 1000.0,
                    tz=timezone.utc,
                ).date()
                value = float(row.get("price"))
            except (ValueError, TypeError, OSError, OverflowError):
                continue
            if observed <= today and value > 0:
                by_date[observed] = value
        latest = body.get("latest")
        if isinstance(latest, dict):
            try:
                observed = datetime.fromtimestamp(
                    int(latest.get("timestamp")) / 1000.0,
                    tz=timezone.utc,
                ).date()
                value = float(latest.get("price"))
            except (ValueError, TypeError, OSError, OverflowError):
                observed = None
                value = None
            if observed is not None and value is not None and observed <= today and value > 0:
                by_date[observed] = value
        if not by_date:
            raise ValueError("Eulerpool SP500: no usable closes")
        return [SeriesPoint(observed, by_date[observed]) for observed in sorted(by_date)]

    @staticmethod
    def _parse_nasdaq_composite_history(body: object) -> list[SeriesPoint]:
        if not isinstance(body, dict):
            raise ValueError("Nasdaq composite: unexpected response")
        data = body.get("data")
        table = data.get("tradesTable") if isinstance(data, dict) else None
        rows = table.get("rows") if isinstance(table, dict) else None
        if not isinstance(rows, list):
            raise ValueError("Nasdaq composite: no history rows")
        by_date: dict[date, float] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                observed = datetime.strptime(str(row.get("date")), "%m/%d/%Y").date()
                value = float(str(row.get("close")).replace(",", ""))
            except (ValueError, TypeError):
                continue
            if value <= 0:
                continue
            by_date[observed] = value
        if not by_date:
            raise ValueError("Nasdaq composite: no usable closes")
        return [SeriesPoint(observed, by_date[observed]) for observed in sorted(by_date)]

    @staticmethod
    def _extend_with_newer_closes(
        base: list[SeriesPoint],
        extra: list[SeriesPoint],
        *,
        tolerance: float = 0.05,
    ) -> list[SeriesPoint]:
        if not base or not extra:
            return base
        extra_by_date = {point.date: point.value for point in extra}
        last = base[-1]
        official = extra_by_date.get(last.date)
        if official is None or abs(official - last.value) > tolerance:
            return base
        newer = [point for point in extra if point.date > last.date]
        if not newer:
            return base
        return [*base, *newer]

    @staticmethod
    def _parse_market_breadth_csv(text: str) -> dict[date, float]:
        rows = csv.DictReader(io.StringIO(text))
        values: dict[date, float] = {}
        for row in rows:
            try:
                observed = date.fromisoformat(str(row.get("date", "")).strip())
                above_200d = float(str(row.get("above_200d", "")).strip())
            except (ValueError, TypeError):
                continue
            if not 0.0 <= above_200d <= 100.0:
                continue
            values[observed] = above_200d
        return values

    @staticmethod
    def _parse_market_ad_csv(text: str) -> dict[date, float]:
        rows = csv.DictReader(io.StringIO(text))
        values: dict[date, float] = {}
        for row in rows:
            try:
                observed = date.fromisoformat(str(row.get("date", "")).strip())
                advancers = float(str(row.get("advancers", "")).strip())
                decliners = float(str(row.get("decliners", "")).strip())
            except (ValueError, TypeError):
                continue
            directional = advancers + decliners
            # S&P 500 currently contains just over 500 listed securities because
            # a few constituents have multiple share classes. Reject obviously
            # incomplete rows rather than manufacturing a breadth reading.
            if not (400.0 <= directional <= 550.0):
                continue
            values[observed] = 100.0 * advancers / directional
        return values

    async def market_breadth(self) -> list[SeriesPoint]:
        """
        Build a conservative S&P 500 breadth-strength composite.

        The transport archive republishes MacroMicro's S&P 500 breadth series.
        We only combine dates present in BOTH files, so a lagging advance/decline
        feed cannot be silently forward-filled and presented as current data.
        The composite is 70% of constituents above their 200-day moving average
        plus 30% of directional issues that advanced that session.

        Freshness is handled by the engine from the latest common observation.
        """
        breadth_text, ad_text = await asyncio.gather(
            self._get_text(MARKET_BREADTH_CSV_URL),
            self._get_text(MARKET_AD_CSV_URL),
        )
        above_200d = self._parse_market_breadth_csv(breadth_text)
        advancing_share = self._parse_market_ad_csv(ad_text)
        common_dates = sorted(set(above_200d) & set(advancing_share))
        if len(common_dates) < 120:
            raise ValueError(
                "S&P 500 market breadth: too few validated common observations"
            )

        points = [
            SeriesPoint(
                observed,
                0.70 * above_200d[observed] + 0.30 * advancing_share[observed],
            )
            for observed in common_dates
        ]
        points.sort(key=lambda point: point.date)
        return points

    @staticmethod
    def _parse_forward_pe_csv(text: str) -> list[SeriesPoint]:
        rows = csv.DictReader(io.StringIO(text))
        points: list[SeriesPoint] = []
        for row in rows:
            try:
                observed = date.fromisoformat(str(row.get("date", "")).strip())
                value = float(str(row.get("forward_pe", "")).strip())
            except (ValueError, TypeError):
                continue
            # Forward P/E should be positive. A very wide upper guard catches
            # malformed rows without imposing a market-view judgement.
            if not 0.0 < value < 100.0:
                continue
            points.append(SeriesPoint(observed, value))
        points.sort(key=lambda point: point.date)
        return points

    @staticmethod
    def _forward_pe_percentile_points(
        points: list[SeriesPoint],
        *,
        lookback: int = 2520,
        min_observations: int = 1260,
        output_points: int = 60,
    ) -> list[SeriesPoint]:
        if lookback < 2 or min_observations < 2:
            raise ValueError("forward P/E percentile: invalid lookback")
        if len(points) < min_observations:
            raise ValueError("forward P/E percentile: insufficient history")

        start = max(min_observations - 1, len(points) - max(2, output_points))
        output: list[SeriesPoint] = []
        for index in range(start, len(points)):
            window = points[max(0, index - lookback + 1) : index + 1]
            if len(window) < min_observations:
                continue
            current = points[index].value
            values = [point.value for point in window]
            below = sum(value < current for value in values)
            equal = sum(value == current for value in values)
            percentile = 100.0 * (below + 0.5 * equal) / len(values)
            output.append(SeriesPoint(points[index].date, percentile))

        if len(output) < 2:
            raise ValueError("forward P/E percentile: too few scored observations")
        return output

    async def sp500_forward_pe_percentile(self) -> list[SeriesPoint]:
        """
        Return the S&P 500 forward P/E as a trailing 10-year percentile.

        The upstream archive contains a daily forward-P/E series back to 2003.
        Risk29 converts that level into a rolling percentile so the valuation
        signal remains comparable across different market regimes. The source
        is fail-closed if it does not contain at least five years of history.
        """
        text = await self._get_text(FORWARD_PE_CSV_URL)
        raw = self._parse_forward_pe_csv(text)
        return self._forward_pe_percentile_points(raw)

    @staticmethod
    def _parse_cftc_sp500_tff_csv(text: str) -> list[SeriesPoint]:
        rows = csv.DictReader(io.StringIO(text))
        points: list[SeriesPoint] = []
        for row in rows:
            try:
                observed = date.fromisoformat(str(row.get("date", "")).strip())
                open_interest = float(str(row.get("all", "")).strip())
                leveraged_net = float(str(row.get("lev_net", "")).strip())
            except (ValueError, TypeError):
                continue
            if open_interest <= 0:
                continue
            # Normalize contracts by open interest so secular changes in futures
            # usage do not masquerade as a positioning regime shift.
            points.append(
                SeriesPoint(observed, 100.0 * leveraged_net / open_interest)
            )
        points.sort(key=lambda point: point.date)
        return points

    @staticmethod
    def _rolling_zscore_points(
        points: list[SeriesPoint],
        *,
        lookback: int = 156,
        min_observations: int = 52,
        output_points: int = 60,
    ) -> list[SeriesPoint]:
        if lookback < 2 or min_observations < 2:
            raise ValueError("rolling z-score: invalid lookback")
        if len(points) < min_observations:
            raise ValueError("rolling z-score: insufficient history")

        start = max(min_observations - 1, len(points) - max(2, output_points))
        output: list[SeriesPoint] = []
        for index in range(start, len(points)):
            window = points[max(0, index - lookback + 1) : index + 1]
            if len(window) < min_observations:
                continue
            values = [point.value for point in window]
            mean = sum(values) / len(values)
            variance = sum((value - mean) ** 2 for value in values) / len(values)
            stdev = variance ** 0.5
            if stdev <= 1e-12:
                continue
            zscore = (points[index].value - mean) / stdev
            output.append(SeriesPoint(points[index].date, zscore))

        if len(output) < 2:
            raise ValueError("rolling z-score: too few scored observations")
        return output

    @staticmethod
    def _parse_cftc_official(payload: object, today: date) -> list[SeriesPoint]:
        """Keep precisely the consolidated futures-only contract used by the model."""
        if not isinstance(payload, list):
            raise ValueError("CFTC: invalid response")
        observations = {}
        for row in payload:
            try:
                if row["cftc_contract_market_code"] != "13874+":
                    raise ValueError("wrong contract")
                observed = date.fromisoformat(row["report_date_as_yyyy_mm_dd"][:10])
                oi = float(row["open_interest_all"])
                long = float(row["lev_money_positions_long"])
                short = float(row["lev_money_positions_short"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("CFTC: invalid contract or observation") from exc
            if (observed > today or observed in observations or not all(map(math.isfinite, (oi, long, short)))
                    or oi <= 0 or min(long, short) < 0 or max(long, short) > oi):
                raise ValueError("CFTC: invalid or duplicate observation")
            observations[observed] = SeriesPoint(observed, 100.0 * (long - short) / oi)
        return [observations[d] for d in sorted(observations)]

    async def cftc_equity_positioning(self) -> list[SeriesPoint]:
        """Query CFTC's futures-only PRE directly; never silently use a mirror."""
        payload = await self._get_json(
            CFTC_SP500_TFF_API_URL,
            params={"cftc_contract_market_code": "13874+", "$limit": "600",
                    "$order": "report_date_as_yyyy_mm_dd DESC",
                    "$select": "cftc_contract_market_code,report_date_as_yyyy_mm_dd,open_interest_all,"
                               "lev_money_positions_long,lev_money_positions_short"},
        )
        raw = self._parse_cftc_official(payload, datetime.now(timezone.utc).date())
        # CFTC switched to twice-weekly publication on 2026-12-16.
        # Keep a weekly sample (latest report in each ISO week, including the
        # current partial week) so 156 observations still mean about 3 years.
        weekly = {}
        for point in raw:
            monday = point.date - timedelta(days=point.date.weekday())
            weekly[monday] = point
        return self._rolling_zscore_points(
            [weekly[d] for d in sorted(weekly)], min_observations=156
        )

    @staticmethod
    def _parse_cboe_put_call_html(text: str) -> list[SeriesPoint]:
        ratio_match = re.search(
            r"TOTAL\s+PUT/CALL\s+RATIO(?:<[^>]+>|\s)*([0-9]+(?:\.[0-9]+)?)",
            text,
            flags=re.IGNORECASE,
        )
        if ratio_match is None:
            # Keep a text-only fallback for minor markup changes.
            plain = re.sub(r"<[^>]+>", " ", html.unescape(text))
            plain = re.sub(r"\s+", " ", plain)
            ratio_match = re.search(
                r"TOTAL\s+PUT/CALL\s+RATIO\s+([0-9]+(?:\.[0-9]+)?)",
                plain,
                flags=re.IGNORECASE,
            )
        if ratio_match is None:
            raise ValueError("CBOE put/call: total ratio not found")

        ratio = float(ratio_match.group(1))
        if not 0.05 <= ratio <= 5.0:
            raise ValueError("CBOE put/call: ratio outside validation bounds")

        dates: list[date] = []
        for value in re.findall(r"\b20\d{2}-\d{2}-\d{2}\b", text):
            try:
                dates.append(date.fromisoformat(value))
            except ValueError:
                continue
        if not dates:
            raise ValueError("CBOE put/call: session date not found")
        return [SeriesPoint(max(dates), ratio)]

    async def cboe_put_call_ratio(self) -> list[SeriesPoint]:
        """
        Return Cboe's official Total Put/Call Ratio from the daily statistics page.

        Cboe renders the current session date and ratio in the page HTML. The
        parser validates both fields and fails closed when the table changes.
        """
        text = await self._get_browser_text(CBOE_DAILY_STATS_URL)
        return self._parse_cboe_put_call_html(text)

    @staticmethod
    def _parse_aaii_sentiment_html(
        text: str,
        *,
        today: date | None = None,
    ) -> list[SeriesPoint]:
        # AAII's public historical page presents rows newest-first as:
        # Reported Date | Bullish | Neutral | Bearish.
        plain = re.sub(r"<[^>]+>", " ", html.unescape(text))
        plain = re.sub(r"\s+", " ", plain)
        pattern = re.compile(
            r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+"
            r"(\d{1,2})\s+"
            r"(\d+(?:\.\d+)?)%\s+"
            r"(\d+(?:\.\d+)?)%\s+"
            r"(\d+(?:\.\d+)?)%",
            flags=re.IGNORECASE,
        )
        matches = list(pattern.finditer(plain))
        if not matches:
            raise ValueError("AAII sentiment: no survey rows found")

        anchor = today or datetime.now(timezone.utc).date()
        month_map = {
            "jan": 1,
            "feb": 2,
            "mar": 3,
            "apr": 4,
            "may": 5,
            "jun": 6,
            "jul": 7,
            "aug": 8,
            "sep": 9,
            "oct": 10,
            "nov": 11,
            "dec": 12,
        }
        year = anchor.year
        previous_month: int | None = None
        points: list[SeriesPoint] = []
        for match in matches:
            month = month_map[match.group(1).lower()]
            day = int(match.group(2))
            bullish = float(match.group(3))
            bearish = float(match.group(5))
            if previous_month is None and month > anchor.month + 1:
                year -= 1
            elif previous_month is not None and month > previous_month:
                year -= 1
            previous_month = month

            if not (0.0 <= bullish <= 100.0 and 0.0 <= bearish <= 100.0):
                continue
            try:
                observed = date(year, month, day)
            except ValueError:
                continue
            points.append(SeriesPoint(observed, bullish - bearish))

        # De-duplicate any repeated markup fragments and return chronological data.
        deduped = {point.date: point for point in points}
        result = sorted(deduped.values(), key=lambda point: point.date)
        if len(result) < 2:
            raise ValueError("AAII sentiment: too few validated survey rows")
        return result

    async def aaii_bull_bear_spread(self) -> list[SeriesPoint]:
        """
        Return AAII bullish minus bearish percentage points from its public page.
        """
        text = await self._get_browser_text(AAII_SENTIMENT_URL)
        return self._parse_aaii_sentiment_html(text)

    async def treasury_curve(self) -> list[SeriesPoint]:
        """2s10s from the current Treasury rate artifacts.

        The legacy month XML returns 404 for the current month before it has
        rows, and now 404s for months that do have rows. A 404 must not abort
        the older month or the new yearly CSV.
        """
        now = datetime.now(timezone.utc)
        points: dict[date, SeriesPoint] = {}
        for year in (now.year - 1, now.year):
            await self._merge_treasury_csv(
                points,
                f"{TREASURY_RATES_ROOT}/daily-treasury-rate-archives/"
                f"par-yield-curve-rates-{year}.csv",
            )
        await self._merge_treasury_csv(
            points,
            f"{TREASURY_RATES_ROOT}/current-month/par-yield-curve/csv/current-month.csv",
        )
        try:
            payload = await self._get_json(TREASURY_CURRENT_URL)
            current = payload.get("current") if isinstance(payload, dict) else None
            point = (
                self._treasury_spread_from_mapping(current)
                if isinstance(current, dict)
                else None
            )
            if point is not None:
                points[point.date] = point
        except (httpx.HTTPError, ValueError, TypeError, OSError):
            pass
        if not points:
            for point in await self._legacy_treasury_months(now):
                points[point.date] = point
        if not points and self._fred_api_key():
            logger.warning("Treasury curve source=FRED T10Y2Y")
            return await self.fred("T10Y2Y")
        if not points:
            raise ValueError("Treasury curve: no recent 2Y/10Y observations")
        return [points[observed] for observed in sorted(points)]

    async def _merge_treasury_csv(self, points: dict[date, SeriesPoint], url: str) -> None:
        try:
            text = await self._get_text(url)
        except (httpx.HTTPError, OSError):
            return
        for point in self._parse_treasury_csv(text):
            points[point.date] = point

    async def _legacy_treasury_months(self, now: datetime) -> list[SeriesPoint]:
        collected: list[SeriesPoint] = []
        for month_back in (0, 1):
            year = now.year
            month = now.month - month_back
            if month <= 0:
                year -= 1
                month += 12
            url = TREASURY_URL.format(yyyymm=f"{year:04d}{month:02d}")
            try:
                text = await self._get_text(url)
            except (httpx.HTTPError, OSError):
                continue
            collected.extend(self._parse_treasury_spread(text))
        return collected

    @staticmethod
    def _parse_treasury_csv(text: str) -> list[SeriesPoint]:
        points: list[SeriesPoint] = []
        for row in csv.DictReader(io.StringIO(text)):
            point = PublicSourceClient._treasury_spread_from_mapping(row)
            if point is not None:
                points.append(point)
        return points

    @staticmethod
    def _treasury_spread_from_mapping(row: dict) -> SeriesPoint | None:
        raw_date = str(row.get("Date") or "").strip()
        observed = None
        for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
            try:
                observed = datetime.strptime(raw_date, fmt).date()
                break
            except ValueError:
                continue
        if observed is None:
            return None

        def number(key: str) -> float | None:
            text = str(row.get(key) or "").strip()
            if text.upper() in {"", "N/A", "NA"}:
                return None
            try:
                return float(text)
            except ValueError:
                return None

        two_year = number("2 Yr")
        ten_year = number("10 Yr")
        if two_year is None or ten_year is None:
            return None
        return SeriesPoint(observed, ten_year - two_year)

    @staticmethod
    def _parse_treasury_spread(xml: str) -> list[SeriesPoint]:
        blocks = re.findall(r"<m:properties>[\s\S]*?</m:properties>", xml)
        points: list[SeriesPoint] = []
        for block in blocks:
            date_match = re.search(r"<d:NEW_DATE[^>]*>([^<]+)</d:NEW_DATE>", block)
            two_match = re.search(r"<d:BC_2YEAR[^>]*>([^<]*)</d:BC_2YEAR>", block)
            ten_match = re.search(r"<d:BC_10YEAR[^>]*>([^<]*)</d:BC_10YEAR>", block)
            if not date_match or not two_match or not ten_match:
                continue
            try:
                observed = date.fromisoformat(date_match.group(1)[:10])
                spread = float(ten_match.group(1)) - float(two_match.group(1))
            except ValueError:
                continue
            points.append(SeriesPoint(observed, spread))
        points.sort(key=lambda point: point.date)
        return points

    async def treasury_real_yield(self) -> list[SeriesPoint]:
        """10Y real yield from the official Treasury par real yield curve.

        Year CSVs are preferred. Early January also reads the previous year so
        the series does not go empty at the calendar boundary. Month XML is
        the backup when a yearly CSV is missing.
        """
        now = datetime.now(timezone.utc)
        points: dict[date, SeriesPoint] = {}
        years = [now.year - 1, now.year]
        for year in years:
            await self._merge_treasury_real_yield_csv(
                points,
                TREASURY_REAL_YIELD_CSV_URL.format(year=year),
            )
        if not points:
            for month_back in (0, 1):
                year = now.year
                month = now.month - month_back
                if month <= 0:
                    year -= 1
                    month += 12
                url = TREASURY_REAL_YIELD_XML_URL.format(yyyymm=f"{year:04d}{month:02d}")
                try:
                    text = await self._get_text(url)
                except (httpx.HTTPError, OSError):
                    continue
                for point in self._parse_treasury_real_yield_xml(text):
                    points[point.date] = point
        if not points:
            raise ValueError("Treasury real yield: no 10Y observations")
        return [points[observed] for observed in sorted(points)]

    async def _merge_treasury_real_yield_csv(
        self,
        points: dict[date, SeriesPoint],
        url: str,
    ) -> None:
        try:
            text = await self._get_text(url)
        except (httpx.HTTPError, OSError):
            return
        for point in self._parse_treasury_real_yield_csv(text):
            points[point.date] = point

    @staticmethod
    def _parse_treasury_real_yield_csv(text: str) -> list[SeriesPoint]:
        points: list[SeriesPoint] = []
        for row in csv.DictReader(io.StringIO(text)):
            raw_date = str(row.get("Date") or "").strip()
            observed = None
            for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
                try:
                    observed = datetime.strptime(raw_date, fmt).date()
                    break
                except ValueError:
                    continue
            raw_value = str(row.get("10 YR") or "").strip()
            if observed is None or raw_value.upper() in {"", "N/A", "NA"}:
                continue
            try:
                value = float(raw_value)
            except ValueError:
                continue
            points.append(SeriesPoint(observed, value, "U.S. Treasury"))
        points.sort(key=lambda point: point.date)
        return points

    @staticmethod
    def _parse_treasury_real_yield_xml(xml: str) -> list[SeriesPoint]:
        blocks = re.findall(r"<m:properties>[\s\S]*?</m:properties>", xml)
        points: list[SeriesPoint] = []
        for block in blocks:
            date_match = re.search(r"<d:NEW_DATE[^>]*>([^<]+)</d:NEW_DATE>", block)
            ten_match = re.search(r"<d:TC_10YEAR[^>]*>([^<]*)</d:TC_10YEAR>", block)
            if not date_match or not ten_match:
                continue
            try:
                observed = date.fromisoformat(date_match.group(1)[:10])
                value = float(ten_match.group(1))
            except ValueError:
                continue
            points.append(SeriesPoint(observed, value, "U.S. Treasury"))
        points.sort(key=lambda point: point.date)
        return points

    async def ofr(self) -> list[SeriesPoint]:
        text = await self._get_text(OFR_URL)
        rows = csv.reader(io.StringIO(text))
        next(rows, None)
        points: list[SeriesPoint] = []
        for row in rows:
            if len(row) < 2:
                continue
            try:
                observed = date.fromisoformat(row[0].strip())
                value = float(row[1])
            except (ValueError, TypeError):
                continue
            points.append(SeriesPoint(observed, value))
        if not points:
            raise ValueError("OFR FSI: no usable observations")
        points.sort(key=lambda point: point.date)
        return points

    async def lbma_gold(self) -> list[SeriesPoint]:
        body = await self._get_json(LBMA_GOLD_URL)
        if not isinstance(body, list):
            raise ValueError("LBMA gold: unexpected response shape")
        points: list[SeriesPoint] = []
        for row in body:
            if not isinstance(row, dict):
                continue
            values = row.get("v")
            try:
                observed = date.fromisoformat(str(row.get("d")))
                value = float(values[0]) if isinstance(values, list) and values else None
            except (ValueError, TypeError, IndexError):
                continue
            if value is None or value <= 0:
                continue
            points.append(SeriesPoint(observed, value))
        if not points:
            raise ValueError("LBMA gold: no usable observations")
        points.sort(key=lambda point: point.date)
        return points
