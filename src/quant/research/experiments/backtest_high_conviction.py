"""Backtest high-conviction 15-minute reference returns after modeled costs.

This is an offline research calculation. It reuses the in-memory threshold
model and verified historical holdout; it imports no simulation, PaperOrder,
broker, or execution code.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import numpy.typing as npt

from quant.research.experiments.analyze_15m_thresholds import (
    THRESHOLD_BPS,
    build_15m_samples,
    predict_holdout_returns,
)
from quant.research.experiments.train_60m_offline import DEFAULT_HDD_ROOT, split_samples
from quant.research.fusion_m1 import load_verified_hdd_bars


DHAN_FRICTION_BPS = 15.5
ESTIMATED_SLIPPAGE_BPS = 2.0
TOTAL_MODELED_COST_BPS = DHAN_FRICTION_BPS + ESTIMATED_SLIPPAGE_BPS


@dataclass(frozen=True, slots=True)
class HighConvictionBacktest:
    signals: int
    total_net_return_bps: float
    win_rate_percent: float | None
    average_net_trade_bps: float | None


def calculate_high_conviction_backtest(
    expected_return_bps: npt.NDArray[np.float64],
    actual_forward_return_bps: npt.NDArray[np.float64],
) -> HighConvictionBacktest:
    """Apply the strict threshold and modeled costs to verified reference returns."""
    if expected_return_bps.ndim != 1 or actual_forward_return_bps.ndim != 1:
        raise ValueError("prediction and outcome arrays must be one-dimensional")
    if len(expected_return_bps) != len(actual_forward_return_bps):
        raise ValueError("prediction and outcome arrays must be aligned")
    if not np.all(np.isfinite(expected_return_bps)) or not np.all(
        np.isfinite(actual_forward_return_bps)
    ):
        raise ValueError("prediction and outcome arrays must contain finite values")

    net_return_bps = actual_forward_return_bps[expected_return_bps > THRESHOLD_BPS]
    net_return_bps = net_return_bps - TOTAL_MODELED_COST_BPS
    if not len(net_return_bps):
        return HighConvictionBacktest(0, 0.0, None, None)
    return HighConvictionBacktest(
        signals=len(net_return_bps),
        total_net_return_bps=float(np.sum(net_return_bps)),
        win_rate_percent=float(np.mean(net_return_bps > 0.0) * 100.0),
        average_net_trade_bps=float(np.mean(net_return_bps)),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hdd-root", type=Path, default=DEFAULT_HDD_ROOT)
    args = parser.parse_args()
    try:
        bars, _universe, snapshot_root = load_verified_hdd_bars(
            args.hdd_root, include_holdout=True
        )
        train, holdout = split_samples(build_15m_samples(bars))
        expected, actual = predict_holdout_returns(train, holdout)
        result = calculate_high_conviction_backtest(expected, actual)
    except (OSError, ValueError) as error:
        print(f"High-conviction backtest failed: {error}")
        return 1

    print("High-conviction 15-minute backtest · OFFLINE RESEARCH ONLY")
    print(f"Verified snapshot root: {snapshot_root}")
    print(f"Training samples: {len(train)}")
    print(f"High-conviction signals (predicted > {THRESHOLD_BPS:.1f} bps): {result.signals}")
    print(f"Modeled Dhan friction (bps): {DHAN_FRICTION_BPS:.1f}")
    print(f"Modeled slippage (bps): {ESTIMATED_SLIPPAGE_BPS:.1f}")
    print(f"Total modeled cost (bps): {TOTAL_MODELED_COST_BPS:.1f}")
    print(f"Total Net P&L (sum of net reference bps): {result.total_net_return_bps:.4f}")
    if result.win_rate_percent is None or result.average_net_trade_bps is None:
        print("Win Rate: N/A (no high-conviction signals)")
        print("Average Net Trade (bps): N/A (no high-conviction signals)")
    else:
        print(f"Win Rate: {result.win_rate_percent:.2f}%")
        print(f"Average Net Trade (bps): {result.average_net_trade_bps:.4f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
