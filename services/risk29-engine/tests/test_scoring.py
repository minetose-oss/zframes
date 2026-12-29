from datetime import date, datetime, timedelta, timezone

from risk29_engine.market_calendar import sessions_behind
from risk29_engine.scoring import (
    SeriesPoint,
    average_pairwise_correlation_series,
    core_inflation_momentum_features,
    equity_trend_score,
    sahm_labor_deterioration_features,
    freshness_from_date,
    freshness_from_sessions,
    hold_until_scheduled_release,
    level_change_features,
    net_liquidity_series,
    oil_shock_features,
    piecewise,
    realized_volatility_regime_features,
    rolling_zscore_features,
    spread_series,
    state_from_score,
)


def test_piecewise_interpolates_and_clamps():
    knots = [[0, 10], [10, 50], [20, 100]]
    assert piecewise(-1, knots) == 10
    assert piecewise(5, knots) == 30
    assert piecewise(25, knots) == 100


def test_state_boundaries_are_versioned_engine_rules():
    assert state_from_score(34.99) == "normal"
    assert state_from_score(35) == "watch"
    assert state_from_score(55) == "warning"
    assert state_from_score(75) == "alert"
    assert state_from_score(None) == "unavailable"


def test_equity_trend_penalizes_price_below_long_moving_averages():
    points = [SeriesPoint(date(2026, 1, 1), 100 + i * 0.1) for i in range(200)]
    calm = equity_trend_score(points)
    sold_off = points + [SeriesPoint(date(2026, 9, 1), 70)]
    stressed = equity_trend_score(sold_off[-200:])
    assert stressed > calm


def test_freshness_becomes_stale_after_configured_window():
    now = datetime(2026, 9, 16, 12, tzinfo=timezone.utc)
    fresh, _ = freshness_from_date(date(2026, 9, 15), now, 72, 120)
    stale, _ = freshness_from_date(date(2026, 9, 1), now, 72, 120)
    assert fresh == "fresh"
    assert stale == "stale"


def test_christmas_2026_hour_freshness_marks_recent_closes_stale():
    now = datetime(2026, 12, 29, 0, 38, tzinfo=timezone.utc)
    vix, _ = freshness_from_date(date(2026, 12, 24), now, 72, 120)
    baa, _ = freshness_from_date(date(2026, 12, 23), now, 96, 144)
    assert vix == "stale"
    assert baa == "stale"


def test_christmas_2026_session_freshness_keeps_holiday_closes_usable():
    now = datetime(2026, 12, 29, 0, 38, tzinfo=timezone.utc)
    vix_lag = sessions_behind(date(2026, 12, 24), now)
    baa_lag = sessions_behind(date(2026, 12, 23), now)
    vix, _ = freshness_from_sessions(date(2026, 12, 24), now, 2, 4, vix_lag)
    baa, _ = freshness_from_sessions(date(2026, 12, 23), now, 3, 5, baa_lag)
    assert vix_lag == 1
    assert baa_lag == 2
    assert vix == "fresh"
    assert baa == "fresh"


def test_session_freshness_still_flags_a_series_several_sessions_old():
    now = datetime(2026, 12, 29, 0, 38, tzinfo=timezone.utc)
    lag = sessions_behind(date(2026, 12, 16), now)
    status, _ = freshness_from_sessions(date(2026, 12, 16), now, 2, 4, lag)
    assert lag >= 6
    assert status == "stale"



def test_core_inflation_momentum_uses_monthly_3m_annualized_and_12m_gap():
    points = []
    for i in range(18):
        month_index = (2025 * 12 + 3) + i
        year, month_zero = divmod(month_index, 12)
        points.append(
            SeriesPoint(
                date(year, month_zero + 1, 1),
                300.0 * ((1.0025) ** i),
            )
        )

    current_3m, current_gap, previous_3m, previous_gap = (
        core_inflation_momentum_features(points)
    )

    assert 2.9 < current_3m < 3.2
    assert abs(current_gap) < 0.2
    assert previous_3m is not None
    assert previous_gap is not None



def test_sahm_labor_deterioration_tracks_level_and_three_month_change():
    points = [
        SeriesPoint(date(2026, month, 1), value)
        for month, value in zip(
            range(1, 7),
            [0.10, 0.12, 0.14, 0.18, 0.24, 0.31],
        )
    ]

    current, change_3m, previous, previous_change_3m = (
        sahm_labor_deterioration_features(points)
    )

    assert current == 0.31
    assert round(change_3m or 0, 2) == 0.17
    assert previous == 0.24
    assert round(previous_change_3m or 0, 2) == 0.12



def test_level_change_features_tracks_spread_widening():
    points = [
        SeriesPoint(date(2026, 1, 1), 1.5 + i * 0.01)
        for i in range(70)
    ]

    current, change, previous, previous_change = level_change_features(points, 63)

    assert current > 2.0
    assert change > 0.6
    assert previous is not None
    assert previous_change is not None



