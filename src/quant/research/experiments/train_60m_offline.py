"""Train and evaluate an isolated causal M1-style 60-minute return experiment.

This module is research-only: it reads verified historical bars, trains in
memory, prints holdout metrics, and has no broker, simulator, or order imports.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, time
from pathlib import Path

import numpy as np
from sklearn.ensemble import HistGradientBoostingClassifier, HistGradientBoostingRegressor

from quant.acquisition.calendar import IST
from quant.research.fusion_m1 import load_verified_hdd_bars
from quant.research.m1_pipeline import (
    CALIBRATION_END_DATE,
    CORPORATE_ACTION_EX_DATES,
    SPECIAL_DR_DATES,
    TEST_HOLDOUT_START_DATE,
    TRAIN_END_DATE,
    TRAIN_START_DATE,
    calculate_features_single,
)


EXPERIMENT_ID = "m1-60m-long-horizon-offline-v2"
HORIZON_MINUTES = 60
DECISION_STEP_MINUTES = 15
DEFAULT_HDD_ROOT = Path("/Volumes/Danny's HDD/AlphaGrid-Plain")
FEATURE_NAMES = (
    "past_5m_return_bps",
    "breakout_distance_bps",
    "relative_volume_15m",
    "realized_volatility_15m_bps",
    "normalized_time_of_day",
    "trailing_momentum_1h_bps",
    "trailing_momentum_4h_bps",
    "relative_volume_1h",
    "relative_volume_4h",
    "distance_from_daily_vwap_bps",
)


@dataclass(frozen=True, slots=True)
class OfflineSample:
    symbol: str
    date: str
    decision_time: str
    features: tuple[float, ...]
    forward_return_bps: float


def decision_minutes() -> tuple[int, ...]:
    """Return 15-minute decision slots whose fourth future block ends by 15:14."""
    return tuple(range(10 * 60, 14 * 60 + 16, DECISION_STEP_MINUTES))


def _completed_15m_blocks(
    day_bars: dict[time, dict[str, float]], minute_of_day: int
) -> list[dict[str, float]] | None:
    """Return complete session blocks ending before the decision at T."""
    session_start = 9 * 60 + 15
    blocks: list[dict[str, float]] = []
    for start in range(session_start, minute_of_day, DECISION_STEP_MINUTES):
        minutes = [
            day_bars.get(time((start + offset) // 60, (start + offset) % 60))
            for offset in range(DECISION_STEP_MINUTES)
        ]
        if any(bar is None for bar in minutes):
            return None
        first, last = minutes[0], minutes[-1]
        if first["o"] <= 0:
            return None
        volume = sum(float(bar["v"]) for bar in minutes)
        blocks.append(
            {
                "return": float(last["c"] / first["o"] - 1.0),
                "volume": volume,
            }
        )
    return blocks


def calculate_long_horizon_features(
    symbol: str, decision: datetime, day_bars: dict[time, dict[str, float]]
) -> tuple[float, ...] | None:
    """Append trailing 15-minute-block and VWAP features without crossing T-1."""
    base, abstention = calculate_features_single(symbol, decision, day_bars)
    if base is None or abstention is not None:
        return None
    minute_of_day = decision.hour * 60 + decision.minute
    blocks = _completed_15m_blocks(day_bars, minute_of_day)
    if blocks is None or len(blocks) < 16:
        return None
    one_hour, four_hours = blocks[-4:], blocks[-16:]
    one_hour_momentum = sum(block["return"] for block in one_hour) * 10_000.0
    four_hour_momentum = sum(block["return"] for block in four_hours) * 10_000.0
    mean_1h_volume = sum(block["volume"] for block in one_hour) / len(one_hour)
    mean_4h_volume = sum(block["volume"] for block in four_hours) / len(four_hours)
    session_mean_volume = sum(block["volume"] for block in blocks) / len(blocks)
    if mean_4h_volume <= 0 or session_mean_volume <= 0:
        return None

    session_start = 9 * 60 + 15
    completed_minutes = [
        day_bars.get(time(minute // 60, minute % 60))
        for minute in range(session_start, minute_of_day)
    ]
    if any(bar is None for bar in completed_minutes):
        return None
    total_volume = sum(float(bar["v"]) for bar in completed_minutes)
    if total_volume <= 0:
        return None
    vwap = sum(
        ((float(bar["h"]) + float(bar["l"]) + float(bar["c"])) / 3.0) * float(bar["v"])
        for bar in completed_minutes
    ) / total_volume
    current_close = float(completed_minutes[-1]["c"])
    if vwap <= 0 or current_close <= 0:
        return None
    return (
        *base,
        one_hour_momentum,
        four_hour_momentum,
        mean_1h_volume / mean_4h_volume,
        mean_4h_volume / session_mean_volume,
        (current_close / vwap - 1.0) * 10_000.0,
    )


def build_60m_samples(
    bars_by_symbol_date: dict[str, dict[str, dict[time, dict[str, float]]]],
) -> list[OfflineSample]:
    """Build causal feature rows with a four-15-minute-bar forward target.

    At decision time T, features use completed data through T-1. The target is
    ``close(T+4) / open(T+1) - 1``: the open of the first post-decision
    15-minute block and the close of the fourth block, represented by minute
    bars at T and T+59 respectively.
    """
    samples: list[OfflineSample] = []
    for symbol, by_date in sorted(bars_by_symbol_date.items()):
        for date, day_bars in sorted(by_date.items()):
            if date in SPECIAL_DR_DATES or date in CORPORATE_ACTION_EX_DATES.get(symbol, set()):
                continue
            for minute_of_day in decision_minutes():
                decision_time = time(minute_of_day // 60, minute_of_day % 60)
                decision = datetime.combine(datetime.fromisoformat(date), decision_time, tzinfo=IST)
                features = calculate_long_horizon_features(symbol, decision, day_bars)
                if features is None:
                    continue
                future = [
                    day_bars.get(time((minute_of_day + offset) // 60, (minute_of_day + offset) % 60))
                    for offset in range(HORIZON_MINUTES)
                ]
                if any(bar is None for bar in future):
                    continue
                entry_open = float(future[0]["o"])
                exit_close = float(future[-1]["c"])
                if entry_open <= 0 or exit_close <= 0:
                    continue
                samples.append(
                    OfflineSample(
                        symbol=symbol,
                        date=date,
                        decision_time=decision_time.isoformat(),
                        features=features,
                        forward_return_bps=(exit_close / entry_open - 1.0) * 10_000.0,
                    )
                )
    return samples


def split_samples(samples: list[OfflineSample]) -> tuple[list[OfflineSample], list[OfflineSample]]:
    """Use the frozen training window and a strictly later temporal holdout."""
    train = [sample for sample in samples if TRAIN_START_DATE <= sample.date <= TRAIN_END_DATE]
    holdout = [sample for sample in samples if sample.date >= TEST_HOLDOUT_START_DATE]
    if not train or not holdout:
        raise ValueError("training or temporal holdout sample is empty")
    return train, holdout


def train_and_evaluate(train: list[OfflineSample], holdout: list[OfflineSample]) -> dict[str, float | int]:
    """Train regression and directional-classification research heads in memory."""
    x_train = np.asarray([sample.features for sample in train], dtype=np.float64)
    y_train = np.asarray([sample.forward_return_bps for sample in train], dtype=np.float64)
    x_holdout = np.asarray([sample.features for sample in holdout], dtype=np.float64)
    y_holdout = np.asarray([sample.forward_return_bps for sample in holdout], dtype=np.float64)
    if len(np.unique(y_train > 0)) < 2:
        raise ValueError("training set has one directional class; Brier score is undefined")

    feature_mean = np.mean(x_train, axis=0)
    feature_scale = np.std(x_train, axis=0)
    feature_scale = np.where(feature_scale == 0.0, 1.0, feature_scale)
    x_train = (x_train - feature_mean) / feature_scale
    x_holdout = (x_holdout - feature_mean) / feature_scale
    regression = HistGradientBoostingRegressor(max_iter=200, max_depth=3, random_state=60)
    classifier = HistGradientBoostingClassifier(max_iter=200, max_depth=3, random_state=60)
    regression.fit(x_train, y_train)
    classifier.fit(x_train, y_train > 0)

    predicted_return = regression.predict(x_holdout)
    favorable_probability = classifier.predict_proba(x_holdout)[:, 1]
    favorable_outcome = (y_holdout > 0).astype(float)
    return {
        "training_samples": len(train),
        "holdout_samples": len(holdout),
        "mse_bps_squared": float(np.mean((predicted_return - y_holdout) ** 2)),
        "brier_score_favorable_direction": float(
            np.mean((favorable_probability - favorable_outcome) ** 2)
        ),
        "expected_average_return_bps": float(np.mean(predicted_return)),
        "holdout_average_return_bps": float(np.mean(y_holdout)),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the offline M1-style 60-minute experiment.")
    parser.add_argument("--hdd-root", type=Path, default=DEFAULT_HDD_ROOT)
    args = parser.parse_args()
    try:
        bars, _universe, snapshot_root = load_verified_hdd_bars(
            args.hdd_root, include_holdout=True
        )
        train, holdout = split_samples(build_60m_samples(bars))
        report = train_and_evaluate(train, holdout)
    except (OSError, ValueError) as error:
        print(f"Offline 60-minute experiment failed: {error}")
        return 1

    print(f"{EXPERIMENT_ID} · OFFLINE RESEARCH ONLY")
    print(f"Verified snapshot root: {snapshot_root}")
    print(f"Features ({len(FEATURE_NAMES)}): {', '.join(FEATURE_NAMES)}")
    print(f"Training samples: {report['training_samples']}")
    print(f"Temporal holdout samples: {report['holdout_samples']}")
    print(f"MSE (bps²): {report['mse_bps_squared']:.4f}")
    print(f"Brier score (positive 60m direction): {report['brier_score_favorable_direction']:.6f}")
    print(f"Expected average return (bps): {report['expected_average_return_bps']:.4f}")
    print(f"Holdout average return (bps): {report['holdout_average_return_bps']:.4f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
