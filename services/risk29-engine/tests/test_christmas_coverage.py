from datetime import date, datetime, timezone
from pathlib import Path

import yaml

from risk29_engine.engine import Risk29Engine
from risk29_engine.market_calendar import market_freshness
from risk29_engine.scoring import freshness_from_date

# Last successful publication before the failed 2026-12-29 00:38 UTC run.
PUBLISHED_ASOF = {
    "vix": date(2026, 12, 24),
    "sp500_trend": date(2026, 12, 23),
    "nasdaq_trend": date(2026, 12, 24),
    "curve_2s10s": date(2026, 12, 24),
    "hy_oas": date(2026, 12, 23),
    "ig_oas": date(2026, 12, 23),
    "real_yield_10y": date(2026, 12, 22),
    "broad_dollar": date(2026, 12, 18),
    "ofr_fsi": date(2026, 12, 24),
    "gold_trend": date(2026, 12, 24),
    "core_inflation_momentum": date(2026, 11, 1),
    "sahm_labor_deterioration": date(2026, 11, 1),
    "baa_treasury_spread": date(2026, 12, 23),
    "ccc_bb_stress_spread": date(2026, 12, 23),
    "chicago_fed_nfci": date(2026, 12, 18),
    "sofr_iorb_funding_spread": date(2026, 12, 24),
    "us_net_liquidity": date(2026, 12, 16),
    "cape_long_term_valuation": date(2026, 12, 1),
    "equity_risk_premium": date(2026, 12, 1),
    "geopolitical_event_shock": date(2026, 12, 21),
    "policy_regime_shock": date(2026, 12, 28),
    "oil_shock": date(2026, 12, 22),
    "realized_volatility_regime": date(2026, 12, 23),
    "cross_asset_correlation_spike": date(2026, 12, 18),
    "market_breadth": date(2026, 12, 24),
    "sp500_forward_pe_percentile": date(2026, 12, 24),
    "cftc_equity_positioning": date(2026, 12, 21),
    "put_call_ratio": date(2026, 12, 24),
    "aaii_bull_bear_spread": date(2026, 12, 23),
}

CORE_MARKET = {"sp500_trend", "nasdaq_trend", "vix", "realized_volatility_regime"}
FAILED_AT = datetime(2026, 12, 29, 0, 38, tzinfo=timezone.utc)


def _config():
    path = Path(__file__).parents[1] / "risk29_engine" / "signals.yaml"
    return yaml.safe_load(path.read_text())


def _classify(signal_id: str, as_of: date, freshness_cfg: dict, *, legacy_hours: bool) -> str:
    if legacy_hours:
        hours = {
            "vix": (72, 120),
            "sp500_trend": (72, 120),
            "nasdaq_trend": (72, 120),
            "curve_2s10s": (96, 144),
            "hy_oas": (72, 120),
            "ig_oas": (72, 120),
            "real_yield_10y": (72, 120),
            "broad_dollar": (240, 336),
            "ofr_fsi": (96, 144),
            "gold_trend": (96, 144),
            "baa_treasury_spread": (96, 144),
            "ccc_bb_stress_spread": (72, 120),
            "sofr_iorb_funding_spread": (72, 120),
            "realized_volatility_regime": (72, 120),
            "cross_asset_correlation_spike": (240, 336),
            "market_breadth": (120, 264),
            "sp500_forward_pe_percentile": (72, 168),
            "put_call_ratio": (72, 168),
        }
        if signal_id in hours:
            freshness, _ = freshness_from_date(as_of, FAILED_AT, *hours[signal_id])
        else:
            freshness, _ = freshness_from_date(
                as_of,
                FAILED_AT,
                float(freshness_cfg.get("fresh_hours", 72)),
                float(freshness_cfg.get("delayed_hours", 120)),
            )
    else:
        freshness, _, _ = Risk29Engine._signal_freshness(as_of, FAILED_AT, freshness_cfg)
    if signal_id in CORE_MARKET:
        freshness, _ = market_freshness(as_of, FAILED_AT, freshness)
    # The failed publish saw EIA still awaiting the next WTI release, which
    # keeps the latest official oil print delayed even after the hour window.
    if signal_id == "oil_shock" and freshness == "stale":
        freshness = "delayed"
    return freshness


def test_christmas_2026_session_logic_restores_publishable_coverage():
    config = _config()
    old_usable = 0
    new_usable = 0
    recovered = []
    for signal in config["signals"]:
        signal_id = signal["id"]
        as_of = PUBLISHED_ASOF[signal_id]
        old = _classify(signal_id, as_of, signal["freshness"], legacy_hours=True)
        new = _classify(signal_id, as_of, signal["freshness"], legacy_hours=False)
        if old in {"fresh", "delayed"}:
            old_usable += 1
        if new in {"fresh", "delayed"}:
            new_usable += 1
        if old == "stale" and new in {"fresh", "delayed"}:
            recovered.append(signal_id)

    assert old_usable == 19
    assert new_usable == 27
    assert new_usable / 29 >= 0.70
    assert {"vix", "nasdaq_trend", "sofr_iorb_funding_spread", "baa_treasury_spread"} <= set(recovered)
