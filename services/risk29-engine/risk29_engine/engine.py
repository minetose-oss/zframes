from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import yaml

from .market_calendar import market_freshness, sessions_behind
from .models import (
    Risk29Category,
    Risk29Change,
    Risk29Health,
    Risk29History,
    Risk29HistoryPoint,
    Risk29Signal,
    Risk29Snapshot,
)
from .scoring import (
    SeriesPoint,
    average_pairwise_correlation_series,
    core_inflation_momentum_features,
    direction_from_scores,
    equity_trend_score,
    freshness_from_date,
    freshness_from_sessions,
    hold_until_scheduled_release,
    level_change_features,
    mean_score,
    net_liquidity_series,
    oil_shock_features,
    one_day_change,
    pct_change,
    piecewise,
    realized_volatility_regime_features,
    regime_from_score,
    rolling_zscore_features,
    sahm_labor_deterioration_features,
    spread_series,
    state_from_score,
)
from .sources import (
    AAII_SENTIMENT_URL,
    BOJ_POLICY_RSS_URL,
    CBOE_DAILY_STATS_URL,
    CFTC_SP500_TFF_SOURCE_URL,
    FRED_URL,
    GPR_DAILY_URL,
    LBMA_GOLD_URL,
    MARKET_BREADTH_SOURCE_URL,
    FORWARD_PE_SOURCE_URL,
    OFR_URL,
    SHILLER_PAGE_URL,
    SourceClient,
)

CATEGORY_ORDER = [
    "macro",
    "credit",
    "valuation",
    "sentiment",
    "qualitative",
    "liquidity",
    "global",
    "technical",
]

SOURCE_URLS = {
    "fred": FRED_URL,
    "fred_spread": FRED_URL,
    "fred_net_liquidity": FRED_URL,
    "fred_cross_asset_corr": FRED_URL,
    "ofr": OFR_URL,
    "lbma_gold": LBMA_GOLD_URL,
    "shiller": SHILLER_PAGE_URL,
    "gpr_geopolitical": GPR_DAILY_URL,
    "policy_rss": BOJ_POLICY_RSS_URL,
    "market_breadth": MARKET_BREADTH_SOURCE_URL,
    "forward_pe_percentile": FORWARD_PE_SOURCE_URL,
    "cftc_equity_positioning": CFTC_SP500_TFF_SOURCE_URL,
    "cboe_put_call": CBOE_DAILY_STATS_URL,
    "aaii_sentiment": AAII_SENTIMENT_URL,
    "treasury_curve": (
        "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
        "TextView?type=daily_treasury_yield_curve"
    ),
    "treasury_real_yield": (
        "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
        "TextView?type=daily_treasury_real_yield_curve"
    ),
}


class JsonSnapshotStore:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.latest_path = root / "latest.json"
        self.history_path = root / "history.json"

    def load_latest(self) -> Risk29Snapshot | None:
        if not self.latest_path.exists():
            return None
        try:
            return Risk29Snapshot.model_validate_json(self.latest_path.read_text())
        except Exception:
            return None

    def save_latest(self, snapshot: Risk29Snapshot) -> None:
        self.latest_path.write_text(snapshot.model_dump_json(indent=2))

    def load_history(self) -> Risk29History:
        if not self.history_path.exists():
            return Risk29History(
                generatedAt=datetime.now(timezone.utc).isoformat(),
                points=[],
            )
        try:
            return Risk29History.model_validate_json(self.history_path.read_text())
        except Exception:
            return Risk29History(
                generatedAt=datetime.now(timezone.utc).isoformat(),
                points=[],
            )

    def append_history(self, snapshot: Risk29Snapshot) -> None:
        history = self.load_history()
        generated = datetime.fromisoformat(snapshot.generatedAt.replace("Z", "+00:00"))
        point = Risk29HistoryPoint(
            time=int(generated.timestamp() * 1000),
            score=snapshot.score,
            state=snapshot.state,
            categoryScores={
                category.id: category.score
                for category in snapshot.categories
                if category.score is not None
            },
        )
        if history.points and point.time <= history.points[-1].time:
            return
        history.points.append(point)
        # Local JSON is a Phase 1A store, not the final database. Keep enough
        # points for a full year at the production twice-daily cadence, plus
        # headroom for manual publishes, while still bounding local growth.
        history.points = history.points[-1200:]
        history.generatedAt = snapshot.generatedAt
        self.history_path.write_text(history.model_dump_json(indent=2))


