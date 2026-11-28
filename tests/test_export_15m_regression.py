"""Tests for offline 15-minute regression artifact export."""

from pathlib import Path

import joblib
import numpy as np
import pytest

from quant.research.experiments.analyze_15m_thresholds import fit_15m_regressor
from quant.research.experiments.export_15m_regression import (
    ARTIFACT_VERSION,
    build_artifact,
    write_new_artifact,
)
from quant.research.experiments.train_60m_offline import OfflineSample


def _samples() -> list[OfflineSample]:
    return [
        OfflineSample(
            symbol="RELIANCE",
            date="2024-01-02",
            decision_time="10:00:00",
            features=(float(index), 1.0, 1.0, 2.0, 0.1),
            forward_return_bps=40.0 if index % 2 else -40.0,
        )
        for index in range(30)
    ]


def test_export_writes_private_reloadable_artifact(tmp_path: Path) -> None:
    regressor, mean, scale = fit_15m_regressor(_samples())
    artifact = build_artifact(30, "snapshot-root", regressor, mean, scale)
    output = tmp_path / "models" / "15m_regression_v1.joblib"

    size = write_new_artifact(artifact, output)
    loaded = joblib.load(output)

    assert size == output.stat().st_size > 0
    assert output.stat().st_mode & 0o777 == 0o600
    assert loaded["artifact_version"] == ARTIFACT_VERSION
    assert loaded["training_samples"] == 30
    assert np.asarray(loaded["feature_mean"]).shape == (5,)


def test_export_refuses_to_replace_an_existing_artifact(tmp_path: Path) -> None:
    output = tmp_path / "15m_regression_v1.joblib"
    output.write_bytes(b"existing")

    with pytest.raises(FileExistsError, match="refusing to replace"):
        write_new_artifact({"test": True}, output)
