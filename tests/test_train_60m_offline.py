from __future__ import annotations

from datetime import time

import pytest

from quant.research.experiments.train_60m_offline import (
    OfflineSample,
    build_60m_samples,
    calculate_long_horizon_features,
    train_and_evaluate,
)


def _day_bars() -> dict[time, dict[str, float]]:
    bars = {}
    for minute in range(375):
        clock = time((9 * 60 + 15 + minute) // 60, (9 * 60 + 15 + minute) % 60)
        price = 100.0 + minute * 0.01
        bars[clock] = {"o": price, "h": price + 0.02, "l": price - 0.02, "c": price, "v": 1_000.0}
    return bars


def test_60m_target_uses_first_future_open_and_fourth_block_close() -> None:
    bars = _day_bars()
    bars[time(13, 15)]["o"] = 100.0
    bars[time(14, 14)]["c"] = 101.0
    samples = build_60m_samples({"RELIANCE": {"2024-01-02": bars}})
    target = next(sample for sample in samples if sample.decision_time == "13:15:00")

    assert target.forward_return_bps == pytest.approx(100.0)
    assert len(target.features) == 10


def test_future_target_changes_do_not_change_causal_features() -> None:
    original = _day_bars()
    changed = _day_bars()
    changed[time(14, 14)]["c"] = 200.0
    first = next(
        sample
        for sample in build_60m_samples({"RELIANCE": {"2024-01-02": original}})
        if sample.decision_time == "13:15:00"
    )
    second = next(
        sample
        for sample in build_60m_samples({"RELIANCE": {"2024-01-02": changed}})
        if sample.decision_time == "13:15:00"
    )

    assert first.features == second.features
    assert first.forward_return_bps != second.forward_return_bps


def test_training_reports_holdout_mse_brier_and_expected_return() -> None:
    def sample(index: int, date: str) -> OfflineSample:
        target = 40.0 if index % 2 else -40.0
        return OfflineSample(
            symbol="RELIANCE",
            date=date,
            decision_time="10:00:00",
            features=(float(index), 1.0, 1.0, 2.0, 0.1, 3.0, 4.0, 1.0, 1.0, 5.0),
            forward_return_bps=target,
        )

    report = train_and_evaluate(
        [sample(index, "2024-01-02") for index in range(20)],
        [sample(index, "2026-01-02") for index in range(20, 30)],
    )

    assert report["training_samples"] == 20
    assert report["holdout_samples"] == 10
    assert report["mse_bps_squared"] >= 0
    assert 0 <= report["brier_score_favorable_direction"] <= 1
