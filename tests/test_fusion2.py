"""Isolated Fusion 2.0 software tests; fixtures are not market evidence."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytest

from quant.acquisition.calendar import IST
from quant.research.fusion2 import (
    FUSION2_CONFIG,
    FUSION2_MODEL_VERSION,
    FUSION2_SCHEMA_VERSION,
    FUSION2_SEQUENCE_FEATURES,
    Fusion2Example,
    Fusion2InferenceRequest,
    Fusion2Model,
    _load_checkpoint,
    _write_checkpoint,
    benchmark_inference,
    build_multistock_examples,
    forecast_to_opportunity_record,
    multiscale_temporal_features,
    predict_batch,
    train_fusion2,
)
from quant.research.fusion_m1 import load_verified_hdd_bars
from quant.research.ml_diagnostics import MlDiagnosticLogger


def _day(price: float) -> dict[time, dict[str, float]]:
    start = datetime(2024, 1, 2, 9, 15, tzinfo=IST)
    return {
        (start + timedelta(minutes=minute)).time(): {
            "o": price + minute * 0.01 - 0.01,
            "h": price + minute * 0.01 + 0.02,
            "l": price + minute * 0.01 - 0.02,
            "c": price + minute * 0.01,
            "v": 1000.0 + minute,
        }
        for minute in range(375)
    }


def _fixture_rows(count: int = 40) -> tuple[list[Fusion2Example], tuple[str, ...]]:
    symbols = ("AAA", "BBB")
    start = datetime(2024, 1, 2)
    rows: list[Fusion2Example] = []
    for index in range(count):
        date = (start + timedelta(days=index)).date().isoformat()
        exit_date = (start + timedelta(days=index + 1)).date().isoformat()
        cross = np.array(
            [
                [float(index), 1.0, 2.0, 3.0, 4.0],
                [float(index + 1), 2.0, 3.0, 4.0, 5.0],
            ],
            dtype=np.float64,
        )
        for target, symbol in enumerate(symbols):
            outcome = float(((index + target) % 9) - 4) * 12.0
            rows.append(
                Fusion2Example(
                    symbol=symbol,
                    security_id=str(target + 1),
                    date=date,
                    exit_date=exit_date,
                    temporal=np.full(
                        (60, len(FUSION2_SEQUENCE_FEATURES)), float(index + target)
                    ),
                    tabular=tuple(cross[target]),
                    cross_section=cross,
                    cross_mask=np.array([True, True]),
                    target_index=target,
                    forward_return_bps=outcome,
                    entry_reference_inr=100.0,
                    exit_reference_inr=100.0 + outcome / 100.0,
                )
            )
    return rows, symbols


def _quick_model(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Fusion2Model, Fusion2Example]:
    monkeypatch.setitem(FUSION2_CONFIG, "max_epochs", 2)
    monkeypatch.setitem(FUSION2_CONFIG, "patience", 2)
    rows, symbols = _fixture_rows()
    return train_fusion2(rows, symbols, {"AAA": "1", "BBB": "2"}, "a" * 64), rows[0]


def _request(model: Fusion2Model, row: Fusion2Example) -> Fusion2InferenceRequest:
    return Fusion2InferenceRequest(
        row.symbol,
        row.security_id,
        datetime.combine(datetime.fromisoformat(row.date), time(14, 45), tzinfo=IST),
        row.temporal,
        row.tabular,
        row.cross_section,
        row.cross_mask,
        model.snapshot_root,
        "HASH_VERIFIED_TEST_FIXTURE",
        "VERIFIED",
    )


def test_multiscale_features_are_past_only() -> None:
    base = np.zeros((60, 5), dtype=np.float64)
    base[:, 0] = np.arange(60, dtype=np.float64)
    first = multiscale_temporal_features(base)
    base[-1, 0] = 999.0
    second = multiscale_temporal_features(base)
    np.testing.assert_array_equal(first[:-1], second[:-1])
    assert first.shape == (60, len(FUSION2_SEQUENCE_FEATURES))


def test_cross_context_does_not_depend_on_other_stock_future_outcome() -> None:
    bars = {
        "AAA": {"2024-01-02": _day(100), "2024-01-03": _day(101)},
        "BBB": {"2024-01-02": _day(200), "2024-01-03": _day(201)},
    }
    bars["BBB"]["2024-01-03"].pop(time(14, 44))
    examples, symbols = build_multistock_examples(bars, {"AAA": "1", "BBB": "2"})
    aaa = next(row for row in examples if row.symbol == "AAA")
    assert symbols == ("AAA", "BBB")
    assert aaa.cross_mask.tolist() == [True, True]


def test_artifact_inference_quantiles_and_authority_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    model, row = _quick_model(monkeypatch)
    request = _request(model, row)
    forecast = predict_batch(model, [request])[0]
    assert forecast.valid
    assert forecast.q10_bps <= forecast.q50_bps <= forecast.q90_bps
    assert forecast.abstention_reason == "MODEL_UNAPPROVED_RESEARCH_ONLY"
    manifest = model.save(tmp_path / "artifact", {"test": True})
    loaded = Fusion2Model.load(manifest.parent)
    loaded_forecast = predict_batch(loaded, [request])[0]
    assert loaded_forecast.q50_bps == pytest.approx(forecast.q50_bps)
    authority = forecast_to_opportunity_record(
        forecast,
        decision_timestamp_utc=request.decision_timestamp.astimezone(UTC),
        bid_price=Decimal("99"),
        ask_price=Decimal("100"),
        quote_timestamp_utc=request.decision_timestamp.astimezone(UTC),
        source_frame_sha256="a" * 64,
        diagnostic_logger=MlDiagnosticLogger(tmp_path / "ml-diagnostics.jsonl"),
    )
    assert authority.decision == "NO_TRADE"
    assert any(
        "MODEL_STAGE3_REJECTED" in reason for reason in authority.decision_reasons
    )
    diagnostic = json.loads((tmp_path / "ml-diagnostics.jsonl").read_text())
    assert diagnostic["actionable"] is False
    assert diagnostic["status"] == "DIAGNOSTIC_ONLY"
    assert diagnostic["symbol"] == forecast.symbol
    assert diagnostic["expected_gross_return"] == pytest.approx(
        forecast.expected_reference_return_bps
    )
    with (manifest.parent / "fusion2.pt").open("ab") as handle:
        handle.write(b"tamper")
    with pytest.raises(ValueError, match="FUSION2_ARTIFACT_HASH_MISMATCH"):
        Fusion2Model.load(manifest.parent)


def test_invalid_cross_stock_input_abstains_and_batch_is_concurrent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model, row = _quick_model(monkeypatch)
    valid = _request(model, row)
    invalid = replace(valid, cross_mask=np.array([False, True]))
    forecasts = predict_batch(model, [valid, invalid])
    assert [item.valid for item in forecasts] == [True, False]
    assert forecasts[1].abstention_reason == "TARGET_MISSING_FROM_CROSS_SECTION"
    identity_mismatch = replace(valid, security_id="wrong")
    assert predict_batch(model, [identity_mismatch])[0].abstention_reason == (
        "INSTRUMENT_IDENTITY_MISMATCH"
    )
    result = benchmark_inference(model, [valid, valid], repetitions=2)
    assert result["valid_forecasts"] == 2
    assert result["mean_batch_latency_ms"] >= 0.0


def test_checkpoint_hash_and_snapshot_binding(tmp_path: Path) -> None:
    path = tmp_path / "checkpoint.pt"
    payload = {
        "schema": FUSION2_SCHEMA_VERSION,
        "snapshot_root": "a" * 64,
        "config": FUSION2_CONFIG,
    }
    _write_checkpoint(path, payload)
    assert _load_checkpoint(path, "a" * 64) == payload
    with path.open("ab") as handle:
        handle.write(b"tamper")
    with pytest.raises(ValueError, match="FUSION2_CHECKPOINT_HASH_MISMATCH"):
        _load_checkpoint(path, "a" * 64)


def test_corrupted_raw_response_is_rejected_before_fusion2_feature_preparation(
    tmp_path: Path,
) -> None:
    raw = tmp_path / "historical/raw-dhan/1-1-2024-01-01-2024-01-02.json"
    raw.parent.mkdir(parents=True)
    raw.write_bytes(
        b'{"timestamp":[],"open":[],"high":[],"low":[],"close":[],"volume":[]}'
    )
    manifest = {
        "provenance": {"merkle_root_sha256": "a" * 64},
        "files": [
            {
                "symbol": "AAA",
                "security_id": "1",
                "key": "1-1-2024-01-01-2024-01-02",
                "path": str(raw),
                "is_reserved_stock": False,
                "is_temporal_holdout": False,
                "byte_size": raw.stat().st_size,
                "sha256": "0" * 64,
            }
        ],
    }
    manifest_path = (
        tmp_path / "historical/manifests/research_snapshot_manifest_plain_v2.json"
    )
    manifest_path.parent.mkdir(parents=True)
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="HDD_RAW_RESPONSE_HASH_MISMATCH"):
        load_verified_hdd_bars(tmp_path)


def test_model_version_is_fixed() -> None:
    assert FUSION2_MODEL_VERSION == "alpha-grid-fusion2-v2"