def test_spread_series_aligns_matching_dates_only():
    left = [
        SeriesPoint(date(2026, 1, 1), 8.0),
        SeriesPoint(date(2026, 1, 2), 8.4),
        SeriesPoint(date(2026, 1, 3), 8.7),
    ]
    right = [
        SeriesPoint(date(2026, 1, 2), 2.0),
        SeriesPoint(date(2026, 1, 3), 2.1),
    ]

    spread = spread_series(left, right)

    assert [point.date for point in spread] == [date(2026, 1, 2), date(2026, 1, 3)]
    assert [round(point.value, 2) for point in spread] == [6.4, 6.6]


def test_rolling_zscore_features_flags_latest_spread_jump():
    start = date(2026, 1, 1)
    points = [
        SeriesPoint(start + timedelta(days=i), 0.01)
        for i in range(60)
    ]
    points.append(SeriesPoint(start + timedelta(days=60), 0.10))

    level, zscore, previous_level, previous_zscore = rolling_zscore_features(
        points,
        lookback=60,
        min_observations=60,
    )

    assert level == 0.10
    assert zscore > 5
    assert previous_level == 0.01
    assert previous_zscore == 0.0


def test_net_liquidity_series_aligns_units_and_missing_days():
    assets = [
        SeriesPoint(date(2026, 1, 7), 6_600_000.0),
        SeriesPoint(date(2026, 1, 14), 6_620_000.0),
    ]
    tga = [
        SeriesPoint(date(2026, 1, 7), 900_000.0),
        SeriesPoint(date(2026, 1, 14), 850_000.0),
    ]
    rrp = [
        SeriesPoint(date(2026, 1, 6), 5.0),
        SeriesPoint(date(2026, 1, 13), 4.0),
    ]

    combined = net_liquidity_series(assets, tga, rrp)

    assert [point.date for point in combined] == [
        date(2026, 1, 7),
        date(2026, 1, 14),
    ]
    assert combined[0].value == 5_695.0
    assert combined[1].value == 5_766.0


def test_scheduled_release_keeps_a_stale_print_delayed():
    freshness, reason = hold_until_scheduled_release(
        "stale",
        "AWAITING_RELEASE",
        date(2026, 12, 2),
        date(2026, 12, 1),
    )
    assert freshness == "delayed"
    assert reason is not None
    assert "2026-12-02" in reason


def test_release_day_still_waits_for_the_scheduled_print():
    freshness, reason = hold_until_scheduled_release(
        "stale",
        "RELEASE_DAY",
        date(2026, 12, 2),
        date(2026, 12, 2),
    )
    assert freshness == "delayed"
    assert reason is not None


def test_overdue_release_stays_stale():
    freshness, reason = hold_until_scheduled_release(
        "stale",
        "OVERDUE",
        date(2026, 12, 2),
        date(2026, 12, 3),
    )
    assert freshness == "stale"
    assert reason is None


def test_hold_does_not_change_a_fresh_print():
    freshness, reason = hold_until_scheduled_release(
        "fresh",
        "AWAITING_RELEASE",
        date(2026, 12, 2),
        date(2026, 12, 1),
    )
    assert freshness == "fresh"
    assert reason is None


def test_oil_shock_features_capture_momentum_and_volatility():
    start = date(2026, 1, 1)
    points = [
        SeriesPoint(start + timedelta(days=i), 70.0 + i * 0.25 + (i % 3) * 0.4)
        for i in range(90)
    ]

    momentum, volatility, previous_momentum, previous_volatility = oil_shock_features(
        points
    )

    assert momentum > 0
    assert volatility > 0
    assert previous_momentum is not None
    assert previous_volatility is not None


def test_realized_volatility_regime_features_detect_volatility_acceleration():
    start = date(2025, 1, 1)
    points = []
    value = 5000.0
    for i in range(340):
        amplitude = 0.001 if i < 300 else 0.02
        signed = amplitude if i % 2 == 0 else -amplitude
        value *= 1.0 + signed
        points.append(SeriesPoint(start + timedelta(days=i), value))

    (
        rv20,
        rv60,
        ratio,
        percentile,
        previous_rv20,
        _previous_rv60,
        previous_ratio,
        previous_percentile,
    ) = realized_volatility_regime_features(points)

    assert rv20 > rv60
    assert ratio > 1.0
    assert percentile > 50
    assert previous_rv20 is not None
    assert previous_ratio is not None
    assert previous_percentile is not None


def test_average_pairwise_correlation_series_builds_common_window():
    start = date(2026, 1, 1)
    series = []
    for multiplier, phase in [(1.0, 0), (1.3, 1), (0.8, 2), (1.6, 3)]:
        value = 100.0 * multiplier
        points = []
        for i in range(120):
            move = 0.004 * (((i + phase) % 7) - 3)
            value *= 1.0 + move
            points.append(SeriesPoint(start + timedelta(days=i), value))
        series.append(points)

    correlation = average_pairwise_correlation_series(series, window=20)

    assert len(correlation) > 60
    assert 0.0 <= correlation[-1].value <= 1.0
