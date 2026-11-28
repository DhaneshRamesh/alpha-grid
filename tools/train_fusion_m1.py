# ruff: noqa: E501
"""Train the immutable Fusion M1 challenger from the verified external snapshot."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from quant.research.fusion_m1 import (
    FUSION_MODEL_VERSION,
    evaluation_report,
    load_verified_hdd_examples,
    split_examples,
    train_fusion,
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--hdd-root", type=Path, default=Path("/Volumes/Danny's HDD/AlphaGrid-Plain")
    )
    args = parser.parse_args()
    root = args.hdd_root.resolve()
    if not str(root).startswith("/Volumes/") or not root.is_dir() or not root.exists():
        print("BLOCKED: HDD_SNAPSHOT_UNMOUNTED", file=sys.stderr)
        return 2
    output_parent = root / "research/fusion-m1-v4"
    if not output_parent.parent.is_dir() or not output_parent.parent.exists():
        print("BLOCKED: HDD_RESEARCH_DIRECTORY_MISSING", file=sys.stderr)
        return 2
    examples, snapshot_root = load_verified_hdd_examples(root)
    train, calibration = split_examples(examples)
    model = train_fusion(train, snapshot_root)
    report = evaluation_report(model, calibration, snapshot_root)
    output = output_parent / FUSION_MODEL_VERSION
    model.save(output)
    (output / "evaluation.json").write_text(
        json.dumps(report, indent=2, sort_keys=True)
    )
    print(
        json.dumps(
            {
                "artifact_dir": str(output),
                "train_samples": len(train),
                "calibration_samples": len(calibration),
                "verdict": "INCONCLUSIVE_PENDING_REVIEW",
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