class Risk29Engine:
    def __init__(
        self,
        sources: SourceClient,
        *,
        config_path: Path | None = None,
        data_dir: Path | None = None,
        refresh_seconds: int | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ):
        path = config_path or Path(__file__).with_name("signals.yaml")
        self.config = yaml.safe_load(path.read_text())
        if not isinstance(self.config, dict):
            raise ValueError("Risk29 config must be a mapping")
        self.sources = sources
        root = data_dir or Path(os.getenv("RISK29_DATA_DIR", str(Path(__file__).parent / ".data")))
        self.store = JsonSnapshotStore(root)
        self.refresh_seconds = refresh_seconds or int(os.getenv("RISK29_REFRESH_SECONDS", "300"))
        self.now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._cache: Risk29Snapshot | None = None
        self._cache_until = 0.0
        self._lock = asyncio.Lock()

    @property
    def threshold_version(self) -> str:
        return str(self.config["threshold_version"])

    @property
    def model_version(self) -> str:
        return str(self.config["model_version"])

    async def latest(self, *, force: bool = False) -> Risk29Snapshot:
        now_mono = time.monotonic()
        if not force and self._cache is not None and now_mono < self._cache_until:
            return self._cache
        async with self._lock:
            now_mono = time.monotonic()
            if not force and self._cache is not None and now_mono < self._cache_until:
                return self._cache
            snapshot = await self._build_snapshot()
            self.store.save_latest(snapshot)
            self.store.append_history(snapshot)
            self._cache = snapshot
            self._cache_until = time.monotonic() + self.refresh_seconds
            return snapshot

    def history(self, days: int = 30) -> Risk29History:
        days = max(1, min(days, 365))
        history = self.store.load_history()
        cutoff = int((self.now_fn() - timedelta(days=days)).timestamp() * 1000)
        return Risk29History(
            generatedAt=history.generatedAt,
            points=[point for point in history.points if point.time >= cutoff],
        )

    async def _build_snapshot(self) -> Risk29Snapshot:
        now = self.now_fn().astimezone(timezone.utc)
        configs: list[dict[str, Any]] = list(self.config.get("signals", []))
        signals = await asyncio.gather(*(self._build_signal(item, now) for item in configs))
        categories = self._aggregate_categories(signals, configs)

        health = Risk29Health(
            available=sum(
                signal.state != "unavailable"
                and signal.freshness != "error"
                and signal.value is not None
                and signal.riskScore is not None
                for signal in signals
            ),
            stale=sum(signal.freshness == "stale" for signal in signals),
            errored=sum(signal.freshness == "error" for signal in signals),
            total=len(signals),
        )

        weighted = [
            (category.score, category.weight)
            for category in categories
            if category.score is not None and category.weight > 0
        ]
        active_weight = sum(weight for _, weight in weighted)

        configured_categories = [
            category
            for category in categories
            if category.totalSignals > 0 and category.weight > 0
        ]
        configured_weight = sum(category.weight for category in configured_categories)
        available_weight = sum(
            category.weight for category in configured_categories if category.score is not None
        )
        weight_coverage = available_weight / configured_weight if configured_weight else 0.0
        usable = sum(
            signal.state != "unavailable"
            and signal.freshness in {"fresh", "delayed"}
            and signal.value is not None
            and signal.riskScore is not None
            for signal in signals
        )
        signal_coverage = usable / health.total if health.total else 0.0
        min_signal_coverage = float(self.config.get("minimum_signal_coverage", 0.70))
        min_weight_coverage = float(self.config.get("minimum_weight_coverage", 0.75))
        enough_coverage = (
            signal_coverage >= min_signal_coverage
            and weight_coverage >= min_weight_coverage
        )

        # Missing data must never manufacture a reassuring low-risk reading.
        # We keep partial category/signal detail visible, but the aggregate is
        # unavailable until enough of the configured model is live.
        overall = (
            round(sum(score * weight for score, weight in weighted) / active_weight, 2)
            if active_weight and enough_coverage
            else None
        )
        previous = self.store.load_latest()
        changes = self._changes(previous, signals)
        state = state_from_score(overall)
        return Risk29Snapshot(
            modelVersion=self.model_version,
            thresholdVersion=self.threshold_version,
            generatedAt=now.isoformat(),
            score=overall,
            state=state,
            regime=regime_from_score(overall),
            categories=categories,
            signals=signals,
            changes=changes,
            health=health,
        )

    async def _build_signal(self, cfg: dict[str, Any], now: datetime) -> Risk29Signal:
        signal_id = str(cfg["id"])
        fetch_kind = str(cfg["fetch"])
        fetched_at = now.isoformat()
        try:
            points = await self._load_points(cfg)
            if not points:
                raise ValueError("source returned no observations")
            score, previous_score = self._score_points(cfg, points)
            latest = points[-1]
            freshness_cfg = cfg.get("freshness") or {}
            freshness, age_seconds, freshness_limit = self._signal_freshness(
                latest.date,
                now,
                freshness_cfg,
            )
            freshness_reason = None
            if freshness == "stale":
                freshness_reason = (
                    f"stale asOf={latest.date.isoformat()} "
                    f"ageHours={age_seconds / 3600.0:.1f} limit={freshness_limit}"
                )
            if signal_id in {"sp500_trend", "nasdaq_trend", "vix", "realized_volatility_regime"}:
                freshness, market_reason = market_freshness(latest.date, now, freshness)
                if market_reason:
                    freshness_reason = market_reason
            if signal_id == "oil_shock":
                freshness, release_reason = self._oil_release_freshness(freshness, now)
                if release_reason:
                    freshness_reason = release_reason
            transform = str(cfg.get("transform"))
            if transform == "core_inflation_3m_annualized_vs_12m":
                current_3m, _gap, previous_3m, _previous_gap = (
                    core_inflation_momentum_features(points)
                )
                signal_value = current_3m
                change = (
                    current_3m - previous_3m if previous_3m is not None else None
                )
                change_window = "1m" if change is not None else None
            elif transform == "sahm_level_and_change":
                current, change_3m, _previous, _previous_change_3m = (
                    sahm_labor_deterioration_features(points)
                )
                signal_value = current
                change = change_3m
                change_window = "3m"
            elif transform == "level_momentum_and_zscore":
                signal_value = latest.value
                momentum_periods = int(cfg.get("momentum_periods", 4))
                change = pct_change(points, momentum_periods)
                change_window = str(cfg.get("change_window", "4w"))
            elif transform == "spread_and_zscore":
                signal_value = latest.value
                change = one_day_change(points, percent=False)
                change_window = (
                    str(cfg.get("change_window", "1d"))
                    if change is not None
                    else None
                )
            elif transform == "piecewise_and_change":
                periods = int(cfg.get("change_periods", 63))
                current, level_change, _previous, _previous_change = (
                    level_change_features(points, periods)
                )
                signal_value = current
                change = level_change
                change_window = str(cfg.get("change_window", "3m"))
            elif transform == "momentum_20d_plus_realized_vol":
                momentum, _volatility, previous_momentum, _previous_volatility = (
                    oil_shock_features(
                        points,
                        momentum_periods=int(cfg.get("momentum_periods", 20)),
                        volatility_periods=int(cfg.get("volatility_periods", 20)),
                    )
                )
                signal_value = momentum
                change = (
                    momentum - previous_momentum
                    if previous_momentum is not None
                    else None
                )
                change_window = str(cfg.get("change_window", "1d"))
            elif transform == "average_20d_correlation_zscore":
                (
                    _current_level,
                    current_zscore,
                    _previous_level,
                    previous_zscore,
                ) = rolling_zscore_features(
                    points,
                    lookback=int(cfg.get("zscore_lookback", 252)),
                    min_observations=int(cfg.get("zscore_min_observations", 60)),
                )
                signal_value = current_zscore
                change = (
                    current_zscore - previous_zscore
                    if previous_zscore is not None
                    else None
                )
                change_window = str(cfg.get("change_window", "1d"))
            elif transform == "rv20_vs_rv60_plus_percentile":
                (
                    current_rv20,
                    _current_rv60,
                    _current_ratio,
                    _current_percentile,
                    previous_rv20,
                    _previous_rv60,
                    _previous_ratio,
                    _previous_percentile,
                ) = realized_volatility_regime_features(
                    points,
                    short_periods=int(cfg.get("short_periods", 20)),
                    long_periods=int(cfg.get("long_periods", 60)),
                    percentile_lookback=int(cfg.get("percentile_lookback", 252)),
                    min_percentile_observations=int(
                        cfg.get("min_percentile_observations", 60)
                    ),
                )
                signal_value = current_rv20
                change = (
                    current_rv20 - previous_rv20
                    if previous_rv20 is not None
                    else None
                )
                change_window = str(cfg.get("change_window", "1d"))
            else:
                signal_value = latest.value
                change_percent = transform in {"equity_trend", "momentum_20d"}
                change = one_day_change(points, percent=change_percent)
                change_window = (
                    str(cfg.get("change_window", "1d"))
                    if change is not None
                    else None
                )
            state = state_from_score(score)
            return Risk29Signal(
                id=signal_id,
                label=str(cfg["label"]),
                category=cfg["category"],
                source=latest.source or str(cfg["source"]),
                sourceSeries=str(cfg.get("source_series")) if cfg.get("source_series") else None,
                sourceUrl={"CBOE Official": "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv", "EIA Official": "https://www.eia.gov/dnav/pet/hist_xls/RWTCd.xls"}.get(latest.source, SOURCE_URLS.get(fetch_kind)),
                value=round(signal_value, 6),
                unit=str(cfg["unit"]),
                riskScore=round(score, 2),
                state=state,
                direction=direction_from_scores(score, previous_score),
                change=round(change, 6) if change is not None else None,
                changeWindow=change_window,
                asOf=latest.date.isoformat(),
                fetchedAt=fetched_at,
                ageSeconds=age_seconds,
                freshness=freshness,
                reason=freshness_reason,
                thresholdVersion=self.threshold_version,
            )
        except Exception as exc:
            return Risk29Signal(
                id=signal_id,
                label=str(cfg["label"]),
                category=cfg["category"],
                source=str(cfg["source"]),
                sourceSeries=str(cfg.get("source_series")) if cfg.get("source_series") else None,
                sourceUrl=SOURCE_URLS.get(fetch_kind),
                value=None,
                unit=str(cfg["unit"]),
                riskScore=None,
                state="unavailable",
                asOf=None,
                fetchedAt=fetched_at,
                ageSeconds=None,
                freshness="error",
                reason=f"{type(exc).__name__}: {exc}"[:500],
                thresholdVersion=self.threshold_version,
            )

    @staticmethod
    def _signal_freshness(
        as_of: date,
        now: datetime,
        freshness_cfg: dict[str, Any],
    ) -> tuple[str, float | None, str]:
        calendar = str(freshness_cfg.get("calendar") or "").strip().lower()
        if calendar == "xnys" or "fresh_sessions" in freshness_cfg:
            fresh_sessions = int(freshness_cfg.get("fresh_sessions", 2))
            delayed_sessions = int(freshness_cfg.get("delayed_sessions", 4))
            lag = sessions_behind(as_of, now)
            freshness, age_seconds = freshness_from_sessions(
                as_of,
                now,
                fresh_sessions,
                delayed_sessions,
                lag,
            )
            return freshness, age_seconds, f"{delayed_sessions} sessions"
        delayed_hours = float(freshness_cfg.get("delayed_hours", 120))
        freshness, age_seconds = freshness_from_date(
            as_of,
            now,
            float(freshness_cfg.get("fresh_hours", 72)),
            delayed_hours,
        )
        return freshness, age_seconds, f"{delayed_hours:g}h"

    def _oil_release_freshness(
        self,
        freshness: str,
        now: datetime,
    ) -> tuple[str, str | None]:
        health = getattr(self.sources, "provider_health", {}).get("DCOILWTICO") or {}
        raw_release = health.get("nextReleaseDate")
        next_release = None
        if isinstance(raw_release, str) and raw_release:
            try:
                next_release = date.fromisoformat(raw_release[:10])
            except ValueError:
                next_release = None
        today = now.astimezone(ZoneInfo("America/New_York")).date()
        return hold_until_scheduled_release(
            freshness,
            str(health.get("releaseStatus") or "") or None,
            next_release,
            today,
        )

    async def _load_points(self, cfg: dict[str, Any]) -> list[SeriesPoint]:
        fetch_kind = str(cfg["fetch"])
        if fetch_kind == "fred":
            return await self.sources.fred(str(cfg["source_series"]))
        if fetch_kind == "fred_spread":
            left_id = str(cfg["source_series_left"])
            right_id = str(cfg["source_series_right"])
            left, right = await asyncio.gather(
                self.sources.fred(left_id),
                self.sources.fred(right_id),
            )
            return spread_series(left, right)
        if fetch_kind == "fred_net_liquidity":
            assets_id = str(cfg["source_series_assets"])
            tga_id = str(cfg["source_series_tga"])
            rrp_id = str(cfg["source_series_rrp"])
            assets, tga, rrp = await asyncio.gather(
                self.sources.fred(assets_id),
                self.sources.fred(tga_id),
                self.sources.fred(rrp_id),
            )
            return net_liquidity_series(assets, tga, rrp)
        if fetch_kind == "fred_cross_asset_corr":
            series_ids = [str(value) for value in cfg.get("source_series_list", [])]
            if len(series_ids) < 3:
                raise ValueError("cross-asset correlation requires source_series_list")
            series = await asyncio.gather(
                *(self.sources.fred(series_id) for series_id in series_ids)
            )
            return average_pairwise_correlation_series(
                series,
                window=int(cfg.get("correlation_window", 20)),
            )
        if fetch_kind == "treasury_curve":
            return await self.sources.treasury_curve()
        if fetch_kind == "ofr":
            return await self.sources.ofr()
        if fetch_kind == "lbma_gold":
            return await self.sources.lbma_gold()
        if fetch_kind == "shiller":
            return await self.sources.shiller(str(cfg["source_metric"]))
        if fetch_kind == "gpr_geopolitical":
            return await self.sources.gpr_geopolitical_shock()
        if fetch_kind == "policy_rss":
            return await self.sources.policy_regime_shock()
        if fetch_kind == "market_breadth":
            return await self.sources.market_breadth()
        if fetch_kind == "forward_pe_percentile":
            return await self.sources.sp500_forward_pe_percentile()
        if fetch_kind == "cftc_equity_positioning":
            return await self.sources.cftc_equity_positioning()
        if fetch_kind == "cboe_put_call":
            return await self.sources.cboe_put_call_ratio()
        if fetch_kind == "aaii_sentiment":
            return await self.sources.aaii_bull_bear_spread()
        raise ValueError(f"unknown fetch source {fetch_kind}")

    def _score_points(self, cfg: dict[str, Any], points: list[SeriesPoint]) -> tuple[float, float | None]:
        transform = str(cfg["transform"])
        knots = cfg.get("points") or []
        if transform in {
            "piecewise_latest",
            "pct_above_200dma_plus_advance_decline",
        }:
            current = piecewise(points[-1].value, knots)
            previous = piecewise(points[-2].value, knots) if len(points) >= 2 else None
            return current, previous
        if transform == "equity_trend":
            current = equity_trend_score(points)
            previous = equity_trend_score(points[:-1]) if len(points) >= 201 else None
            return current, previous
        if transform == "momentum_20d":
            feature = pct_change(points, 20)
            if feature is None:
                raise ValueError("20-session momentum requires at least 21 observations")
            current = piecewise(feature, knots)
            previous_feature = pct_change(points[:-1], 20) if len(points) >= 22 else None
            previous = piecewise(previous_feature, knots) if previous_feature is not None else None
            return current, previous
        if transform == "core_inflation_3m_annualized_vs_12m":
            current_3m, current_gap, previous_3m, previous_gap = (
                core_inflation_momentum_features(points)
            )
            acceleration_knots = cfg.get("acceleration_points") or []
            level_weight = float(cfg.get("level_weight", 0.7))
            acceleration_weight = float(cfg.get("acceleration_weight", 0.3))
            if abs(level_weight + acceleration_weight - 1.0) > 1e-9:
                raise ValueError("core inflation weights must sum to 1")
            current = (
                piecewise(current_3m, knots) * level_weight
                + piecewise(current_gap, acceleration_knots) * acceleration_weight
            )
            previous = (
                piecewise(previous_3m, knots) * level_weight
                + piecewise(previous_gap, acceleration_knots) * acceleration_weight
                if previous_3m is not None and previous_gap is not None
                else None
            )
            return current, previous
        if transform == "sahm_level_and_change":
            current_level, current_change, previous_level, previous_change = (
                sahm_labor_deterioration_features(points)
            )
            change_knots = cfg.get("change_points") or []
            level_weight = float(cfg.get("level_weight", 0.8))
            change_weight = float(cfg.get("change_weight", 0.2))
            if abs(level_weight + change_weight - 1.0) > 1e-9:
                raise ValueError("Sahm labor weights must sum to 1")
            current = (
                piecewise(current_level, knots) * level_weight
                + piecewise(current_change or 0.0, change_knots) * change_weight
            )
            previous = (
                piecewise(previous_level, knots) * level_weight
                + piecewise(previous_change, change_knots) * change_weight
                if previous_level is not None and previous_change is not None
                else None
            )
            return current, previous
        if transform == "level_momentum_and_zscore":
            momentum_periods = int(cfg.get("momentum_periods", 4))
            zscore_lookback = int(cfg.get("zscore_lookback", 52))
            zscore_min_observations = int(cfg.get("zscore_min_observations", 26))
            current_level, current_zscore, previous_level, previous_zscore = (
                rolling_zscore_features(
                    points,
                    lookback=zscore_lookback,
                    min_observations=zscore_min_observations,
                )
            )
            current_momentum = pct_change(points, momentum_periods)
            previous_momentum = pct_change(points[:-1], momentum_periods)
            if current_momentum is None:
                raise ValueError("net liquidity momentum requires more observations")

            momentum_knots = cfg.get("momentum_points") or []
            zscore_knots = cfg.get("zscore_points") or []
            momentum_weight = float(cfg.get("momentum_weight", 0.6))
            zscore_weight = float(cfg.get("zscore_weight", 0.4))
            if abs(momentum_weight + zscore_weight - 1.0) > 1e-9:
                raise ValueError("net-liquidity weights must sum to 1")

            current = (
                piecewise(current_momentum, momentum_knots) * momentum_weight
                + piecewise(current_zscore, zscore_knots) * zscore_weight
            )
            previous = (
                piecewise(previous_momentum, momentum_knots) * momentum_weight
                + piecewise(previous_zscore, zscore_knots) * zscore_weight
                if previous_level is not None
                and previous_momentum is not None
                and previous_zscore is not None
                else None
            )
            return current, previous
        if transform == "spread_and_zscore":
            lookback = int(cfg.get("zscore_lookback", 252))
            min_observations = int(cfg.get("zscore_min_observations", 60))
            current_level, current_zscore, previous_level, previous_zscore = (
                rolling_zscore_features(
                    points,
                    lookback=lookback,
                    min_observations=min_observations,
                )
            )
            zscore_knots = cfg.get("zscore_points") or []
            level_weight = float(cfg.get("level_weight", 0.6))
            zscore_weight = float(cfg.get("zscore_weight", 0.4))
            if abs(level_weight + zscore_weight - 1.0) > 1e-9:
                raise ValueError("spread-and-zscore weights must sum to 1")
            current = (
                piecewise(current_level, knots) * level_weight
                + piecewise(current_zscore, zscore_knots) * zscore_weight
            )
            previous = (
                piecewise(previous_level, knots) * level_weight
                + piecewise(previous_zscore, zscore_knots) * zscore_weight
                if previous_level is not None and previous_zscore is not None
                else None
            )
            return current, previous
        if transform == "average_20d_correlation_zscore":
            (
                _current_level,
                current_zscore,
                _previous_level,
                previous_zscore,
            ) = rolling_zscore_features(
                points,
                lookback=int(cfg.get("zscore_lookback", 252)),
                min_observations=int(cfg.get("zscore_min_observations", 60)),
            )
            current = piecewise(current_zscore, knots)
            previous = (
                piecewise(previous_zscore, knots)
                if previous_zscore is not None
                else None
            )
            return current, previous
        if transform == "momentum_20d_plus_realized_vol":
            (
                current_momentum,
                current_volatility,
                previous_momentum,
                previous_volatility,
            ) = oil_shock_features(
                points,
                momentum_periods=int(cfg.get("momentum_periods", 20)),
                volatility_periods=int(cfg.get("volatility_periods", 20)),
            )
            momentum_knots = cfg.get("momentum_points") or []
            volatility_knots = cfg.get("volatility_points") or []
            momentum_weight = float(cfg.get("momentum_weight", 0.65))
            volatility_weight = float(cfg.get("volatility_weight", 0.35))
            if abs(momentum_weight + volatility_weight - 1.0) > 1e-9:
                raise ValueError("oil-shock weights must sum to 1")
            current = (
                piecewise(abs(current_momentum), momentum_knots) * momentum_weight
                + piecewise(current_volatility, volatility_knots)
                * volatility_weight
            )
            previous = (
                piecewise(abs(previous_momentum), momentum_knots) * momentum_weight
                + piecewise(previous_volatility, volatility_knots)
                * volatility_weight
                if previous_momentum is not None
                and previous_volatility is not None
                else None
            )
            return current, previous
        if transform == "rv20_vs_rv60_plus_percentile":
            (
                _current_rv20,
                _current_rv60,
                current_ratio,
                current_percentile,
                _previous_rv20,
                _previous_rv60,
                previous_ratio,
                previous_percentile,
            ) = realized_volatility_regime_features(
                points,
                short_periods=int(cfg.get("short_periods", 20)),
                long_periods=int(cfg.get("long_periods", 60)),
                percentile_lookback=int(cfg.get("percentile_lookback", 252)),
                min_percentile_observations=int(
                    cfg.get("min_percentile_observations", 60)
                ),
            )
            ratio_knots = cfg.get("ratio_points") or []
            percentile_knots = cfg.get("percentile_points") or []
            ratio_weight = float(cfg.get("ratio_weight", 0.55))
            percentile_weight = float(cfg.get("percentile_weight", 0.45))
            if abs(ratio_weight + percentile_weight - 1.0) > 1e-9:
                raise ValueError("realized-volatility weights must sum to 1")
            current = (
                piecewise(current_ratio, ratio_knots) * ratio_weight
                + piecewise(current_percentile, percentile_knots)
                * percentile_weight
            )
            previous = (
                piecewise(previous_ratio, ratio_knots) * ratio_weight
                + piecewise(previous_percentile, percentile_knots)
                * percentile_weight
                if previous_ratio is not None
                and previous_percentile is not None
                else None
            )
            return current, previous
        if transform == "piecewise_and_change":
            periods = int(cfg.get("change_periods", 63))
            current_level, current_change, previous_level, previous_change = (
                level_change_features(points, periods)
            )
            change_knots = cfg.get("change_points") or []
            level_weight = float(cfg.get("level_weight", 0.8))
            change_weight = float(cfg.get("change_weight", 0.2))
            if abs(level_weight + change_weight - 1.0) > 1e-9:
                raise ValueError("level-and-change weights must sum to 1")
            current = (
                piecewise(current_level, knots) * level_weight
                + piecewise(current_change, change_knots) * change_weight
            )
            previous = (
                piecewise(previous_level, knots) * level_weight
                + piecewise(previous_change, change_knots) * change_weight
                if previous_level is not None and previous_change is not None
                else None
            )
            return current, previous
        raise ValueError(f"unknown transform {transform}")

    def _aggregate_categories(
        self,
        signals: list[Risk29Signal],
        configs: list[dict[str, Any]],
    ) -> list[Risk29Category]:
        category_cfg: dict[str, dict[str, Any]] = self.config["categories"]
        out: list[Risk29Category] = []
        for category_id in CATEGORY_ORDER:
            members = [signal for signal in signals if signal.category == category_id]
            total = sum(str(cfg.get("category")) == category_id for cfg in configs)
            # Stale observations remain visible but are intentionally not used to
            # claim a current category score.
            usable = [
                signal
                for signal in members
                if signal.riskScore is not None
                and signal.state != "unavailable"
                and signal.freshness in {"fresh", "delayed"}
            ]
            score = mean_score(signal.riskScore for signal in usable if signal.riskScore is not None)
            meta = category_cfg[category_id]
            out.append(
                Risk29Category(
                    id=category_id,
                    label=str(meta["label"]),
                    weight=float(meta["weight"]),
                    score=score,
                    state=state_from_score(score),
                    availableSignals=len(usable),
                    totalSignals=total,
                )
            )
        return out

    @staticmethod
    def _changes(previous: Risk29Snapshot | None, signals: list[Risk29Signal]) -> list[Risk29Change]:
        if previous is None:
            return []
        old = {signal.id: signal for signal in previous.signals}
        changes: list[Risk29Change] = []
        for signal in signals:
            prior = old.get(signal.id)
            if prior is None or signal.riskScore is None or prior.riskScore is None:
                continue
            delta = round(signal.riskScore - prior.riskScore, 2)
            state_changed = signal.state != prior.state
            if not state_changed and abs(delta) < 5:
                continue
            summary = (
                f"{signal.label} moved {prior.state.upper()} → {signal.state.upper()}."
                if state_changed
                else f"{signal.label} risk score moved {delta:+.1f} points."
            )
            changes.append(
                Risk29Change(
                    signalId=signal.id,
                    label=signal.label,
                    fromState=prior.state,
                    toState=signal.state,
                    scoreDelta=delta,
                    summary=summary,
                )
            )
        changes.sort(key=lambda item: abs(item.scoreDelta or 0), reverse=True)
        return changes
