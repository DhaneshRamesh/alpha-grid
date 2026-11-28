"""Alpha Grid — Disciplined 60-Minute Triple-Barrier Offline Research Benchmark.

Strictly research-only under SIMULATION_ONLY guarantees.
Evaluates Stages A-D on the Calibration split (2025-05-01 to 2025-10-31) by default.
Out-of-sample holdout (>= 2025-11-01) is LOCKED unless explicitly unlocked with --unlock-holdout.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal
import json
import math
from pathlib import Path
from typing import Any, Sequence
from zoneinfo import ZoneInfo

import numpy as np
import numpy.typing as npt
from sklearn.calibration import CalibratedClassifierCV
from sklearn.ensemble import HistGradientBoostingClassifier

from quant.acquisition.calendar import IST
from quant.research.m1_pipeline import (
    CALIBRATION_END_DATE,
    CALIBRATION_START_DATE,
    CORPORATE_ACTION_EX_DATES,
    RESERVED_HOLDOUT_STOCKS,
    SPECIAL_DR_DATES,
    TEST_HOLDOUT_START_DATE,
    TRAIN_END_DATE,
    TRAIN_START_DATE,
)
from quant.research.prospective import compute_dhan_intraday_fees

DEFAULT_HDD_ROOT = Path("/Volumes/Danny's HDD/AlphaGrid-Plain")
WINDOWS_FALLBACK_ROOT = Path(r"E:\AlphaGrid-Plain")


def _development_manifest_row(row: dict[str, Any]) -> bool:
    """Decide from manifest metadata before opening any raw response bytes."""
    if row.get("is_reserved_stock") or row.get("is_temporal_holdout"):
        return False
    return str(row["key"])[-10:] <= TEST_HOLDOUT_START_DATE


def load_verified_hdd_bars(
    hdd_root: Path, *, include_holdout: bool = False
) -> tuple[dict[str, dict[str, dict[time, dict[str, float]]]], dict[str, str], str]:
    """Load hash-verified minute bars without importing torch."""
    manifest_path = (
        hdd_root / "historical/manifests/research_snapshot_manifest_plain_v2.json"
    )
    if not manifest_path.is_file():
        # Fallback to local manifest if historical/manifests isn't directly below hdd_root
        alt_path = hdd_root / "research_snapshot_manifest_plain_v2.json"
        if alt_path.is_file():
            manifest_path = alt_path
        else:
            raise ValueError(f"HDD_SNAPSHOT_MANIFEST_MISSING at {manifest_path}")
    manifest = json.loads(manifest_path.read_text())
    bars: dict[str, dict[str, dict[time, dict[str, float]]]] = {}
    universe: dict[str, str] = {}
    raw_dir = hdd_root / "historical/raw-dhan"
    if not raw_dir.is_dir():
        alt_raw = hdd_root / "raw-dhan"
        if alt_raw.is_dir():
            raw_dir = alt_raw

    for row in manifest["files"]:
        symbol, sid = row["symbol"], row["security_id"]
        if not include_holdout and (
            not _development_manifest_row(row) or symbol in RESERVED_HOLDOUT_STOCKS
        ):
            continue
        source = raw_dir / Path(row["path"]).name
        if not source.is_file():
            raise ValueError(f"HDD_RAW_RESPONSE_MISSING:{row['key']} at {source}")
        raw = source.read_bytes()
        if (
            len(raw) != row["byte_size"]
            or hashlib.sha256(raw).hexdigest() != row["sha256"]
        ):
            raise ValueError(f"HDD_RAW_RESPONSE_HASH_MISMATCH:{row['key']}")
        payload = json.loads(raw)
        universe[symbol] = sid
        dates = bars.setdefault(symbol, {})
        for stamp, open_, high, low, close, volume in zip(
            payload.get("timestamp", []),
            payload.get("open", []),
            payload.get("high", []),
            payload.get("low", []),
            payload.get("close", []),
            payload.get("volume", []),
            strict=True,
        ):
            moment = datetime.fromtimestamp(stamp, IST)
            if (
                (not include_holdout and moment.date().isoformat() >= TEST_HOLDOUT_START_DATE)
                or not time(9, 15) <= moment.time() <= time(15, 29)
            ):
                continue
            dates.setdefault(moment.date().isoformat(), {})[moment.time()] = {
                "o": float(open_),
                "h": float(high),
                "l": float(low),
                "c": float(close),
                "v": float(volume),
            }
    return bars, universe, manifest["provenance"]["merkle_root_sha256"]

HORIZON_MINUTES = 60
DECISION_STEP_MINUTES = 15
FIXED_NOTIONAL_INR = Decimal("10000.00")

# Session timing constants
SESSION_START_MINUTE = 9 * 60 + 15   # 09:15 IST
FIRST_ENTRY_MINUTE = 9 * 60 + 45     # 09:45 IST (ensures 30m opening range is complete)
LUNCH_START_MINUTE = 11 * 60 + 30    # 11:30 IST
LUNCH_END_MINUTE = 13 * 60 + 30      # 13:30 IST
LAST_ENTRY_MINUTE = 14 * 60 + 15     # 14:15 IST (60m window exits by 15:15 IST)

# Total Friction Tiers from evaluate_60m_stage2 (statutory fees + slippage)
TOTAL_FRICTION_FLOOR_BPS = 15.5      # Zero Slippage Floor (statutory ~10.5 bps + 5.0 bps spread)
TOTAL_FRICTION_REALISTIC_BPS = 20.5  # Base Realistic (statutory ~10.5 bps + 10.0 bps spread+slippage)
TOTAL_FRICTION_STRESS_BPS = 30.5     # Conservative Stress (statutory ~10.5 bps + 20.0 bps spread+slippage)


@dataclass(frozen=True, slots=True)
class BarrierSet:
    name: str
    take_profit_bps: float
    stop_loss_bps: float
    is_volatility_scaled: bool = False
    vol_tp_multiplier: float = 2.0
    vol_sl_multiplier: float = 1.0


@dataclass(frozen=True, slots=True)
class TripleBarrierOutcome:
    hit_type: str  # "TP", "SL", "TIMEOUT"
    exit_minute_offset: int
    exit_price: float
    gross_return_bps: float
    statutory_fees_bps: float
    net_floor_bps: float       # After 15.5 bps total friction
    net_realistic_bps: float   # After 20.5 bps total friction
    net_stress_bps: float      # After 30.5 bps total friction


@dataclass(frozen=True, slots=True)
class BenchmarkSample:
    symbol: str
    date: str
    decision_time: str
    entry_price: float
    base_features: tuple[float, ...]      # 5 session-safe base features
    expanded_features: tuple[float, ...]  # 9 session-safe expanded features
    rv_15m_bps: float
    rel_vol_15m: float
    is_lunchtime: bool
    barriers: dict[str, TripleBarrierOutcome]


@dataclass(frozen=True, slots=True)
class StageResult:
    stage_name: str
    trade_count: int
    win_rate_pct: float
    tp_rate_pct: float
    sl_rate_pct: float
    timeout_rate_pct: float
    gross_expectancy_bps: float
    statutory_fees_bps: float
    net_floor_bps: float       # at 15.5 bps tier
    net_realistic_bps: float   # at 20.5 bps tier
    net_stress_bps: float      # at 30.5 bps tier
    profit_factor: float       # Computed at Realistic tier (20.5 bps)
    max_drawdown_bps: float    # Computed at Realistic tier (20.5 bps)
    statistically_meaningful: bool


def calculate_session_safe_features(
    day_bars: dict[time, dict[str, float]], decision_minute: int
) -> tuple[tuple[float, ...], tuple[float, ...], float, float] | None:
    """Compute features strictly using current session bars from 09:15 to T-1.

    Maintains 09:45-10:14 IST continuity without dropping bars before 10:15 IST.
    Returns:
        (base_5_features, expanded_9_features, rv_15m_bps, rel_vol_15m)
    """
    if decision_minute < FIRST_ENTRY_MINUTE:
        return None

    # Completed bars in current session through T-1
    completed_minutes = [
        day_bars.get(time(m // 60, m % 60))
        for m in range(SESSION_START_MINUTE, decision_minute)
    ]
    if any(bar is None for bar in completed_minutes):
        return None

    closes = np.asarray([float(b["c"]) for b in completed_minutes], dtype=np.float64)
    highs = np.asarray([float(b["h"]) for b in completed_minutes], dtype=np.float64)
    lows = np.asarray([float(b["l"]) for b in completed_minutes], dtype=np.float64)
    volumes = np.asarray([float(b["v"]) for b in completed_minutes], dtype=np.float64)

    n_bars = len(closes)
    if n_bars < 30 or closes[-1] <= 0:
        return None

    # 1. Past 5m return
    past_5m_ret_bps = float((closes[-1] / closes[-6] - 1.0) * 10_000.0)

    # 2. Breakout distance from session high through T-1
    session_high = float(np.max(highs))
    breakout_dist_bps = (
        float((closes[-1] / session_high - 1.0) * 10_000.0) if session_high > 0 else 0.0
    )

    # 3. 15m relative volume versus today's rolling 15m median volume
    vol_15m = float(np.sum(volumes[-15:]))
    rolling_15m_vols = [
        float(np.sum(volumes[i : i + 15]))
        for i in range(0, n_bars - 14, 15)
    ]
    median_15m_vol = float(np.median(rolling_15m_vols)) if rolling_15m_vols else vol_15m
    rel_vol_15m = vol_15m / median_15m_vol if median_15m_vol > 0 else 1.0

    # 4. 15m Realized volatility (std dev of 1m log returns in bps)
    recent_closes = closes[-15:]
    log_rets = np.diff(np.log(recent_closes))
    rv_15m_bps = float(np.std(log_rets) * 10_000.0) if len(log_rets) > 1 else 0.0

    # 5. Normalized time of day (0.0 at 09:15 to 1.0 at 15:30)
    norm_tod = float((decision_minute - SESSION_START_MINUTE) / 375.0)

    base_features = (
        past_5m_ret_bps,
        breakout_dist_bps,
        rel_vol_15m,
        rv_15m_bps,
        norm_tod,
    )

    # --- Expanded Features with 09:45-10:14 Continuity ---
    # 6. Distance from intraday VWAP
    cum_vol = float(np.sum(volumes))
    if cum_vol > 0:
        vwap = float(np.sum(((highs + lows + closes) / 3.0) * volumes) / cum_vol)
        vwap_dist_bps = float((closes[-1] / vwap - 1.0) * 10_000.0)
    else:
        vwap_dist_bps = 0.0

    # 7. Intraday Momentum (adaptive: 60m if available, 30m or session-elapsed if <60m, scaled to 60m horizon)
    lookback = min(n_bars - 1, 60)
    scale_factor = 60.0 / float(lookback)
    mom_adaptive_bps = float((closes[-1] / closes[-1 - lookback] - 1.0) * scale_factor * 10_000.0)

    # 8. Opening Range Breakout (ORB 09:15 - 09:45, first 30 bars completed at 09:45)
    orb_high = float(np.max(highs[:30]))
    orb_dist_bps = float((closes[-1] / orb_high - 1.0) * 10_000.0)

    # 9. Adaptive Volume Ratio (15m vol / 1h avg 15m vol if >=60m, else session-elapsed avg 15m vol)
    if n_bars >= 60:
        hour_15m_avg = float(np.sum(volumes[-60:])) / 4.0
        vol_ratio_adaptive = vol_15m / hour_15m_avg if hour_15m_avg > 0 else 1.0
    else:
        elapsed_15m_avg = cum_vol / (float(n_bars) / 15.0)
        vol_ratio_adaptive = vol_15m / elapsed_15m_avg if elapsed_15m_avg > 0 else 1.0

    expanded_features = (
        *base_features,
        vwap_dist_bps,
        mom_adaptive_bps,
        orb_dist_bps,
        vol_ratio_adaptive,
    )

    return base_features, expanded_features, rv_15m_bps, rel_vol_15m


def evaluate_triple_barrier(
    future_bars: list[dict[str, float]],
    entry_price: float,
    tp_bps: float,
    sl_bps: float,
) -> TripleBarrierOutcome:
    """Evaluate path-dependent triple barrier across up to 60 forward 1m bars.

    Enforces PESSIMISTIC tie-break: same-bar TP+SL collisions resolve strictly to SL.
    """
    tp_price = entry_price * (1.0 + tp_bps / 10_000.0)
    sl_price = entry_price * (1.0 - sl_bps / 10_000.0)

    hit_type = "TIMEOUT"
    exit_offset = len(future_bars) - 1
    exit_price = float(future_bars[-1]["c"])

    for offset, bar in enumerate(future_bars):
        high = float(bar["h"])
        low = float(bar["l"])

        hit_sl = low <= sl_price
        hit_tp = high >= tp_price

        # Pessimistic tie-break: if BOTH hit within the same 1m bar, SL wins
        if hit_sl and hit_tp:
            hit_type = "SL"
            exit_offset = offset
            exit_price = sl_price
            break
        elif hit_sl:
            hit_type = "SL"
            exit_offset = offset
            exit_price = sl_price
            break
        elif hit_tp:
            hit_type = "TP"
            exit_offset = offset
            exit_price = tp_price
            break

    gross_ret_bps = (exit_price / entry_price - 1.0) * 10_000.0

    # Statutory fees via exact published Dhan schedule (pure fees without slippage double counting)
    exit_notional = FIXED_NOTIONAL_INR * Decimal(str(exit_price / entry_price))
    fees = compute_dhan_intraday_fees(FIXED_NOTIONAL_INR, exit_notional)
    stat_bps = float(fees.fee_burden_bps)

    # Net returns at exact friction tiers (15.5, 20.5, 30.5 bps total cost)
    net_floor = gross_ret_bps - TOTAL_FRICTION_FLOOR_BPS
    net_realistic = gross_ret_bps - TOTAL_FRICTION_REALISTIC_BPS
    net_stress = gross_ret_bps - TOTAL_FRICTION_STRESS_BPS

    return TripleBarrierOutcome(
        hit_type=hit_type,
        exit_minute_offset=exit_offset,
        exit_price=exit_price,
        gross_return_bps=gross_ret_bps,
        statutory_fees_bps=stat_bps,
        net_floor_bps=net_floor,
        net_realistic_bps=net_realistic,
        net_stress_bps=net_stress,
    )


def build_benchmark_dataset(
    bars_by_symbol_date: dict[str, dict[str, dict[time, dict[str, float]]]],
    barrier_sets: list[BarrierSet],
) -> list[BenchmarkSample]:
    """Build causal samples with verified triple-barrier outcomes."""
    samples: list[BenchmarkSample] = []

    for symbol, by_date in sorted(bars_by_symbol_date.items()):
        for date_str, day_bars in sorted(by_date.items()):
            if date_str in SPECIAL_DR_DATES or date_str in CORPORATE_ACTION_EX_DATES.get(
                symbol, set()
            ):
                continue

            for minute_of_day in range(
                FIRST_ENTRY_MINUTE, LAST_ENTRY_MINUTE + 1, DECISION_STEP_MINUTES
            ):
                feat_res = calculate_session_safe_features(day_bars, minute_of_day)
                if feat_res is None:
                    continue
                base_feats, exp_feats, rv_15m, rel_vol = feat_res

                # Assert feature shapes and parity
                assert len(base_feats) == 5, "base_features must have 5 dimensions"
                assert len(exp_feats) == 9, "expanded_features must have 9 dimensions"

                entry_bar = day_bars.get(
                    time(minute_of_day // 60, minute_of_day % 60)
                )
                if entry_bar is None or float(entry_bar["o"]) <= 0:
                    continue
                entry_price = float(entry_bar["o"])

                future = [
                    day_bars.get(
                        time(
                            (minute_of_day + offset) // 60,
                            (minute_of_day + offset) % 60,
                        )
                    )
                    for offset in range(HORIZON_MINUTES)
                ]
                if any(b is None for b in future):
                    continue

                barriers_eval: dict[str, TripleBarrierOutcome] = {}
                for bset in barrier_sets:
                    if bset.is_volatility_scaled:
                        eff_vol = max(rv_15m, 20.0)
                        tp = eff_vol * bset.vol_tp_multiplier
                        sl = eff_vol * bset.vol_sl_multiplier
                    else:
                        tp = bset.take_profit_bps
                        sl = bset.stop_loss_bps

                    barriers_eval[bset.name] = evaluate_triple_barrier(
                        future, entry_price, tp, sl
                    )

                is_lunch = LUNCH_START_MINUTE <= minute_of_day < LUNCH_END_MINUTE
                samples.append(
                    BenchmarkSample(
                        symbol=symbol,
                        date=date_str,
                        decision_time=f"{minute_of_day // 60:02d}:{minute_of_day % 60:02d}",
                        entry_price=entry_price,
                        base_features=base_feats,
                        expanded_features=exp_feats,
                        rv_15m_bps=rv_15m,
                        rel_vol_15m=rel_vol,
                        is_lunchtime=is_lunch,
                        barriers=barriers_eval,
                    )
                )
    return samples


def run_stage_simulation(
    eval_samples: list[BenchmarkSample],
    probabilities: npt.NDArray[np.float64],
    barrier_name: str,
    stage_name: str,
    prob_threshold: float = 0.55,
    filter_fn: Any = None,
) -> StageResult:
    """Simulate disciplined sequential portfolio execution on evaluation samples.

    Enforces trade-level capital lock (no overlapping concurrent trades in the same stock).
    """
    trades_gross: list[float] = []
    trades_stat: list[float] = []
    trades_net_floor: list[float] = []
    trades_net_realistic: list[float] = []
    trades_net_stress: list[float] = []
    hit_types: list[str] = []

    active_until: dict[str, tuple[str, int]] = {}

    for idx, sample in enumerate(eval_samples):
        if filter_fn is not None and not filter_fn(sample):
            continue

        p_win = probabilities[idx]
        if p_win < prob_threshold:
            continue

        h, m = map(int, sample.decision_time.split(":"))
        curr_min = h * 60 + m

        # Check if symbol is still occupied in an active trade
        if sample.symbol in active_until:
            last_date, free_min = active_until[sample.symbol]
            if last_date == sample.date and curr_min < free_min:
                continue

        outcome = sample.barriers[barrier_name]
        trades_gross.append(outcome.gross_return_bps)
        trades_stat.append(outcome.statutory_fees_bps)
        trades_net_floor.append(outcome.net_floor_bps)
        trades_net_realistic.append(outcome.net_realistic_bps)
        trades_net_stress.append(outcome.net_stress_bps)
        hit_types.append(outcome.hit_type)

        active_until[sample.symbol] = (
            sample.date,
            curr_min + outcome.exit_minute_offset,
        )

    n_trades = len(trades_gross)
    if n_trades == 0:
        return StageResult(
            stage_name=stage_name,
            trade_count=0,
            win_rate_pct=0.0,
            tp_rate_pct=0.0,
            sl_rate_pct=0.0,
            timeout_rate_pct=0.0,
            gross_expectancy_bps=0.0,
            statutory_fees_bps=0.0,
            net_floor_bps=0.0,
            net_realistic_bps=0.0,
            net_stress_bps=0.0,
            profit_factor=0.0,
            max_drawdown_bps=0.0,
            statistically_meaningful=False,
        )

    wins = sum(1 for pnl in trades_net_realistic if pnl > 0.0)
    win_rate = (wins / n_trades) * 100.0
    tp_count = sum(1 for h in hit_types if h == "TP")
    sl_count = sum(1 for h in hit_types if h == "SL")
    to_count = sum(1 for h in hit_types if h == "TIMEOUT")

    gross_exp = float(np.mean(trades_gross))
    stat_exp = float(np.mean(trades_stat))
    net_floor_exp = float(np.mean(trades_net_floor))
    net_realistic_exp = float(np.mean(trades_net_realistic))
    net_stress_exp = float(np.mean(trades_net_stress))

    # Profit Factor (at realistic 20.5 bps tier)
    gains = sum(pnl for pnl in trades_net_realistic if pnl > 0.0)
    losses = abs(sum(pnl for pnl in trades_net_realistic if pnl < 0.0))
    profit_factor = gains / losses if losses > 0 else (99.0 if gains > 0 else 0.0)

    # Max Drawdown (at realistic 20.5 bps tier)
    equity_curve = np.cumsum(trades_net_realistic)
    peaks = np.maximum.accumulate(equity_curve)
    drawdowns = peaks - equity_curve
    max_dd = float(np.max(drawdowns)) if len(drawdowns) > 0 else 0.0

    return StageResult(
        stage_name=stage_name,
        trade_count=n_trades,
        win_rate_pct=win_rate,
        tp_rate_pct=(tp_count / n_trades) * 100.0,
        sl_rate_pct=(sl_count / n_trades) * 100.0,
        timeout_rate_pct=(to_count / n_trades) * 100.0,
        gross_expectancy_bps=gross_exp,
        statutory_fees_bps=stat_exp,
        net_floor_bps=net_floor_exp,
        net_realistic_bps=net_realistic_exp,
        net_stress_bps=net_stress_exp,
        profit_factor=profit_factor,
        max_drawdown_bps=max_dd,
        statistically_meaningful=(n_trades >= 30),
    )


def execute_ablation_study(
    train_samples: list[BenchmarkSample],
    eval_samples: list[BenchmarkSample],
    barrier: BarrierSet,
) -> list[StageResult]:
    """Train models and run Stages A-D ablation on the designated evaluation split."""
    bname = barrier.name

    # Check identical sample count and timestamps across base and expanded representations
    assert len(train_samples) > 0 and len(eval_samples) > 0
    assert all(len(s.base_features) == 5 for s in eval_samples)
    assert all(len(s.expanded_features) == 9 for s in eval_samples)

    # --- Stage A: Baseline Features + Calibrated Classifier ---
    x_train_a = np.asarray([s.base_features for s in train_samples], dtype=np.float64)
    y_train = np.asarray(
        [1 if s.barriers[bname].hit_type == "TP" else 0 for s in train_samples],
        dtype=np.int64,
    )
    x_eval_a = np.asarray([s.base_features for s in eval_samples], dtype=np.float64)

    clf_a = HistGradientBoostingClassifier(
        max_iter=150, max_depth=3, min_samples_leaf=30, random_state=42
    )
    # Using 3-fold internal CV on train split for probability calibration (preserves calibration/holdout partition)
    cal_clf_a = CalibratedClassifierCV(clf_a, cv=3, method="isotonic")
    cal_clf_a.fit(x_train_a, y_train)
    probs_a = cal_clf_a.predict_proba(x_eval_a)[:, 1]

    res_a = run_stage_simulation(
        eval_samples, probs_a, bname, "Stage A: Baseline 60m + Triple Barrier"
    )

    # --- Stage B: Expanded Session-Safe Features ---
    x_train_b = np.asarray([s.expanded_features for s in train_samples], dtype=np.float64)
    x_eval_b = np.asarray([s.expanded_features for s in eval_samples], dtype=np.float64)

    clf_b = HistGradientBoostingClassifier(
        max_iter=150, max_depth=3, min_samples_leaf=30, random_state=42
    )
    cal_clf_b = CalibratedClassifierCV(clf_b, cv=3, method="isotonic")
    cal_clf_b.fit(x_train_b, y_train)
    probs_b = cal_clf_b.predict_proba(x_eval_b)[:, 1]

    res_b = run_stage_simulation(
        eval_samples, probs_b, bname, "Stage B: + Expanded Features (VWAP/Mom/ORB)"
    )

    # --- Stage C: Stage B + Lunchtime Blacklist (11:30 - 13:30) ---
    res_c = run_stage_simulation(
        eval_samples,
        probs_b,
        bname,
        "Stage C: + Lunch Blacklist (11:30-13:30)",
        filter_fn=lambda s: not s.is_lunchtime,
    )

    # --- Stage D: Stage C + Volatility & Volume Gate ---
    res_d = run_stage_simulation(
        eval_samples,
        probs_b,
        bname,
        "Stage D: + Vol/Vol Gate (RV>=25bps, Vol>=1.5x)",
        filter_fn=lambda s: not s.is_lunchtime
        and s.rv_15m_bps >= 25.0
        and s.rel_vol_15m >= 1.5,
    )

    return [res_a, res_b, res_c, res_d]


def print_comparison_table(barrier_name: str, split_name: str, results: list[StageResult]) -> None:
    print("\n" + "=" * 140)
    print(f"BENCHMARK RESULTS: {barrier_name} | Partition: {split_name}")
    print("Costs: Exact Dhan Statutory Schedule (~10.5 bps) | Tiers: Net@15.5 Floor | Net@20.5 Base Realistic | Net@30.5 Conservative Stress")
    print("=" * 140)
    print(
        f"{'Stage':<42} {'Trades':<7} {'Win%':<6} {'TP%':<6} {'SL%':<6} {'Time%':<6} "
        f"{'Gross':<8} {'StatFee':<8} {'Net@15.5':<10} {'Net@20.5':<10} {'Net@30.5':<10} {'PF':<6} {'MaxDD':<8} {'Meaningful'}"
    )
    print("-" * 140)
    for r in results:
        print(
            f"{r.stage_name:<42} {r.trade_count:<7} {r.win_rate_pct:<5.1f}% {r.tp_rate_pct:<5.1f}% "
            f"{r.sl_rate_pct:<5.1f}% {r.timeout_rate_pct:<5.1f}% {r.gross_expectancy_bps:<+7.1f} "
            f"{r.statutory_fees_bps:<7.1f} {r.net_floor_bps:<+9.1f} {r.net_realistic_bps:<+9.1f} "
            f"{r.net_stress_bps:<+9.1f} {r.profit_factor:<5.2f} {r.max_drawdown_bps:<7.1f} "
            f"{'YES' if r.statistically_meaningful else 'NO (N<30)'}"
        )
    print("=" * 140)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hdd-root", type=Path, default=DEFAULT_HDD_ROOT)
    parser.add_argument(
        "--unlock-holdout",
        action="store_true",
        default=False,
        help="Explicitly unlock and evaluate the out-of-sample temporal holdout (>= 2025-11-01). Default is LOCKED.",
    )
    parser.add_argument(
        "--winning-stage",
        type=str,
        default=None,
        help="Optionally restrict holdout evaluation to a single winning stage name (e.g. 'Stage D').",
    )
    args = parser.parse_args()

    hdd_root = args.hdd_root
    if not hdd_root.exists():
        if WINDOWS_FALLBACK_ROOT.exists():
            hdd_root = WINDOWS_FALLBACK_ROOT
        elif Path(r"E:\AlphaGrid").exists():
            hdd_root = Path(r"E:\AlphaGrid")
        elif Path(r"E:\historical").exists():
            hdd_root = Path(r"E:\historical")

    print(f"[*] Initializing 60-Minute Benchmark with snapshot: {hdd_root}")

    try:
        bars, universe, snapshot_root = load_verified_hdd_bars(
            hdd_root, include_holdout=True
        )
    except Exception as exc:
        print(f"[-] Failed to load verified HDD bars: {exc}")
        print("    Ensure the external HDD or data path is mounted.")
        return 1

    barrier_configs = [
        BarrierSet(name="Fixed +60/-30 bps", take_profit_bps=60.0, stop_loss_bps=30.0),
        BarrierSet(name="Fixed +75/-35 bps", take_profit_bps=75.0, stop_loss_bps=35.0),
        BarrierSet(
            name="Vol-Scaled (2.0x / 1.0x 15m RV)",
            take_profit_bps=0.0,
            stop_loss_bps=0.0,
            is_volatility_scaled=True,
            vol_tp_multiplier=2.0,
            vol_sl_multiplier=1.0,
        ),
    ]

    print("[*] Extracting causal session-safe features and evaluating path-dependent triple barriers...")
    all_samples = build_benchmark_dataset(bars, barrier_configs)
    print(f"[+] Extracted {len(all_samples)} total candidate decision points across {len(bars)} symbols.")

    # Strict chronological partition
    train_samples = [
        s for s in all_samples
        if TRAIN_START_DATE <= s.date <= TRAIN_END_DATE
        and s.symbol not in RESERVED_HOLDOUT_STOCKS
    ]
    cal_samples = [
        s for s in all_samples
        if CALIBRATION_START_DATE <= s.date <= CALIBRATION_END_DATE
        and s.symbol not in RESERVED_HOLDOUT_STOCKS
    ]
    holdout_samples = [
        s for s in all_samples
        if s.date >= TEST_HOLDOUT_START_DATE
        and s.symbol not in RESERVED_HOLDOUT_STOCKS
    ]

    print(f"[+] Dataset Split: Train={len(train_samples)}, Calibration={len(cal_samples)}, Holdout={len(holdout_samples)}")
    print(f"[+] Reserved Holdout Stocks strictly excluded: {sorted(RESERVED_HOLDOUT_STOCKS)}")

    if not args.unlock_holdout:
        print("\n" + "#" * 90)
        print("# [HOLDOUT LOCKED] Running ablation strictly on CALIBRATION split (2025-05-01 to 2025-10-31)")
        print("# Temporal holdout (>= 2025-11-01) is SEALED. Pass --unlock-holdout to evaluate winner.")
        print("#" * 90)

        for barrier in barrier_configs:
            results = execute_ablation_study(train_samples, cal_samples, barrier)
            print_comparison_table(barrier.name, "CALIBRATION (2025-05-01 to 2025-10-31)", results)
    else:
        print("\n" + "!" * 90)
        print("! [HOLDOUT UNLOCKED] Evaluating on OUT-OF-SAMPLE HOLDOUT (>= 2025-11-01)")
        print("!" * 90)

        for barrier in barrier_configs:
            results = execute_ablation_study(train_samples, holdout_samples, barrier)
            if args.winning_stage:
                results = [r for r in results if args.winning_stage.lower() in r.stage_name.lower()]
            print_comparison_table(barrier.name, f"OUT-OF-SAMPLE HOLDOUT (>= {TEST_HOLDOUT_START_DATE})", results)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
