"""Unit tests for the offline 15-minute threshold analysis."""

from datetime import time

import numpy as np
import pytest

from quant.research.experiments.analyze_15m_thresholds import (
    build_15m_samples,
    predict_holdout_returns,
    summarize_predictions,
)
from quant.research.experiments.train_60m_offline import OfflineSample


def test_summary_uses_a_strict_15_point_5_bps_cutoff() -> None:
    summary = summarize_predictions(
        np.asarray([10.0, 15.5, 15.5001, 20.0, 30.0]),
        np.asarray([-1.0, 1.0, 2.0, 4.0, 6.0]),
    )

    assert summary.examples == 5
    assert summary.maximum_bps == 30.0
    assert summary.above_threshold == 3
    assert summary.actual_average_bps_above_threshold == pytest.approx(4.0)
    assert summary.percentile_90_bps == pytest.approx(26.0)


def test_summary_reports_no_realized_mean_when_no_prediction_clears_threshold() -> None:
    summary = summarize_predictions(
        np.asarray([-2.0, 0.0, 15.5]), np.asarray([-3.0, 2.0, 5.0])
    )

    assert summary.above_threshold == 0
    assert summary.actual_average_bps_above_threshold is None


def test_summary_rejects_misaligned_arrays() -> None:
    with pytest.raises(ValueError, match="aligned"):
        summarize_predictions(np.asarray([1.0]), np.asarray([1.0, 2.0]))


def _day_bars() -> dict[time, dict[str, float]]:
    bars = {}
    for minute in range(375):
        clock = time((9 * 60 + 15 + minute) // 60, (9 * 60 + 15 + minute) % 60)
        price = 100.0 + minute * 0.01
        bars[clock] = {
            "o": price,
            "h": price + 0.02,
            "l": price - 0.02,
            "c": price,
            "v": 1_000.0,
        }
    return bars


def test_15m_target_uses_t_minus_1_close_and_t_plus_14_close() -> None:
    bars = _day_bars()
    bars[time(10, 14)]["c"] = 100.0
    bars[time(10, 29)]["c"] = 101.0
    samples = build_15m_samples({"RELIANCE": {"2024-01-02": bars}})
    target = next(sample for sample in samples if sample.decision_time == "10:15:00")

    assert target.forward_return_bps == pytest.approx(100.0)
    assert len(target.features) == 5


def test_future_target_change_does_not_change_causal_features() -> None:
    original = _day_bars()
    changed = _day_bars()
    changed[time(10, 29)]["c"] = 200.0
    first = next(
        sample
        for sample in build_15m_samples({"RELIANCE": {"2024-01-02": original}})
        if sample.decision_time == "10:15:00"
    )
    second = next(
        sample
        for sample in build_15m_samples({"RELIANCE": {"2024-01-02": changed}})
        if sample.decision_time == "10:15:00"
    )

    assert first.features == second.features
    assert first.forward_return_bps != second.forward_return_bps


def test_in_memory_regression_predicts_the_temporal_holdout() -> None:
    def sample(index: int, date: str) -> OfflineSample:
        return OfflineSample(
            symbol="RELIANCE",
            date=date,
            decision_time="10:00:00",
            features=(float(index), 1.0, 1.0, 2.0, 0.1),
            forward_return_bps=40.0 if index % 2 else -40.0,
        )

    predicted, actual = predict_holdout_returns(
        [sample(index, "2024-01-02") for index in range(30)],
        [sample(index, "2026-01-02") for index in range(30, 40)],
    )

    assert predicted.shape == actual.shape == (10,)
    assert np.all(np.isfinite(predicted))
