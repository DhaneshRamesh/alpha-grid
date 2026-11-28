"""Unit tests for the 60-minute triple-barrier offline benchmark."""

from datetime import time
from decimal import Decimal
import numpy as np
import pytest

from quant.research.experiments.benchmark_60m_triple_barrier import (
    BarrierSet,
    BenchmarkSample,
    TripleBarrierOutcome,
    calculate_session_safe_features,
    evaluate_triple_barrier,
    run_stage_simulation,
    TOTAL_FRICTION_FLOOR_BPS,
    TOTAL_FRICTION_REALISTIC_BPS,
    TOTAL_FRICTION_STRESS_BPS,
)


def _make_mock_bar(c: float, h: float | None = None, l: float | None = None, v: float = 1000.0) -> dict[str, float]:
    high = h if h is not None else c + 0.10
    low = l if l is not None else c - 0.10
    return {"o": c, "h": high, "l": low, "c": c, "v": v}


def test_evaluate_triple_barrier_pessimistic_tie_break() -> None:
    entry = 100.0
    future = [_make_mock_bar(100.0) for _ in range(60)]
    # Bar 5 experiences an extreme bar spanning both TP (+60 bps = 100.60) and SL (-30 bps = 99.70)
    future[5] = _make_mock_bar(100.0, h=100.80, l=99.50)

    outcome = evaluate_triple_barrier(future, entry, tp_bps=60.0, sl_bps=30.0)
    # MUST resolve to SL under pessimistic tie-break
    assert outcome.hit_type == "SL"
    assert outcome.exit_minute_offset == 5
    assert outcome.exit_price == pytest.approx(99.70)
    assert outcome.gross_return_bps == pytest.approx(-30.0)


def test_evaluate_triple_barrier_cost_tiers_separation() -> None:
    entry = 100.0
    future = [_make_mock_bar(100.0) for _ in range(60)]
    future[10] = _make_mock_bar(100.5, h=100.70, l=100.4)

    outcome = evaluate_triple_barrier(future, entry, tp_bps=60.0, sl_bps=30.0)
    assert outcome.hit_type == "TP"
    assert outcome.gross_return_bps == pytest.approx(60.0)

    # Statutory fees from Dhan formula should be ~10.8 bps
    assert 10.0 <= outcome.statutory_fees_bps <= 12.0

    # Verify three distinct friction tiers (15.5, 20.5, 30.5 bps total cost)
    assert outcome.net_floor_bps == pytest.approx(outcome.gross_return_bps - TOTAL_FRICTION_FLOOR_BPS)
    assert outcome.net_realistic_bps == pytest.approx(outcome.gross_return_bps - TOTAL_FRICTION_REALISTIC_BPS)
    assert outcome.net_stress_bps == pytest.approx(outcome.gross_return_bps - TOTAL_FRICTION_STRESS_BPS)
    assert outcome.net_floor_bps > outcome.net_realistic_bps > outcome.net_stress_bps


def test_continuity_0945_to_1014_ist() -> None:
    day_bars = {}
    # Build complete session from 09:15 to 11:00
    for m in range(9 * 60 + 15, 11 * 60):
        t = time(m // 60, m % 60)
        day_bars[t] = _make_mock_bar(100.0 + (m - 555) * 0.01)

    # Test exact 09:45 IST boundary (30 completed bars)
    res_0945 = calculate_session_safe_features(day_bars, 9 * 60 + 45)
    assert res_0945 is not None
    base_0945, exp_0945, rv_0945, vol_0945 = res_0945
    assert len(base_0945) == 5
    assert len(exp_0945) == 9
    assert np.all(np.isfinite(base_0945))
    assert np.all(np.isfinite(exp_0945))

    # Test 10:00 IST boundary (45 completed bars)
    res_1000 = calculate_session_safe_features(day_bars, 10 * 60 + 0)
    assert res_1000 is not None
    base_1000, exp_1000, _, _ = res_1000
    assert len(base_1000) == 5
    assert len(exp_1000) == 9

    # Test 10:15 IST boundary (60 completed bars)
    res_1015 = calculate_session_safe_features(day_bars, 10 * 60 + 15)
    assert res_1015 is not None
    base_1015, exp_1015, _, _ = res_1015
    assert len(base_1015) == 5
    assert len(exp_1015) == 9


def test_run_stage_simulation_multi_tier_reporting() -> None:
    dummy_outcome = TripleBarrierOutcome(
        hit_type="TP",
        exit_minute_offset=10,
        exit_price=100.60,
        gross_return_bps=60.0,
        statutory_fees_bps=10.82,
        net_floor_bps=44.5,      # 60 - 15.5
        net_realistic_bps=39.5,  # 60 - 20.5
        net_stress_bps=29.5,     # 60 - 30.5
    )
    dummy_sample = BenchmarkSample(
        symbol="RELIANCE",
        date="2025-06-02",
        decision_time="09:45",
        entry_price=100.0,
        base_features=(0.0,) * 5,
        expanded_features=(0.0,) * 9,
        rv_15m_bps=25.0,
        rel_vol_15m=2.0,
        is_lunchtime=False,
        barriers={"Fixed +60/-30 bps": dummy_outcome},
    )

    res = run_stage_simulation(
        [dummy_sample], np.array([0.90]), "Fixed +60/-30 bps", "Stage A", prob_threshold=0.50
    )
    assert res.trade_count == 1
    assert res.win_rate_pct == 100.0
    assert res.gross_expectancy_bps == pytest.approx(60.0)
    assert res.statutory_fees_bps == pytest.approx(10.82)
    assert res.net_floor_bps == pytest.approx(44.5)
    assert res.net_realistic_bps == pytest.approx(39.5)
    assert res.net_stress_bps == pytest.approx(29.5)
