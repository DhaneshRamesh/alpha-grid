"""Append-only, no-trade Fusion 2.0 shadow prediction logging.

This module accepts already-authorized and independently hash-bound observation
payloads.  It neither opens a feed nor creates an order, QP01 event, fill, or
economic P&L claim.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta
from enum import StrEnum
from pathlib import Path
import subprocess
from typing import Any

import numpy as np

import quant.research.fusion2 as fusion2_module

from quant.acquisition.calendar import IST
from quant.research.fusion2 import (
    FUSION2_TARGET,
    Fusion2InferenceRequest,
    Fusion2Model,
    _causal_sequence,
    multiscale_temporal_features,
    predict_batch,
)
from quant.research.m1_pipeline import FEATURE_NAMES, calculate_features_single

SHADOW_SCHEMA_VERSION = "alpha-grid-fusion2-shadow-v1"
SHADOW_POLICY: dict[str, str] = {
    "policy_id": "fusion2-shadow-prediction-v1",
    "decision_time_ist": "14:45",
    "forecast_reference": "same-session 14:44 close; not an executable entry",
    "outcome_reference": "next observed session 14:44 close; not an executable exit",
    "authorization": "UNAPPROVED_NO_TRADE",
}


class ShadowMode(StrEnum):
    OFFLINE_REPLAY = "OFFLINE_REPLAY"
    PROSPECTIVE_SHADOW = "PROSPECTIVE_SHADOW"


class ShadowJournalError(RuntimeError):
    """Raised when a shadow journal cannot prove its append-only history."""


class ShadowPredictionConflict(ShadowJournalError):
    """A different prediction attempted for an already-decided instrument/time."""


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _valid_sha256(value: str) -> bool:
    if len(value) != 64:
        return False
    try:
        int(value, 16)
    except ValueError:
        return False
    return True


def _hash_file(path: Path) -> str:
    return _sha(path.read_bytes())


def _chain_hash(previous: str | None, unsigned: Mapping[str, Any]) -> str:
    return _sha((previous or "").encode("utf-8") + _canonical(unsigned))


def _timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("SHADOW_TIMESTAMP_TIMEZONE_REQUIRED")
    return value.astimezone(IST).isoformat()


def _policy_hash() -> str:
    return _sha(_canonical(SHADOW_POLICY))


def _model_identity(model_dir: Path, model: Fusion2Model) -> dict[str, Any]:
    manifest_path = model_dir / "fusion2.manifest.json"
    weights_path = model_dir / "fusion2.pt"
    manifest = json.loads(manifest_path.read_text())
    weights_hash = _hash_file(weights_path)
    if manifest.get("files", {}).get("fusion2.pt") != weights_hash:
        raise ValueError("SHADOW_MODEL_WEIGHTS_HASH_MISMATCH")
    if manifest.get("snapshot_root_sha256") != model.snapshot_root:
        raise ValueError("SHADOW_MODEL_SNAPSHOT_IDENTITY_MISMATCH")
    repo_root = Path(__file__).resolve().parents[3]
    revision = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
        capture_output=True,
        check=False,
        text=True,
    )
    if revision.returncode != 0:
        raise RuntimeError("SHADOW_CODE_REVISION_UNAVAILABLE")
    sources = (Path(__file__).resolve(), Path(fusion2_module.__file__).resolve())
    return {
        "model_weights_sha256": weights_hash,
        "model_manifest_sha256": _hash_file(manifest_path),
        "normalizers_sha256": _sha(_canonical(manifest["normalizers"])),
        "dataset_snapshot_root_sha256": model.snapshot_root,
        "model_version": manifest["model_version"],
        "shadow_policy": SHADOW_POLICY,
        "shadow_policy_sha256": _policy_hash(),
        "code_revision": {
            "git_head": revision.stdout.strip(),
            "source_files_sha256": {
                str(path.relative_to(repo_root)): _hash_file(path) for path in sources
            },
        },
    }


@dataclass(frozen=True, slots=True)
class ShadowObservation:
    """One source-bound, completed-bar buffer submitted to the shadow consumer."""

    observation_id: str
    mode: ShadowMode
    symbol: str
    security_id: str
    decision_timestamp: datetime
    observed_at: datetime
    available_at: datetime
    latest_completed_bar_timestamp: datetime
    source_payload: bytes
    source_sha256: str
    source_provenance: str
    day_bars: Mapping[time, Mapping[str, float]]


@dataclass(frozen=True, slots=True)
class ShadowOutcome:
    """A matured reference outcome; it is not a trade exit or fill."""

    prediction_id: str
    reference_timestamp: datetime
    available_at: datetime
    reference_inr: float
    source_payload: bytes
    source_sha256: str
    source_provenance: str


@dataclass(frozen=True, slots=True)
class ShadowJournalRecovery:
    entries: int
    predictions: int
    outcomes: int
    chain_head_sha256: str | None


class ShadowJournal:
    """Exclusive, fsync-per-entry hash-chain journal for predictions and outcomes."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.path = root / "shadow-events.jsonl"
        self._lock_fd: int | None = None
        self._closed = False
        self._entries: list[dict[str, Any]] = []
        self._by_prediction_id: dict[str, dict[str, Any]] = {}
        self._decision_keys: dict[tuple[str, str, str], str] = {}
        self._outcome_by_prediction: dict[str, dict[str, Any]] = {}
        self._head: str | None = None
        self._latest_prediction_decision: datetime | None = None
        self._open_and_recover()

    def _open_and_recover(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._lock_fd = os.open(self.root / ".shadow.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if self.path.exists():
                for line_number, line in enumerate(
                    self.path.read_text(encoding="utf-8").splitlines(), start=1
                ):
                    self._recover_entry(line_number, line)
        except BaseException:
            os.close(self._lock_fd)
            self._lock_fd = None
            raise

    def _recover_entry(self, line_number: int, line: str) -> None:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ShadowJournalError(f"SHADOW_JOURNAL_INVALID_JSON:{line_number}") from exc
        required = {"schema_version", "sequence", "previous_sha256", "kind", "record", "sha256"}
        if not required.issubset(entry):
            raise ShadowJournalError(f"SHADOW_JOURNAL_MALFORMED_ENTRY:{line_number}")
        unsigned = {key: entry[key] for key in required - {"sha256"}}
        expected = _chain_hash(entry["previous_sha256"], unsigned)
        if (
            entry["schema_version"] != SHADOW_SCHEMA_VERSION
            or entry["sequence"] != len(self._entries)
            or entry["previous_sha256"] != self._head
            or entry["sha256"] != expected
        ):
            raise ShadowJournalError(f"SHADOW_JOURNAL_CHAIN_MISMATCH:{line_number}")
        record = entry["record"]
        if entry["kind"] == "PREDICTION":
            prediction_id = record.get("prediction_id")
            key = (
                record.get("mode", ""),
                record.get("security_id", ""),
                record.get("decision_timestamp_ist", ""),
            )
            if not isinstance(prediction_id, str) or prediction_id in self._by_prediction_id:
                raise ShadowJournalError(f"SHADOW_JOURNAL_DUPLICATE_PREDICTION:{line_number}")
            if key in self._decision_keys:
                raise ShadowJournalError(f"SHADOW_JOURNAL_CONFLICTING_DECISION:{line_number}")
            self._by_prediction_id[prediction_id] = record
            self._decision_keys[key] = prediction_id
            decision = datetime.fromisoformat(record["decision_timestamp_ist"])
            if (
                self._latest_prediction_decision is None
                or decision > self._latest_prediction_decision
            ):
                self._latest_prediction_decision = decision
        elif entry["kind"] == "OUTCOME":
            prediction_id = record.get("prediction_id")
            if (
                not isinstance(prediction_id, str)
                or prediction_id not in self._by_prediction_id
                or prediction_id in self._outcome_by_prediction
            ):
                raise ShadowJournalError(f"SHADOW_JOURNAL_INVALID_OUTCOME:{line_number}")
            self._outcome_by_prediction[prediction_id] = record
        else:
            raise ShadowJournalError(f"SHADOW_JOURNAL_UNKNOWN_KIND:{line_number}")
        self._entries.append(entry)
        self._head = entry["sha256"]

    def _append(self, kind: str, record: dict[str, Any]) -> dict[str, Any]:
        if self._closed:
            raise ShadowJournalError("SHADOW_JOURNAL_CLOSED")
        unsigned = {
            "schema_version": SHADOW_SCHEMA_VERSION,
            "sequence": len(self._entries),
            "previous_sha256": self._head,
            "kind": kind,
            "record": record,
        }
        entry = {
            **unsigned,
            "sha256": _chain_hash(self._head, unsigned),
        }
        line = _canonical(entry) + b"\n"
        with self.path.open("ab") as stream:
            stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())
        self._recover_entry(len(self._entries) + 1, line.decode().rstrip("\n"))
        return entry

    def append_prediction(self, record: dict[str, Any]) -> dict[str, Any]:
        prediction_id = record["prediction_id"]
        existing = self._by_prediction_id.get(prediction_id)
        if existing is not None:
            return existing
        key = (record["mode"], record["security_id"], record["decision_timestamp_ist"])
        if key in self._decision_keys:
            raise ShadowPredictionConflict("SHADOW_CONFLICTING_PREDICTION_AT_DECISION")
        self._append("PREDICTION", record)
        return record

    def append_outcome(self, record: dict[str, Any]) -> dict[str, Any]:
        prediction_id = record["prediction_id"]
        existing = self._outcome_by_prediction.get(prediction_id)
        if existing is not None:
            return existing
        if prediction_id not in self._by_prediction_id:
            raise ShadowJournalError("SHADOW_OUTCOME_PREDICTION_MISSING")
        self._append("OUTCOME", record)
        return record

    def prediction(self, prediction_id: str) -> dict[str, Any] | None:
        return self._by_prediction_id.get(prediction_id)

    @property
    def latest_prediction_decision(self) -> datetime | None:
        return self._latest_prediction_decision

    def status(self) -> dict[str, Any]:
        return {
            "schema_version": SHADOW_SCHEMA_VERSION,
            "journal_path": str(self.path),
            "entries": len(self._entries),
            "predictions": len(self._by_prediction_id),
            "outcomes": len(self._outcome_by_prediction),
            "pending_outcomes": len(self._by_prediction_id) - len(self._outcome_by_prediction),
            "chain_head_sha256": self._head,
            "mode": "NO_TRADE_SHADOW_ONLY",
        }

    @property
    def recovery(self) -> ShadowJournalRecovery:
        return ShadowJournalRecovery(
            len(self._entries),
            len(self._by_prediction_id),
            len(self._outcome_by_prediction),
            self._head,
        )

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            if self._lock_fd is not None:
                os.close(self._lock_fd)
                self._lock_fd = None

    def __enter__(self) -> ShadowJournal:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class Fusion2ShadowPredictor:
    """Frozen-model prediction consumer with no execution or order capability."""

    def __init__(
        self,
        *,
        model_dir: Path,
        journal: ShadowJournal,
        mode: ShadowMode,
        maximum_freshness: timedelta = timedelta(seconds=60),
    ) -> None:
        if maximum_freshness < timedelta(0):
            raise ValueError("SHADOW_NEGATIVE_FRESHNESS_LIMIT")
        self.model = Fusion2Model.load(model_dir)
        self.identity = _model_identity(model_dir, self.model)
        self.journal = journal
        self.mode = mode
        self.maximum_freshness = maximum_freshness

    def _prediction_id(
        self, observation: ShadowObservation | None, symbol: str, decision: datetime
    ) -> str:
        return _sha(
            _canonical(
                {
                    "schema": SHADOW_SCHEMA_VERSION,
                    "mode": self.mode.value,
                    "model_weights_sha256": self.identity["model_weights_sha256"],
                    "policy_sha256": self.identity["shadow_policy_sha256"],
                    "symbol": symbol,
                    "security_id": self.model.security_ids.get(symbol, "UNKNOWN"),
                    "decision_timestamp_ist": _timestamp(decision),
                    "observation_id": observation.observation_id if observation else "MISSING",
                    "source_sha256": observation.source_sha256 if observation else "MISSING",
                }
            )
        )

    def _abstention(
        self,
        *,
        observation: ShadowObservation | None,
        symbol: str,
        decision: datetime,
        reason: str,
    ) -> dict[str, Any]:
        security_id = (
            observation.security_id
            if observation is not None
            else self.model.security_ids.get(symbol, "UNKNOWN")
        )
        record = {
            "record_type": "SHADOW_PREDICTION",
            "prediction_id": self._prediction_id(observation, symbol, decision),
            "mode": self.mode.value,
            "symbol": symbol,
            "security_id": security_id,
            "decision_timestamp_ist": _timestamp(decision),
            "observation_id": observation.observation_id if observation else None,
            "source_sha256": observation.source_sha256 if observation else None,
            "source_provenance": observation.source_provenance if observation else None,
            "model_identity": self.identity,
            "horizon": FUSION2_TARGET,
            "outcome_state": "PENDING",
            "forecast": None,
            "feature_sha256": None,
            "abstention_reason": reason,
            "trade_authorization": "UNAPPROVED_NO_TRADE",
            "economic_pnl": "UNKNOWN_NO_EXECUTABLE_PRICES",
        }
        return self.journal.append_prediction(record)

    def _validate_observation(
        self, observation: ShadowObservation, decision: datetime
    ) -> str | None:
        if observation.mode is not self.mode:
            return "MODE_MISMATCH"
        if observation.symbol not in self.model.symbols:
            return "INSTRUMENT_NOT_IN_MODEL_UNIVERSE"
        if self.model.security_ids.get(observation.symbol) != observation.security_id:
            return "INSTRUMENT_IDENTITY_MISMATCH"
        if not observation.observation_id or not observation.source_provenance:
            return "OBSERVATION_PROVENANCE_MISSING"
        if not _valid_sha256(observation.source_sha256):
            return "SOURCE_SHA256_INVALID"
        if _sha(observation.source_payload) != observation.source_sha256:
            return "SOURCE_HASH_MISMATCH"
        timestamps = (
            observation.decision_timestamp,
            observation.observed_at,
            observation.available_at,
            observation.latest_completed_bar_timestamp,
        )
        if any(value.tzinfo is None for value in timestamps):
            return "OBSERVATION_TIMESTAMP_TIMEZONE_MISSING"
        if observation.decision_timestamp != decision:
            return "CROSS_STOCK_DECISION_TIMESTAMP_MISMATCH"
        if decision.astimezone(IST).time() != time(14, 45):
            return "DECISION_TIMESTAMP_OUTSIDE_FROZEN_CONVENTION"
        if observation.available_at < observation.observed_at or observation.available_at > decision:
            return "OBSERVATION_AVAILABILITY_INVALID"
        if decision - observation.available_at > self.maximum_freshness:
            return "OBSERVATION_STALE"
        expected_last = decision.astimezone(IST).replace(
            hour=14, minute=44, second=0, microsecond=0
        )
        if observation.latest_completed_bar_timestamp.astimezone(IST) != expected_last:
            return "LATEST_COMPLETED_BAR_TIMESTAMP_MISMATCH"
        return None

    def status(self) -> dict[str, Any]:
        """Read-only diagnostics suitable for a local Cockpit adapter."""
        return {
            **self.journal.status(),
            "shadow_mode": self.mode.value,
            "model_identity": self.identity,
            "trade_authorization": "UNAPPROVED_NO_TRADE",
            "source_requirement": "HASH_BOUND_TIMESTAMPED_OBSERVATION",
        }

    def process(self, observations: Sequence[ShadowObservation]) -> list[dict[str, Any]]:
        """Persist every forecast or abstention before an outcome can be attached."""
        if not observations:
            raise ValueError("SHADOW_OBSERVATION_BATCH_EMPTY")
        decision = observations[0].decision_timestamp
        supplied = {observation.symbol: observation for observation in observations}
        duplicate_symbols = {
            observation.symbol
            for observation in observations
            if sum(item.symbol == observation.symbol for item in observations) > 1
        }
        out_of_order = (
            self.journal.latest_prediction_decision is not None
            and decision < self.journal.latest_prediction_decision
        )
        results: list[dict[str, Any]] = []
        valid: dict[str, ShadowObservation] = {}
        for symbol in self.model.symbols:
            observation = supplied.get(symbol)
            if observation is None:
                results.append(
                    self._abstention(
                        observation=None,
                        symbol=symbol,
                        decision=decision,
                        reason="CROSS_STOCK_OBSERVATION_MISSING",
                    )
                )
                continue
            reason = (
                "OUT_OF_ORDER_OBSERVATION"
                if out_of_order
                else (
                    "DUPLICATE_SYMBOL_OBSERVATION"
                    if symbol in duplicate_symbols
                    else self._validate_observation(observation, decision)
                )
            )
            if reason is not None:
                results.append(
                    self._abstention(
                        observation=observation,
                        symbol=symbol,
                        decision=decision,
                        reason=reason,
                    )
                )
            else:
                valid[symbol] = observation

        for observation in observations:
            if observation.symbol not in self.model.symbols:
                results.append(
                    self._abstention(
                        observation=observation,
                        symbol=observation.symbol,
                        decision=decision,
                        reason="INSTRUMENT_NOT_IN_MODEL_UNIVERSE",
                    )
                )

        prepared: dict[str, tuple[np.ndarray, tuple[float, ...], float]] = {}
        for symbol, observation in valid.items():
            visible = {
                stamp: dict(bar)
                for stamp, bar in observation.day_bars.items()
                if stamp <= time(14, 44)
            }
            base = _causal_sequence(visible)
            tabular, reason = calculate_features_single(symbol, decision, visible)
            reference = visible.get(time(14, 44))
            if (
                base is None
                or tabular is None
                or reason is not None
                or reference is None
                or float(reference.get("c", 0.0)) <= 0.0
            ):
                results.append(
                    self._abstention(
                        observation=observation,
                        symbol=symbol,
                        decision=decision,
                        reason=reason or "CAUSAL_FEATURE_OR_REFERENCE_UNAVAILABLE",
                    )
                )
                continue
            prepared[symbol] = (
                multiscale_temporal_features(base),
                tabular,
                float(reference["c"]),
            )

        cross = np.zeros((len(self.model.symbols), len(FEATURE_NAMES)), dtype=np.float64)
        mask = np.zeros(len(self.model.symbols), dtype=np.bool_)
        for index, symbol in enumerate(self.model.symbols):
            if symbol in prepared:
                cross[index] = prepared[symbol][1]
                mask[index] = True
        requests: list[Fusion2InferenceRequest] = []
        for symbol in self.model.symbols:
            if symbol not in prepared:
                continue
            temporal, tabular, _ = prepared[symbol]
            observation = valid[symbol]
            requests.append(
                Fusion2InferenceRequest(
                    symbol=symbol,
                    security_id=observation.security_id,
                    decision_timestamp=decision,
                    temporal=temporal,
                    tabular=tabular,
                    cross_section=cross.copy(),
                    cross_mask=mask.copy(),
                    source_snapshot_root=self.model.snapshot_root,
                    source_provenance=observation.source_provenance,
                    data_quality_status="VERIFIED",
                )
            )
        forecasts = predict_batch(self.model, requests)
        for request, forecast in zip(requests, forecasts, strict=True):
            symbol = request.symbol
            observation = valid[symbol]
            _, tabular, reference = prepared[symbol]
            feature_hash = _sha(
                _canonical(
                    {
                        "temporal": request.temporal.tolist(),
                        "tabular": list(tabular),
                        "cross": cross.tolist(),
                        "cross_mask": mask.tolist(),
                    }
                )
            )
            if not forecast.valid:
                results.append(
                    self._abstention(
                        observation=observation,
                        symbol=symbol,
                        decision=decision,
                        reason=forecast.abstention_reason or "MODEL_ABSTAINED",
                    )
                )
                continue
            record = {
                "record_type": "SHADOW_PREDICTION",
                "prediction_id": self._prediction_id(observation, symbol, decision),
                "mode": self.mode.value,
                "symbol": symbol,
                "security_id": observation.security_id,
                "decision_timestamp_ist": _timestamp(decision),
                "observation_id": observation.observation_id,
                "observed_at_ist": _timestamp(observation.observed_at),
                "available_at_ist": _timestamp(observation.available_at),
                "source_sha256": observation.source_sha256,
                "source_provenance": observation.source_provenance,
                "model_identity": self.identity,
                "horizon": FUSION2_TARGET,
                "forecast_reference_timestamp_ist": _timestamp(
                    observation.latest_completed_bar_timestamp
                ),
                "forecast_reference_inr": reference,
                "feature_sha256": feature_hash,
                "forecast": asdict(forecast),
                "outcome_state": "PENDING",
                "abstention_reason": None,
                "trade_authorization": "UNAPPROVED_NO_TRADE",
                "economic_pnl": "UNKNOWN_NO_EXECUTABLE_PRICES",
            }
            results.append(self.journal.append_prediction(record))
        return results

    def attach_outcome(self, outcome: ShadowOutcome, *, as_of: datetime) -> dict[str, Any]:
        """Append a mature reference outcome without mutating the original prediction."""
        prediction = self.journal.prediction(outcome.prediction_id)
        if prediction is None:
            raise ShadowJournalError("SHADOW_OUTCOME_PREDICTION_MISSING")
        if prediction["forecast"] is None:
            raise ShadowJournalError("SHADOW_OUTCOME_FOR_ABSTENTION")
        if any(
            value.tzinfo is None
            for value in (outcome.reference_timestamp, outcome.available_at, as_of)
        ):
            raise ValueError("SHADOW_OUTCOME_TIMESTAMP_TIMEZONE_MISSING")
        decision = datetime.fromisoformat(prediction["decision_timestamp_ist"])
        if (
            outcome.reference_timestamp.astimezone(IST).time() != time(14, 44)
            or outcome.reference_timestamp <= decision
            or outcome.available_at < outcome.reference_timestamp
            or as_of < outcome.available_at
            or outcome.reference_inr <= 0.0
            or not _valid_sha256(outcome.source_sha256)
            or _sha(outcome.source_payload) != outcome.source_sha256
        ):
            raise ValueError("SHADOW_OUTCOME_NOT_MATURE_OR_SOURCE_INVALID")
        reference_return_bps = (
            outcome.reference_inr / float(prediction["forecast_reference_inr"]) - 1.0
        ) * 10_000.0
        record = {
            "record_type": "SHADOW_REFERENCE_OUTCOME",
            "prediction_id": outcome.prediction_id,
            "mode": prediction["mode"],
            "symbol": prediction["symbol"],
            "security_id": prediction["security_id"],
            "outcome_reference_timestamp_ist": _timestamp(outcome.reference_timestamp),
            "outcome_available_at_ist": _timestamp(outcome.available_at),
            "outcome_reference_inr": outcome.reference_inr,
            "observed_reference_return_bps": reference_return_bps,
            "source_sha256": outcome.source_sha256,
            "source_provenance": outcome.source_provenance,
            "economic_pnl": "UNKNOWN_NO_EXECUTABLE_PRICES",
            "trade_authorization": "UNAPPROVED_NO_TRADE",
        }
        return self.journal.append_outcome(record)
