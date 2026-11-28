"""Run one explicitly retrospective Fusion 2.0 shadow-prediction batch.

This is an OFFLINE_REPLAY diagnostic over previously inspected historical bytes.
Its assumed decision-time availability is not prospective market-data evidence.
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, time
import hashlib
import json
from pathlib import Path

from quant.acquisition.calendar import IST
from quant.research.fusion_m1 import load_verified_hdd_bars
from quant.research.fusion2_shadow import (
    Fusion2ShadowPredictor,
    ShadowJournal,
    ShadowMode,
    ShadowObservation,
)

DEFAULT_HDD_ROOT = Path("/Volumes/Danny's HDD/AlphaGrid-Plain")
DEFAULT_MODEL_DIR = (
    DEFAULT_HDD_ROOT / "research/fusion2-v2/alpha-grid-fusion2-v2-20261112"
)


def _window_dates(key: str) -> tuple[date, date]:
    parts = key.rsplit("-", 6)
    if len(parts) != 7:
        raise ValueError(f"SHADOW_MANIFEST_KEY_INVALID:{key}")
    return date(*map(int, parts[1:4])), date(*map(int, parts[4:7]))


def _source_row(
    files: list[dict[str, object]], symbol: str, session: date
) -> dict[str, object] | None:
    for row in files:
        if row["symbol"] != symbol:
            continue
        start, end = _window_dates(str(row["key"]))
        if start <= session <= end:
            return row
    return None


def run_offline_shadow_batch(
    *,
    hdd_root: Path,
    model_dir: Path,
    journal_dir: Path,
    session: date,
) -> dict[str, object]:
    """Use genuine local historical bytes while clearly preserving retrospective mode."""
    resolved = hdd_root.resolve()
    if not str(resolved).startswith("/Volumes/") or not resolved.is_dir():
        raise RuntimeError("SHADOW_OFFLINE_HDD_UNAVAILABLE")
    if journal_dir.exists():
        raise FileExistsError(f"SHADOW_OFFLINE_OUTPUT_ALREADY_EXISTS:{journal_dir}")
    manifest = json.loads(
        (resolved / "historical/manifests/research_snapshot_manifest_plain_v2.json").read_text()
    )
    bars, _universe, _snapshot = load_verified_hdd_bars(resolved)
    decision = datetime.combine(session, time(14, 45), tzinfo=IST)
    observations: list[ShadowObservation] = []
    with ShadowJournal(journal_dir) as journal:
        predictor = Fusion2ShadowPredictor(
            model_dir=model_dir, journal=journal, mode=ShadowMode.OFFLINE_REPLAY
        )
        for symbol in predictor.model.symbols:
            if session.isoformat() not in bars.get(symbol, {}):
                continue
            row = _source_row(manifest["files"], symbol, session)
            if row is None:
                continue
            source = resolved / "historical/raw-dhan" / Path(str(row["path"])).name
            payload = source.read_bytes()
            observations.append(
                ShadowObservation(
                    observation_id=f"offline:{symbol}:{decision.isoformat()}",
                    mode=ShadowMode.OFFLINE_REPLAY,
                    symbol=symbol,
                    security_id=str(row["security_id"]),
                    decision_timestamp=decision,
                    observed_at=decision,
                    available_at=decision,
                    latest_completed_bar_timestamp=decision.replace(hour=14, minute=44),
                    source_payload=payload,
                    source_sha256=hashlib.sha256(payload).hexdigest(),
                    source_provenance=(
                        "HASH_VERIFIED_HISTORICAL_DEVELOPMENT;"
                        "OFFLINE_REPLAY_SIMULATED_AVAILABILITY"
                    ),
                    day_bars=bars[symbol][session.isoformat()],
                )
            )
        records = predictor.process(observations)
        status = journal.status()
    return {
        "mode": ShadowMode.OFFLINE_REPLAY.value,
        "session": session.isoformat(),
        "journal": status,
        "records": len(records),
        "forecasts": sum(record["forecast"] is not None for record in records),
        "abstentions": sum(record["forecast"] is None for record in records),
        "provenance": "RETROSPECTIVE_DIAGNOSTIC_NOT_PROSPECTIVE_EVIDENCE",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hdd-root", type=Path, default=DEFAULT_HDD_ROOT)
    parser.add_argument("--model-dir", type=Path, default=DEFAULT_MODEL_DIR)
    parser.add_argument("--journal-dir", type=Path, required=True)
    parser.add_argument("--session", type=date.fromisoformat, required=True)
    args = parser.parse_args()
    print(
        json.dumps(
            run_offline_shadow_batch(
                hdd_root=args.hdd_root,
                model_dir=args.model_dir,
                journal_dir=args.journal_dir,
                session=args.session,
            ),
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
