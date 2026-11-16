# ruff: noqa: E501
"""Isolated software tests; fixtures are never market-research evidence."""

from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytest

from quant.acquisition.calendar import IST
from quant.research.fusion_m1 import (
    FUSION_MODEL_VERSION,
    QUANTILES,
    SEQUENCE_MINUTES,
    FusionExample,
    FusionM1,
    SequenceScaler,
    _causal_sequence,
    _development_manifest_row,
    brier_score,
    build_examples,
    choose_one_per_session,
    fit_fusion_quantiles,
    fuse_quantiles,
    probability_above,
    reference_economics,
    train_fusion,
    train_temporal_quantiles,
)


def _day(price: float) -> dict[time, dict[str, float]]:
    start = datetime(2024, 1, 2, 9, 15, tzinfo=IST)
    rows: dict[time, dict[str, float]] = {}
    for minute in range(375):
        moment = start + timedelta(minutes=minute)
        close = price + minute * 0.01
        rows[moment.time()] = {
            "o": close - 0.01,
            "h": close + 0.02,
            "l": close - 0.02,
            "c": close,
            "v": 1_000.0 + minute,
        }
    return rows


def test_sequence_is_past_only_and_has_fixed_shape() -> None:
    day = _day(100.0)
    first = _causal_sequence(day)
    assert first is not None
    assert first.shape == (SEQUENCE_MINUTES, 5)
    day[time(15, 0)]["c"] = 9_999.0
    second = _causal_sequence(day)
    assert second is not None
    np.testing.assert_array_equal(first, second)


def test_examples_use_next_observed_session_not_future_same_day() -> None:
    bars = {"FIXTURE": {"2024-01-02": _day(100.0), "2024-01-03": _day(101.0)}}
    examples = build_examples(bars, {"FIXTURE": "1"})
    assert len(examples) == 1
    assert examples[0].date == "2024-01-02"
    assert examples[0].exit_date == "2024-01-03"
    assert examples[0].forward_return_bps > 0.0


def test_crossing_holdout_source_is_excluded_before_raw_bytes_are_opened() -> None:
    development = {
        "key": "2885-1-2025-07-23-2025-10-21",
        "is_reserved_stock": False,
        "is_temporal_holdout": False,
    }
    crossing = {
        "key": "2885-1-2025-10-21-2026-01-19",
        "is_reserved_stock": False,
        "is_temporal_holdout": False,
    }
    reserved = {
        "key": "1234-1-2024-01-01-2024-04-01",
        "is_reserved_stock": True,
        "is_temporal_holdout": False,
    }
    assert _development_manifest_row(development)
    assert not _development_manifest_row(crossing)
    assert not _development_manifest_row(reserved)


def test_temporal_branch_is_cpu_deterministic_and_returns_three_quantiles() -> None:
    rng = np.random.default_rng(5)
    sequences = rng.normal(size=(16, SEQUENCE_MINUTES, 5)).astype(np.float64)
    outcome = sequences[:, -1, 0] * 3.0
    scaler = SequenceScaler.fit(sequences)
    first = train_temporal_quantiles(
        scaler.transform(sequences), outcome, seed=11, epochs=1
    )
    second = train_temporal_quantiles(
        scaler.transform(sequences), outcome, seed=11, epochs=1
    )
    import torch

    with torch.no_grad():
        first_pred = first(
            torch.tensor(scaler.transform(sequences), dtype=torch.float32)
        ).numpy()
        second_pred = second(
            torch.tensor(scaler.transform(sequences), dtype=torch.float32)
        ).numpy()
    assert first_pred.shape == (16, len(QUANTILES))
    np.testing.assert_allclose(first_pred, second_pred, rtol=0.0, atol=1e-6)


def test_late_fusion_fits_only_supplied_oof_predictions() -> None:
    outcome = np.array([-40.0, -20.0, 0.0, 20.0, 40.0, 60.0], dtype=np.float64)
    tabular = np.column_stack([outcome - 5.0, outcome, outcome + 5.0])
    temporal = np.column_stack([outcome - 10.0, outcome + 1.0, outcome + 10.0])
    models = fit_fusion_quantiles(tabular, temporal, outcome)
    fused = fuse_quantiles(models, tabular, temporal)
    assert fused.shape == (len(outcome), len(QUANTILES))
    assert np.all(fused[:, 0] <= fused[:, 1])
    assert np.all(fused[:, 1] <= fused[:, 2])
    assert brier_score(np.array([0, 1]), np.array([0.0, 1.0])) == 0.0
    assert np.all(
        (probability_above(fused, 0.0) >= 0.0) & (probability_above(fused, 0.0) <= 1.0)
    )


def test_selection_and_economics_never_claim_fills() -> None:
    bars = {"FIXTURE": {"2024-01-02": _day(100.0), "2024-01-03": _day(101.0)}}
    example = build_examples(bars, {"FIXTURE": "1"})[0]
    selected = choose_one_per_session(
        [example], np.array([[50.0, 60.0, 70.0]]), conditional=True
    )
    report = reference_economics(selected)
    assert report["economic_status"] == "REFERENCE_ONLY_UNVERIFIED_INTRADAY_PRICE_BASIS"
    assert report["trades"][0]["actual_fill"] is False
    assert "assumed_spread_inr" not in report["trades"][0]
    assert Decimal(report["net_reference_inr"]) != Decimal("0")


@pytest.mark.parametrize("version", [FUSION_MODEL_VERSION])
def test_version_is_immutable_identifier(version: str) -> None:
    assert version == "alpha-grid-fusion-m1-challenger-v4"


def test_saved_artifact_binds_snapshot_and_rejects_tampered_model(
    tmp_path: Path,
) -> None:
    start = datetime(2024, 1, 2)
    train = [
        FusionExample(
            symbol="FIXTURE",
            security_id="1",
            date=(start + timedelta(days=index)).date().isoformat(),
            exit_date=(start + timedelta(days=index + 1)).date().isoformat(),
            tabular=(float(index), 1.0, 2.0, 3.0, 4.0),
            sequence=np.full((SEQUENCE_MINUTES, 5), float(index), dtype=np.float64),
            entry_reference_inr=100.0,
            exit_reference_inr=100.0 + float((index % 7) - 3),
            forward_return_bps=float((index % 7) - 3) * 100.0,
        )
        for index in range(80)
    ]
    snapshot_root = "a" * 64
    model = train_fusion(train, snapshot_root)
    output = tmp_path / "artifact"
    model.save(output)
    loaded = FusionM1.load(output)
    assert loaded.metadata["dataset_snapshot_root_sha256"] == snapshot_root
    with (output / "fusion-m1.pt").open("ab") as handle:
        handle.write(b"tampered")
    with pytest.raises(ValueError, match="FUSION_MODEL_HASH_MISMATCH"):
        FusionM1.load(output)
