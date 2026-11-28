"""Train and analyze an isolated causal 15-minute expected-return model.

This module is offline research only. It reads hash-verified historical bars,
trains in memory, and imports no simulation, PaperOrder, broker, or execution
code.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, time
from pathlib import Path

import numpy as np
import numpy.typing as npt
from sklearn.ensemble import HistGradientBoostingRegressor

from quant.acquisition.calendar import IST
from quant.research.experiments.train_60m_offline import (
    DEFAULT_HDD_ROOT,
    OfflineSample,
    split_samples,
)
from quant.research.fusion_m1 import load_verified_hdd_bars
from quant.research.m1_pipeline import (
    CORPORATE_ACTION_EX_DATES,
    SPECIAL_DR_DATES,
    calculate_features_single,
)

THRESHOLD_BPS = 15.5
HORIZON_MINUTES = 15
RegressionFit = tuple[
    HistGradientBoostingRegressor,
    npt.NDArray[np.float64],
    npt.NDArray[np.float64],
]


@dataclass(frozen=True, slots=True)
class ThresholdSummary:
    examples: int
    maximum_bps: float
    percentile_99_bps: float
    percentile_95_bps: float
    percentile_90_bps: float
    above_threshold: int
    actual_average_bps_above_threshold: float | None


def decision_minutes() -> tuple[int, ...]:
    """Use the original M1's 15-minute slots through 14:45 IST."""
    return tuple(range(10 * 60, 14 * 60 + 46, HORIZON_MINUTES))


def build_15m_samples(
    bars_by_symbol_date: dict[str, dict[str, dict[time, dict[str, float]]]],
) -> list[OfflineSample]:
    """Build causal M1 rows with a strictly forward 15-minute close return.

    Features are calculated by the frozen M1 extractor using information through
    ``T-1`` only. The label is ``close(T+14) / close(T-1) - 1``, matching the
    original 15-minute M1 reference-return convention.
    """
    samples: list[OfflineSample] = []
    for symbol, by_date in sorted(bars_by_symbol_date.items()):
        for date, day_bars in sorted(by_date.items()):
            if date in SPECIAL_DR_DATES or date in CORPORATE_ACTION_EX_DATES.get(
                symbol, set()
            ):
                continue
            for minute_of_day in decision_minutes():
                decision_time = time(minute_of_day // 60, minute_of_day % 60)
                decision = datetime.combine(
                    datetime.fromisoformat(date), decision_time, tzinfo=IST
                )
                features, abstention = calculate_features_single(
                    symbol, decision, day_bars
                )
                if features is None or abstention is not None:
                    continue
                reference = day_bars.get(
                    time((minute_of_day - 1) // 60, (minute_of_day - 1) % 60)
                )
                future = [
                    day_bars.get(
                        time(
                            (minute_of_day + offset) // 60,
                            (minute_of_day + offset) % 60,
                        )
                    )
                    for offset in range(HORIZON_MINUTES)
                ]
                if reference is None or any(bar is None for bar in future):
                    continue
                reference_close = float(reference["c"])
                forward_close = float(future[-1]["c"])
                if reference_close <= 0 or forward_close <= 0:
                    continue
                samples.append(
                    OfflineSample(
                        symbol=symbol,
                        date=date,
                        decision_time=decision_time.isoformat(),
                        features=features,
                        forward_return_bps=(forward_close / reference_close - 1.0)
                        * 10_000.0,
                    )
                )
    return samples


def fit_15m_regressor(
    train: list[OfflineSample],
) -> RegressionFit:
    """Fit the deterministic five-feature 15-minute regressor in memory."""
    x_train = np.asarray([sample.features for sample in train], dtype=np.float64)
    y_train = np.asarray(
        [sample.forward_return_bps for sample in train], dtype=np.float64
    )
    if x_train.ndim != 2 or x_train.shape[1] != 5 or not len(x_train):
        raise ValueError("non-empty five-feature training samples are required")
    mean = np.mean(x_train, axis=0)
    scale = np.std(x_train, axis=0)
    scale = np.where(scale == 0.0, 1.0, scale)
    regressor = HistGradientBoostingRegressor(
        max_iter=200, max_depth=3, random_state=15
    )
    regressor.fit((x_train - mean) / scale, y_train)
    return regressor, mean, scale


def predict_holdout_returns(
    train: list[OfflineSample], holdout: list[OfflineSample]
) -> tuple[npt.NDArray[np.float64], npt.NDArray[np.float64]]:
    """Fit the in-memory regressor and predict the temporal holdout."""
    x_holdout = np.asarray([sample.features for sample in holdout], dtype=np.float64)
    actual = np.asarray(
        [sample.forward_return_bps for sample in holdout], dtype=np.float64
    )
    if x_holdout.ndim != 2 or x_holdout.shape[1] != 5 or not len(x_holdout):
        raise ValueError("non-empty five-feature holdout samples are required")
    regressor, mean, scale = fit_15m_regressor(train)
    predicted = np.asarray(
        regressor.predict((x_holdout - mean) / scale), dtype=np.float64
    )
    return predicted, actual


def summarize_predictions(
    expected_return_bps: npt.NDArray[np.float64],
    actual_forward_return_bps: npt.NDArray[np.float64],
) -> ThresholdSummary:
    """Return distribution and realized-reference metrics with a strict threshold."""
    if expected_return_bps.ndim != 1 or actual_forward_return_bps.ndim != 1:
        raise ValueError("prediction and outcome arrays must be one-dimensional")
    if len(expected_return_bps) == 0 or len(expected_return_bps) != len(
        actual_forward_return_bps
    ):
        raise ValueError("prediction and outcome arrays must be non-empty and aligned")
    if not np.all(np.isfinite(expected_return_bps)) or not np.all(
        np.isfinite(actual_forward_return_bps)
    ):
        raise ValueError("prediction and outcome arrays must contain finite values")

    selected = expected_return_bps > THRESHOLD_BPS
    selected_actual = actual_forward_return_bps[selected]
    return ThresholdSummary(
        examples=len(expected_return_bps),
        maximum_bps=float(np.max(expected_return_bps)),
        percentile_99_bps=float(np.percentile(expected_return_bps, 99)),
        percentile_95_bps=float(np.percentile(expected_return_bps, 95)),
        percentile_90_bps=float(np.percentile(expected_return_bps, 90)),
        above_threshold=int(np.count_nonzero(selected)),
        actual_average_bps_above_threshold=(
            float(np.mean(selected_actual)) if len(selected_actual) else None
        ),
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
        summary = summarize_predictions(expected, actual)
    except (OSError, ValueError) as error:
        print(f"15-minute threshold analysis failed: {error}")
        return 1

    print("15-minute expected-return threshold analysis · OFFLINE RESEARCH ONLY")
    print(f"Verified snapshot root: {snapshot_root}")
    print(f"Training samples: {len(train)}")
    print(f"Temporal holdout examples: {summary.examples}")
    print(f"Maximum predicted return (bps): {summary.maximum_bps:.4f}")
    print(f"99th percentile predicted return (bps): {summary.percentile_99_bps:.4f}")
    print(f"95th percentile predicted return (bps): {summary.percentile_95_bps:.4f}")
    print(f"90th percentile predicted return (bps): {summary.percentile_90_bps:.4f}")
    print(f"Predictions strictly > {THRESHOLD_BPS:.1f} bps: {summary.above_threshold}")
    if summary.actual_average_bps_above_threshold is None:
        print("Actual average forward return above threshold (bps): N/A (no signals)")
    else:
        print(
            "Actual average forward return above threshold (bps): "
            f"{summary.actual_average_bps_above_threshold:.4f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
