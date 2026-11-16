"""Train Alpha Grid Fusion 2.0 from the mounted, verified HDD snapshot only."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, time
from pathlib import Path

from quant.acquisition.calendar import IST
from quant.research.fusion2 import (
    FUSION2_MODEL_VERSION,
    Fusion2InferenceRequest,
    benchmark_inference,
    build_multistock_examples,
    evaluate_fusion2,
    split_development_examples,
    train_fusion2,
)
from quant.research.fusion_m1 import load_verified_hdd_bars


def _benchmark_requests(
    model: object, calibration: list[object]
) -> list[Fusion2InferenceRequest]:
    by_date: dict[str, list[object]] = {}
    for row in calibration:
        by_date.setdefault(row.date, []).append(row)
    _, rows = max(by_date.items(), key=lambda item: (len(item[1]), item[0]))
    return [
        Fusion2InferenceRequest(
            row.symbol,
            row.security_id,
            datetime.combine(
                datetime.fromisoformat(row.date), time(14, 45), tzinfo=IST
            ),
            row.temporal,
            row.tabular,
            row.cross_section,
            row.cross_mask,
            model.snapshot_root,
            "HASH_VERIFIED_HISTORICAL_DEVELOPMENT",
            "VERIFIED",
        )
        for row in rows
    ]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--hdd-root", type=Path, default=Path("/Volumes/Danny's HDD/AlphaGrid-Plain")
    )
    args = parser.parse_args()
    root = args.hdd_root.resolve()
    if (
        not str(root).startswith("/Volumes/")
        or not root.is_dir()
        or not os.access(root, os.W_OK)
    ):
        print("BLOCKED: HDD_SNAPSHOT_UNMOUNTED_OR_UNWRITABLE", file=sys.stderr)
        return 2
    bars, universe, snapshot_root = load_verified_hdd_bars(root)
    examples, symbols = build_multistock_examples(bars, universe)
    train, calibration = split_development_examples(examples)
    checkpoint = root / "checkpoints/fusion2-v2/selection.pt"
    model = train_fusion2(
        train,
        symbols,
        {symbol: universe[symbol] for symbol in symbols},
        snapshot_root,
        checkpoint_path=checkpoint,
    )
    evaluation = evaluate_fusion2(model, calibration)
    requests = _benchmark_requests(model, calibration)
    evaluation["inference_benchmark"] = benchmark_inference(model, requests)
    evaluation["eligible_model_instruments"] = len(symbols)
    evaluation["reserved_holdout_instruments"] = 5
    output = root / "research/fusion2-v2" / "alpha-grid-fusion2-v2-20261112"
    manifest = model.save(output, evaluation)
    print(
        json.dumps(
            {
                "artifact_dir": str(output),
                "manifest": str(manifest),
                "train_rows": len(train),
                "calibration_rows": len(calibration),
                "model_version": FUSION2_MODEL_VERSION,
                "status": "TRAINED_UNAPPROVED_RESEARCH_ONLY",
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
