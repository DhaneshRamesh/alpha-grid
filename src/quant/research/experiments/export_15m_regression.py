"""Export the isolated 15-minute expected-return research model.

The artifact is offline research evidence only. This module trains solely on
the verified historical training split and has no simulation, PaperOrder,
broker, or execution imports.
"""

from __future__ import annotations

import argparse
import os
import tempfile
from pathlib import Path
from typing import Any

import joblib

from quant.research.experiments.analyze_15m_thresholds import (
    build_15m_samples,
    fit_15m_regressor,
)
from quant.research.experiments.train_60m_offline import DEFAULT_HDD_ROOT, split_samples
from quant.research.fusion_m1 import load_verified_hdd_bars
from quant.research.m1_pipeline import FEATURE_NAMES

ARTIFACT_VERSION = "15m-regression-v1"
DEFAULT_OUTPUT = Path(".local/offline-dev/models/15m_regression_v1.joblib")


def build_artifact(
    train_samples: int,
    snapshot_root: str,
    regressor: object,
    feature_mean: object,
    feature_scale: object,
) -> dict[str, Any]:
    """Package only model state and provenance needed for offline reload."""
    return {
        "artifact_version": ARTIFACT_VERSION,
        "status": "OFFLINE_RESEARCH_ONLY_NOT_FOR_EXECUTION",
        "feature_names": list(FEATURE_NAMES),
        "target": "15m reference return bps: close(T+14) / close(T-1) - 1",
        "model_architecture": {
            "class": "HistGradientBoostingRegressor",
            "max_iter": 200,
            "max_depth": 3,
            "random_state": 15,
        },
        "training_samples": train_samples,
        "verified_snapshot_root": snapshot_root,
        "regressor": regressor,
        "feature_mean": feature_mean,
        "feature_scale": feature_scale,
    }


def write_new_artifact(artifact: dict[str, Any], output: Path) -> int:
    """Atomically write a private artifact without replacing an existing model."""
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if output.exists():
        raise FileExistsError(f"refusing to replace existing artifact: {output}")
    with tempfile.NamedTemporaryFile(
        mode="wb", dir=output.parent, prefix=f".{output.name}.", delete=False
    ) as stream:
        temporary = Path(stream.name)
    try:
        joblib.dump(artifact, temporary)
        os.chmod(temporary, 0o600)
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)
    return output.stat().st_size


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hdd-root", type=Path, default=DEFAULT_HDD_ROOT)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    try:
        bars, _universe, snapshot_root = load_verified_hdd_bars(
            args.hdd_root, include_holdout=True
        )
        train, _holdout = split_samples(build_15m_samples(bars))
        regressor, mean, scale = fit_15m_regressor(train)
        artifact = build_artifact(len(train), snapshot_root, regressor, mean, scale)
        size = write_new_artifact(artifact, args.output)
    except (FileExistsError, OSError, ValueError) as error:
        print(f"15-minute model export failed: {error}")
        return 1

    print("15-minute regression artifact exported · OFFLINE RESEARCH ONLY")
    print(f"Artifact path: {args.output.resolve()}")
    print(f"Artifact size: {size} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
