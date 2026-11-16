"""Alpha Grid — Fusion 2.0 Historical Market Simulation Replay.

Executes a genuinely causal historical replay of the frozen Fusion 2.0 v2 model:
1. Replays historical development/calibration sessions chronologically.
2. At each session decision point (14:45 IST), reveals only completed past candles (up to 14:44 IST).
3. Constructs cross-stock features and runs frozen Fusion 2.0 batch inference across 20 eligible stocks.
4. Persists forecasts before inspecting future candles.
5. Advances simulated clock to the next session at 14:44 IST to evaluate matured outcomes.
6. Compares predictions against observed reference returns and unconditional baselines.
7. Evaluates quantile calibration (q10/q50/q90), downside Brier score, and session uncertainty.
8. Records a frozen forecast-reference ranking diagnostic without representing OHLCV closes as fills.
9. Enforces fail-closed guards against unmounted storage, holdout leaks, and model hash mismatches.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, time
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time as clock
from typing import Any, Mapping

import numpy as np
from scipy import stats

import math
import quant.research.fusion2 as fusion2_module
import quant.research.fusion_m1 as fusion_m1_module
import quant.research.m1_pipeline as m1_pipeline_module

from quant.acquisition.calendar import IST
from quant.apps.historical_simulator import (
    CAPITAL,
    FRICTION_BPS,
    MAX_REFERENCE_NOTIONAL,
    published_intraday_fees,
    published_overnight_fees,
)
from quant.research.fusion2 import (
    FUSION2_ADVERSE_THRESHOLD_BPS,
    FUSION2_MODEL_VERSION,
    FUSION2_SCHEMA_VERSION,
    FUSION2_TARGET,
    Fusion2Forecast,
    Fusion2InferenceRequest,
    Fusion2Model,
    multiscale_temporal_features,
    predict_batch,
)
from quant.research.fusion_m1 import (
    REFERENCE_TIME,
    _causal_sequence,
    load_verified_hdd_bars,
)
from quant.research.m1_pipeline import (
    CALIBRATION_END_DATE,
    CALIBRATION_START_DATE,
    CORPORATE_ACTION_EX_DATES,
    FEATURE_NAMES,
    SPECIAL_DR_DATES,
    TEST_HOLDOUT_START_DATE,
    TRAIN_END_DATE,
    TRAIN_START_DATE,
    calculate_features_single,
)

DEFAULT_HDD_ROOT = Path("/Volumes/Danny's HDD/AlphaGrid-Plain")
DEFAULT_MODEL_DIR = DEFAULT_HDD_ROOT / "research/fusion2-v2/alpha-grid-fusion2-v2-20261112"
DEFAULT_OUTPUT_DIR = DEFAULT_HDD_ROOT / "research/fusion2-replay-v2"
DEFAULT_MIRROR_DIR = Path("data/research/fusion2-replay-v2")

REPLAY_PROTOCOL = "ALPHA_GRID_FUSION2_REPLAY_V2"
FROZEN_REFERENCE_POLICY: dict[str, Any] = {
    "policy_id": "fusion2-top1-positive-expected-reference-return-v1",
    "selection": "one highest positive expected reference return per 14:45 IST session",
    "tie_break": "first symbol in the frozen model symbol order; no outcome field",
    "decision_time_ist": "14:45",
    "forecast_reference": "same-session 14:44 close; not an executable entry price",
    "outcome_reference": "next observed session 14:44 close; not an executable exit price",
    "execution": "NO_TRADE: executable price evidence and portfolio ledger are required for P&L",
}


def _canonical_sha256(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _is_sha256(value: str) -> bool:
    if not isinstance(value, str) or len(value) != 64:
        return False
    try:
        int(value, 16)
    except ValueError:
        return False
    return True


def verify_source_authenticity(
    source_sha256: str,
    raw_payload: bytes | str | None = None,
    file_path: str | Path | None = None,
) -> tuple[bool, int, str]:
    """Verify underlying raw bytes against source_sha256.

    Returns (is_verified, byte_length, status_string).
    Fails closed if no raw bytes are provided or if calculated digest differs.
    """
    if not _is_sha256(source_sha256):
        return False, 0, "UNKNOWN_SOURCE_HASH_MALFORMED"

    raw_bytes: bytes | None = None
    if file_path is not None:
        p = Path(file_path)
        if p.is_file():
            raw_bytes = p.read_bytes()
        else:
            return False, 0, "UNKNOWN_SOURCE_FILE_NOT_FOUND"
    elif raw_payload is not None:
        if isinstance(raw_payload, bytes):
            raw_bytes = raw_payload
        elif isinstance(raw_payload, str):
            raw_bytes = raw_payload.encode("utf-8")

    if raw_bytes is None:
        return False, 0, "UNKNOWN_SOURCE_UNAUTHENTICATED"

    calculated = hashlib.sha256(raw_bytes).hexdigest()
    if calculated.lower() != source_sha256.lower():
        return False, len(raw_bytes), "UNKNOWN_SOURCE_HASH_MISMATCH"

    return True, len(raw_bytes), "VERIFIED"


@dataclass(frozen=True, slots=True)
class ExecutablePriceEvidence:
    """A price usable for a historical trade calculation only when independently evidenced."""

    security_id: str
    price_inr: float
    quote_timestamp_ist: datetime
    available_at_ist: datetime
    source_sha256: str
    side: str
    symbol: str | None = None
    source_raw_payload: bytes | str | None = None
    source_file_path: str | None = None
    source_byte_length: int = 0
    source_authenticated: bool = False

    def __post_init__(self) -> None:
        ok, byte_len, _ = verify_source_authenticity(
            source_sha256=self.source_sha256,
            raw_payload=self.source_raw_payload,
            file_path=self.source_file_path,
        )
        object.__setattr__(self, "source_authenticated", ok)
        object.__setattr__(self, "source_byte_length", byte_len)

    def to_dict(self) -> dict[str, Any]:
        return {
            "security_id": self.security_id,
            "symbol": self.symbol,
            "price_inr": self.price_inr,
            "quote_timestamp_ist": self.quote_timestamp_ist.isoformat(),
            "available_at_ist": self.available_at_ist.isoformat(),
            "source_sha256": self.source_sha256,
            "side": self.side,
            "source_byte_length": self.source_byte_length,
            "source_authenticated": self.source_authenticated,
        }


@dataclass(frozen=True, slots=True)
class ExecutableBookEvidence:
    """Two-sided touch quote evidence for a session, verifying uncrossed book and preserving both sides."""

    security_id: str
    session_date: str
    symbol: str | None = None
    ask: ExecutablePriceEvidence | None = None
    bid: ExecutablePriceEvidence | None = None
    book_crossed: bool = False
    ambiguous_duplicate: bool = False

    @property
    def price_inr(self) -> float:
        if self.ask is not None:
            return self.ask.price_inr
        if self.bid is not None:
            return self.bid.price_inr
        raise AttributeError("ExecutableBookEvidence has neither ask nor bid price")

    @property
    def side(self) -> str:
        if self.ask is not None and self.bid is None:
            return "ASK"
        if self.bid is not None and self.ask is None:
            return "BID"
        return "BOTH"

    @property
    def source_sha256(self) -> str:
        if self.ask is not None:
            return self.ask.source_sha256
        if self.bid is not None:
            return self.bid.source_sha256
        return ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "security_id": self.security_id,
            "symbol": self.symbol,
            "session_date": self.session_date,
            "ask": self.ask.to_dict() if self.ask else None,
            "bid": self.bid.to_dict() if self.bid else None,
            "book_crossed": self.book_crossed,
            "ambiguous_duplicate": self.ambiguous_duplicate,
        }


def load_executable_evidence_json(
    path: Path,
) -> dict[tuple[str, str], ExecutableBookEvidence]:
    """Load, authenticate, and index two-sided executable quote evidence records from a JSON file.

    Supports:
      - Two-sided book snapshots with both bid_price_inr and ask_price_inr.
      - Individual quote records with side ('ASK' or 'BID').

    Preserves both ASK and BID records deterministically regardless of record order.
    Rejects ambiguous duplicates. Authenticates raw bytes against source_sha256.
    """
    if not path.is_file():
        raise FileNotFoundError(f"EXECUTABLE_EVIDENCE_FILE_NOT_FOUND: {path}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("EXECUTABLE_EVIDENCE_FORMAT_INVALID: expected list of records")

    books_by_key: dict[tuple[str, str], dict[str, Any]] = {}

    for item in raw:
        sec_id = str(item.get("security_id", "")).strip()
        sym = str(item.get("symbol", "")).strip() or None
        date_str = str(item.get("session_date", "")).strip()
        if not date_str or (not sec_id and not sym):
            continue
        canon_id = sec_id or str(sym)
        b_key = (canon_id, date_str)
        if b_key not in books_by_key:
            books_by_key[b_key] = {
                "security_id": sec_id or canon_id,
                "symbol": sym,
                "session_date": date_str,
                "ask": None,
                "bid": None,
                "book_crossed": False,
                "ambiguous_duplicate": False,
            }
        entry = books_by_key[b_key]
        if sym and not entry["symbol"]:
            entry["symbol"] = sym
        if sec_id and not entry["security_id"]:
            entry["security_id"] = sec_id

        raw_payload = item.get("source_raw_payload") or item.get("raw_payload")
        file_path = item.get("source_file_path") or item.get("file_path")
        source_sha = str(item.get("source_sha256", ""))

        if "ask_price_inr" in item and "bid_price_inr" in item:
            ts_str = item.get("quote_timestamp_ist", "")
            avail_str = item.get("available_at_ist", ts_str)
            ask_q = ExecutablePriceEvidence(
                security_id=entry["security_id"],
                symbol=entry["symbol"],
                price_inr=float(item["ask_price_inr"]),
                quote_timestamp_ist=datetime.fromisoformat(ts_str).astimezone(IST),
                available_at_ist=datetime.fromisoformat(avail_str).astimezone(IST),
                source_sha256=source_sha,
                side="ASK",
                source_raw_payload=raw_payload,
                source_file_path=file_path,
            )
            bid_q = ExecutablePriceEvidence(
                security_id=entry["security_id"],
                symbol=entry["symbol"],
                price_inr=float(item["bid_price_inr"]),
                quote_timestamp_ist=datetime.fromisoformat(ts_str).astimezone(IST),
                available_at_ist=datetime.fromisoformat(avail_str).astimezone(IST),
                source_sha256=source_sha,
                side="BID",
                source_raw_payload=raw_payload,
                source_file_path=file_path,
            )
            if entry["ask"] is not None and (
                abs(entry["ask"].price_inr - ask_q.price_inr) > 1e-9
                or entry["ask"].quote_timestamp_ist != ask_q.quote_timestamp_ist
                or entry["ask"].source_sha256 != ask_q.source_sha256
            ):
                entry["ambiguous_duplicate"] = True
            else:
                entry["ask"] = ask_q

            if entry["bid"] is not None and (
                abs(entry["bid"].price_inr - bid_q.price_inr) > 1e-9
                or entry["bid"].quote_timestamp_ist != bid_q.quote_timestamp_ist
                or entry["bid"].source_sha256 != bid_q.source_sha256
            ):
                entry["ambiguous_duplicate"] = True
            else:
                entry["bid"] = bid_q
        elif "price_inr" in item and "side" in item:
            side = str(item["side"]).upper()
            ts_str = item.get("quote_timestamp_ist", "")
            avail_str = item.get("available_at_ist", ts_str)
            quote = ExecutablePriceEvidence(
                security_id=entry["security_id"],
                symbol=entry["symbol"],
                price_inr=float(item["price_inr"]),
                quote_timestamp_ist=datetime.fromisoformat(ts_str).astimezone(IST),
                available_at_ist=datetime.fromisoformat(avail_str).astimezone(IST),
                source_sha256=source_sha,
                side=side,
                source_raw_payload=raw_payload,
                source_file_path=file_path,
            )
            if side == "ASK":
                if entry["ask"] is not None:
                    if (
                        abs(entry["ask"].price_inr - quote.price_inr) > 1e-9
                        or entry["ask"].quote_timestamp_ist != quote.quote_timestamp_ist
                        or entry["ask"].source_sha256 != quote.source_sha256
                    ):
                        entry["ambiguous_duplicate"] = True
                else:
                    entry["ask"] = quote
            elif side == "BID":
                if entry["bid"] is not None:
                    if (
                        abs(entry["bid"].price_inr - quote.price_inr) > 1e-9
                        or entry["bid"].quote_timestamp_ist != quote.quote_timestamp_ist
                        or entry["bid"].source_sha256 != quote.source_sha256
                    ):
                        entry["ambiguous_duplicate"] = True
                else:
                    entry["bid"] = quote

        # Check crossed book
        if entry["ask"] is not None and entry["bid"] is not None:
            if entry["bid"].price_inr >= entry["ask"].price_inr:
                entry["book_crossed"] = True

    result: dict[tuple[str, str], ExecutableBookEvidence] = {}
    for (canon_id, date_str), data in books_by_key.items():
        book = ExecutableBookEvidence(
            security_id=data["security_id"],
            session_date=data["session_date"],
            symbol=data["symbol"],
            ask=data["ask"],
            bid=data["bid"],
            book_crossed=data["book_crossed"],
            ambiguous_duplicate=data["ambiguous_duplicate"],
        )
        if data["security_id"]:
            result[(str(data["security_id"]), date_str)] = book
        if data["symbol"]:
            result[(str(data["symbol"]), date_str)] = book

    return result


def _pnl_eligibility_status(
    *,
    security_id: str,
    decision_timestamp: datetime,
    maturity_timestamp: datetime | None = None,
    entry: ExecutablePriceEvidence | None,
    exit_: ExecutablePriceEvidence | None,
    entry_book: ExecutableBookEvidence | None = None,
    exit_book: ExecutableBookEvidence | None = None,
) -> str:
    """Refuse trade P&L unless authentic uncrossed executable quotes satisfy all timing and session bounds."""
    if entry is None:
        return "UNKNOWN_NO_EXECUTABLE_ENTRY_PRICE"

    if entry.security_id != security_id:
        return "UNKNOWN_INVALID_EXECUTABLE_ENTRY_EVIDENCE"
    if entry.side != "ASK":
        return "UNKNOWN_INVALID_EXECUTABLE_ENTRY_EVIDENCE"
    if not _is_sha256(entry.source_sha256):
        return "UNKNOWN_INVALID_EXECUTABLE_ENTRY_EVIDENCE"
    if not entry.source_authenticated:
        return "UNKNOWN_SOURCE_UNAUTHENTICATED"
    if not math.isfinite(entry.price_inr):
        return "UNKNOWN_NON_FINITE_PRICE"
    if entry.price_inr <= 0.0:
        return "UNKNOWN_INVALID_EXECUTABLE_ENTRY_EVIDENCE"

    # Timing bounds for entry
    if entry.quote_timestamp_ist.date() != decision_timestamp.date():
        return "UNKNOWN_INVALID_ENTRY_TIMING"
    if entry.quote_timestamp_ist < decision_timestamp:
        return "UNKNOWN_INVALID_EXECUTABLE_ENTRY_EVIDENCE"
    if entry.quote_timestamp_ist.time() >= time(15, 30):
        return "UNKNOWN_INVALID_ENTRY_TIMING"
    if entry.available_at_ist < entry.quote_timestamp_ist or entry.available_at_ist < decision_timestamp:
        return "UNKNOWN_INVALID_ENTRY_TIMING"
    if (entry.available_at_ist - entry.quote_timestamp_ist).total_seconds() > 60.0:
        return "UNKNOWN_INVALID_ENTRY_TIMING"
    if (entry.available_at_ist - decision_timestamp).total_seconds() > 300.0:
        return "UNKNOWN_INVALID_ENTRY_TIMING"

    if entry_book is not None:
        if entry_book.ambiguous_duplicate:
            return "UNKNOWN_AMBIGUOUS_QUOTE_DUPLICATE"
        if entry_book.book_crossed or (entry_book.bid is not None and entry_book.bid.price_inr >= entry.price_inr):
            return "UNKNOWN_CROSSED_OR_EMPTY_BOOK"

    if exit_ is None:
        return "UNKNOWN_NO_EXECUTABLE_EXIT_PRICE"

    if exit_.security_id != security_id:
        return "UNKNOWN_INVALID_EXECUTABLE_EXIT_EVIDENCE"
    if exit_.side != "BID":
        return "UNKNOWN_INVALID_EXECUTABLE_EXIT_EVIDENCE"
    if not _is_sha256(exit_.source_sha256):
        return "UNKNOWN_INVALID_EXECUTABLE_EXIT_EVIDENCE"
    if not exit_.source_authenticated:
        return "UNKNOWN_SOURCE_UNAUTHENTICATED"
    if not math.isfinite(exit_.price_inr):
        return "UNKNOWN_NON_FINITE_PRICE"
    if exit_.price_inr <= 0.0:
        return "UNKNOWN_INVALID_EXECUTABLE_EXIT_EVIDENCE"

    # Timing bounds for exit
    if maturity_timestamp is not None:
        if exit_.quote_timestamp_ist.date() != maturity_timestamp.date():
            return "UNKNOWN_INVALID_EXIT_TIMING_NOT_MATURED"
        if exit_.quote_timestamp_ist < maturity_timestamp:
            return "UNKNOWN_INVALID_EXIT_TIMING_NOT_MATURED"
        if (exit_.available_at_ist - maturity_timestamp).total_seconds() > 360.0:
            return "UNKNOWN_INVALID_EXIT_TIMING_NOT_MATURED"
    else:
        if exit_.quote_timestamp_ist <= entry.quote_timestamp_ist:
            return "UNKNOWN_INVALID_EXIT_TIMING_NOT_MATURED"

    if exit_.quote_timestamp_ist.time() >= time(15, 30):
        return "UNKNOWN_INVALID_EXIT_TIMING_NOT_MATURED"
    if exit_.available_at_ist < exit_.quote_timestamp_ist or exit_.available_at_ist < entry.available_at_ist:
        return "UNKNOWN_INVALID_EXIT_TIMING_NOT_MATURED"
    if (exit_.available_at_ist - exit_.quote_timestamp_ist).total_seconds() > 60.0:
        return "UNKNOWN_INVALID_EXIT_TIMING_NOT_MATURED"

    if exit_book is not None:
        if exit_book.ambiguous_duplicate:
            return "UNKNOWN_AMBIGUOUS_QUOTE_DUPLICATE"
        if exit_book.book_crossed or (exit_book.ask is not None and exit_.price_inr >= exit_book.ask.price_inr):
            return "UNKNOWN_CROSSED_OR_EMPTY_BOOK"

    return "ELIGIBLE_EXECUTABLE_PRICES"


def _replay_identity(
    *, model_dir: Path, model: Fusion2Model, snapshot_root: str
) -> dict[str, Any]:
    """Return the complete immutable input identity required for a replay artifact."""
    manifest_path = model_dir / "fusion2.manifest.json"
    weights_path = model_dir / "fusion2.pt"
    manifest = json.loads(manifest_path.read_text())
    weights_sha256 = _file_sha256(weights_path)
    if manifest.get("files", {}).get("fusion2.pt") != weights_sha256:
        raise ValueError("REPLAY_MODEL_WEIGHTS_HASH_MISMATCH")
    if manifest.get("snapshot_root_sha256") != snapshot_root or model.snapshot_root != snapshot_root:
        raise ValueError("REPLAY_MODEL_SNAPSHOT_IDENTITY_MISMATCH")

    repo_root = Path(__file__).resolve().parents[1]
    revision = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
        check=False,
        capture_output=True,
        text=True,
    )
    if revision.returncode != 0:
        raise RuntimeError("REPLAY_CODE_REVISION_UNAVAILABLE")
    source_paths = (
        Path(__file__).resolve(),
        Path(fusion2_module.__file__).resolve(),
        Path(fusion_m1_module.__file__).resolve(),
        Path(m1_pipeline_module.__file__).resolve(),
    )
    return {
        "model_weights_sha256": weights_sha256,
        "model_manifest_sha256": _file_sha256(manifest_path),
        "model_manifest": manifest,
        "normalizers_sha256": _canonical_sha256(manifest["normalizers"]),
        "dataset_snapshot_root_sha256": snapshot_root,
        "frozen_decision_policy": FROZEN_REFERENCE_POLICY,
        "frozen_decision_policy_sha256": _canonical_sha256(FROZEN_REFERENCE_POLICY),
        "code_revision": {
            "git_head": revision.stdout.strip(),
            "source_files_sha256": {
                str(path.relative_to(repo_root)): _file_sha256(path)
                for path in source_paths
            },
        },
    }


@dataclass(frozen=True, slots=True)
class DecisionSlotRecord:
    session_date: str
    decision_timestamp_ist: str
    symbol: str
    security_id: str
    eligible: bool
    eligibility_reason: str
    forecast_valid: bool
    abstention_reason: str | None
    expected_reference_return_bps: float | None
    q10_bps: float | None
    q50_bps: float | None
    q90_bps: float | None
    adverse_probability: float | None
    uncertainty_bps: float | None
    forecast_reference_timestamp_ist: str | None
    forecast_reference_inr: float | None
    matured: bool
    outcome_reference_timestamp_ist: str | None
    outcome_reference_inr: float | None
    observed_reference_return_bps: float | None
    censored_reason: str | None
    expected_error_bps: float | None
    q10_pinball: float | None
    q50_pinball: float | None
    q90_pinball: float | None
    is_adverse: bool | None
    reference_policy_selected: bool
    trade_pnl_eligibility: str
    hypothetical_trade_return_bps: float | None = None
    hypothetical_entry_price_inr: float | None = None
    hypothetical_exit_price_inr: float | None = None
    hypothetical_gross_return_bps: float | None = None
    hypothetical_net_return_bps: float | None = None
    hypothetical_fees_inr: float | None = None
    hypothetical_friction_bps: float | None = None
    entry_source_sha256: str | None = None
    exit_source_sha256: str | None = None
    entry_source_byte_length: int | None = None
    exit_source_byte_length: int | None = None
    source_authenticity_verified: bool = False
    is_guaranteed_fill: bool = False
    execution_basis: str = "HYPOTHETICAL_EXECUTION_REFERENCE"
    actual_portfolio_equity_status: str = "UNKNOWN_NO_PORTFOLIO_LEDGER"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _pinball_loss(outcome: float, prediction: float, quantile: float) -> float:
    err = outcome - prediction
    return max(quantile * err, (quantile - 1.0) * err)


def run_fusion2_simulation(
    *,
    hdd_root: Path,
    model_dir: Path,
    partition: str = "calibration",
    reference_policy: bool = True,
    executable_evidence: Mapping[tuple[str, str], ExecutableBookEvidence | ExecutablePriceEvidence] | None = None,
) -> dict[str, Any]:
    """Execute chronological historical market simulation with strict causal boundaries."""
    total_start_time = clock.perf_counter()

    # 1. Storage & Fail-Closed Preconditions
    resolved_root = hdd_root.resolve()
    if not str(resolved_root).startswith("/Volumes/"):
        raise RuntimeError("FAIL_CLOSED: hdd_root must reside on a mounted /Volumes/ filesystem")
    if not resolved_root.is_dir():
        raise RuntimeError(f"FAIL_CLOSED: hdd_root {resolved_root} is not an accessible directory")

    # 2. Cryptographic Model Verification
    if not model_dir.is_dir():
        raise RuntimeError(f"FAIL_CLOSED: model directory {model_dir} does not exist")
    model = Fusion2Model.load(model_dir)

    # 3. Verified Historical Dataset Loading
    bars_load_start = clock.perf_counter()
    bars, universe, snapshot_root = load_verified_hdd_bars(resolved_root)
    bars_load_time = clock.perf_counter() - bars_load_start

    if snapshot_root != model.snapshot_root:
        raise ValueError(f"SNAPSHOT_ROOT_MISMATCH: dataset {snapshot_root} != model {model.snapshot_root}")
    replay_identity = _replay_identity(
        model_dir=model_dir, model=model, snapshot_root=snapshot_root
    )

    # 4. Partition Definition and Temporal Boundaries
    all_dates = sorted({d for s in bars for d in bars[s]})
    if partition == "calibration":
        selected_dates = [d for d in all_dates if CALIBRATION_START_DATE <= d <= CALIBRATION_END_DATE]
    elif partition == "train":
        selected_dates = [d for d in all_dates if TRAIN_START_DATE <= d <= TRAIN_END_DATE]
    elif partition == "all_dev":
        selected_dates = [d for d in all_dates if TRAIN_START_DATE <= d <= CALIBRATION_END_DATE]
    else:
        raise ValueError(f"Unknown partition: {partition}")

    # Ensure test holdout is never breached
    for d in selected_dates:
        if d >= TEST_HOLDOUT_START_DATE:
            raise RuntimeError(f"CRITICAL_SAFETY_BREACH: date {d} breaches TEST_HOLDOUT_START_DATE {TEST_HOLDOUT_START_DATE}")

    symbols = model.symbols
    date_to_next: dict[str, str | None] = {}
    for idx, d in enumerate(all_dates):
        date_to_next[d] = all_dates[idx + 1] if idx + 1 < len(all_dates) else None

    # Baseline return benchmark: unconditional train mean return (from model manifest normalizers)
    unconditional_train_mean_bps = float(model.normalizers.target.mean[0])

    # 5. Chronological Simulation Loop
    decision_records: list[DecisionSlotRecord] = []
    session_diagnostics: list[dict[str, Any]] = []
    symbol_diagnostics: dict[str, dict[str, Any]] = {
        s: {
            "symbol": s,
            "security_id": model.security_ids[s],
            "total_slots": 0,
            "forecasts_count": 0,
            "matured_count": 0,
            "abstentions": defaultdict(int),
            "censored": defaultdict(int),
            "actual_returns_bps": [],
            "expected_forecasts_bps": [],
            "q10_forecasts_bps": [],
            "q50_forecasts_bps": [],
            "q90_forecasts_bps": [],
            "adverse_probs": [],
        }
        for s in symbols
    }

    # Top-1 remains a forecast-reference ranking only. It never authorizes a trade.
    reference_policy_selections: list[dict[str, str]] = []

    inference_times_ms: list[float] = []
    total_inferences = 0

    print("=" * 80)
    print("ALPHA GRID FUSION 2.0 HISTORICAL MARKET SIMULATION")
    print("=" * 80)
    print(f"Model Version:     {model.metadata.get('model_version', FUSION2_MODEL_VERSION)}")
    print(f"Architecture:      {model.metadata.get('architecture', {}).get('name', 'residual_tcn_masked_cross_sectional_gated_fusion')}")
    print(f"Parameters:        {model.parameter_count():,} FP32")
    print(f"Snapshot Merkle:   {snapshot_root}")
    print(f"Replay Partition:  {partition} ({selected_dates[0]} to {selected_dates[-1]})")
    print(f"Replay Sessions:   {len(selected_dates)} regular trading sessions")
    print(f"Universe Size:     {len(symbols)} eligible equities (5 reserved holdouts locked)")
    print("Decision Point:    14:45 IST (Strictly using bars <= 14:44 IST)")
    print(f"Horizon Target:    {FUSION2_TARGET}")
    print("=" * 80)

    for session_idx, d_str in enumerate(selected_dates):
        decision_dt = datetime.combine(datetime.fromisoformat(d_str).date(), time(14, 45), tzinfo=IST)
        next_session_date = date_to_next.get(d_str)

        # 5a. Reveal ONLY completed past candles up to 14:44 IST on date d_str
        valid_symbol_data: dict[str, tuple[np.ndarray, tuple[float, float, float, float, float], float]] = {}
        slot_metadata: dict[str, dict[str, Any]] = {}

        for sym in symbols:
            diag = symbol_diagnostics[sym]
            diag["total_slots"] += 1

            meta: dict[str, Any] = {
                "symbol": sym,
                "eligible": True,
                "eligibility_reason": "ELIGIBLE",
                "base_seq": None,
                "tabular": None,
                "entry_close": None,
            }

            # Check ex-dates and special sessions
            if d_str in CORPORATE_ACTION_EX_DATES.get(sym, set()):
                meta["eligible"] = False
                meta["eligibility_reason"] = "INELIGIBLE_CORPORATE_ACTION_EX_DATE"
                diag["abstentions"]["INELIGIBLE_CORPORATE_ACTION_EX_DATE"] += 1
                slot_metadata[sym] = meta
                continue

            if d_str in SPECIAL_DR_DATES:
                meta["eligible"] = False
                meta["eligibility_reason"] = "INELIGIBLE_SPECIAL_DR_SESSION"
                diag["abstentions"]["INELIGIBLE_SPECIAL_DR_SESSION"] += 1
                slot_metadata[sym] = meta
                continue

            # Visible candles strictly up to 14:44 IST
            raw_day = bars.get(sym, {}).get(d_str, {})
            visible_day = {t: b for t, b in raw_day.items() if t <= time(14, 44)}

            base = _causal_sequence(visible_day)
            if base is None:
                meta["eligible"] = False
                meta["eligibility_reason"] = "INSUFFICIENT_BARS_FOR_SEQUENCE"
                diag["abstentions"]["INSUFFICIENT_BARS_FOR_SEQUENCE"] += 1
                slot_metadata[sym] = meta
                continue

            tabular, feat_reason = calculate_features_single(sym, decision_dt, visible_day)
            if tabular is None or feat_reason is not None:
                meta["eligible"] = False
                meta["eligibility_reason"] = f"TABULAR_FEATURE_UNAVAILABLE:{feat_reason}"
                diag["abstentions"][f"TABULAR_FEATURE_UNAVAILABLE:{feat_reason}"] += 1
                slot_metadata[sym] = meta
                continue

            entry_bar = visible_day.get(REFERENCE_TIME)
            if entry_bar is None or float(entry_bar["c"]) <= 0.0:
                meta["eligible"] = False
                meta["eligibility_reason"] = "MISSING_ENTRY_REFERENCE_CANDLE"
                diag["abstentions"]["MISSING_ENTRY_REFERENCE_CANDLE"] += 1
                slot_metadata[sym] = meta
                continue

            entry_close = float(entry_bar["c"])
            meta["base_seq"] = base
            meta["tabular"] = tabular
            meta["entry_close"] = entry_close
            valid_symbol_data[sym] = (multiscale_temporal_features(base), tabular, entry_close)
            slot_metadata[sym] = meta

        # 5b. Synchronize cross-stock observations for date d_str (without future leakage)
        cross_section = np.zeros((len(symbols), len(FEATURE_NAMES)), dtype=np.float64)
        cross_mask = np.zeros(len(symbols), dtype=np.bool_)

        for s_idx, sym in enumerate(symbols):
            if sym in valid_symbol_data:
                cross_section[s_idx] = valid_symbol_data[sym][1]
                cross_mask[s_idx] = True

        # 5c. Construct Fusion 2.0 batch inference requests
        batch_requests: list[Fusion2InferenceRequest] = []
        batch_request_symbols: list[str] = []

        for sym in symbols:
            if sym in valid_symbol_data:
                temp_feats, tab_feats, _ = valid_symbol_data[sym]
                batch_requests.append(
                    Fusion2InferenceRequest(
                        symbol=sym,
                        security_id=model.security_ids[sym],
                        decision_timestamp=decision_dt,
                        temporal=temp_feats,
                        tabular=tab_feats,
                        cross_section=cross_section.copy(),
                        cross_mask=cross_mask.copy(),
                        source_snapshot_root=model.snapshot_root,
                        source_provenance="HASH_VERIFIED_HISTORICAL_DEVELOPMENT",
                        data_quality_status="VERIFIED",
                    )
                )
                batch_request_symbols.append(sym)

        # 5d. Execute Batch Model Inference
        batch_forecasts: dict[str, Fusion2Forecast] = {}
        if batch_requests:
            inf_start = clock.perf_counter()
            predictions = predict_batch(model, batch_requests)
            inf_elapsed_ms = (clock.perf_counter() - inf_start) * 1000.0
            inference_times_ms.append(inf_elapsed_ms)
            total_inferences += len(batch_requests)

            for sym, forecast in zip(batch_request_symbols, predictions, strict=True):
                batch_forecasts[sym] = forecast

        # Freeze this session's reference-policy selection before examining outcomes.
        selected_symbol: str | None = None
        if reference_policy:
            positive_forecasts = [
                (sym, forecast.expected_reference_return_bps)
                for sym, forecast in batch_forecasts.items()
                if forecast.valid and forecast.expected_reference_return_bps is not None
                and forecast.expected_reference_return_bps > 0.0
            ]
            if positive_forecasts:
                selected_symbol = max(positive_forecasts, key=lambda item: item[1])[0]
                reference_policy_selections.append(
                    {"session_date": d_str, "symbol": selected_symbol}
                )

        # Advance simulated clock only for forecast-reference outcome evaluation.

        for sym in symbols:
            meta = slot_metadata[sym]
            diag = symbol_diagnostics[sym]

            if not meta["eligible"] or sym not in batch_forecasts:
                record = DecisionSlotRecord(
                    session_date=d_str,
                    decision_timestamp_ist=decision_dt.isoformat(),
                    symbol=sym,
                    security_id=model.security_ids[sym],
                    eligible=False,
                    eligibility_reason=meta["eligibility_reason"],
                    forecast_valid=False,
                    abstention_reason=meta["eligibility_reason"],
                    expected_reference_return_bps=None,
                    q10_bps=None,
                    q50_bps=None,
                    q90_bps=None,
                    adverse_probability=None,
                    uncertainty_bps=None,
                    forecast_reference_timestamp_ist=None,
                    forecast_reference_inr=None,
                    matured=False,
                    outcome_reference_timestamp_ist=None,
                    outcome_reference_inr=None,
                    observed_reference_return_bps=None,
                    censored_reason=None,
                    expected_error_bps=None,
                    q10_pinball=None,
                    q50_pinball=None,
                    q90_pinball=None,
                    is_adverse=None,
                    reference_policy_selected=False,
                    trade_pnl_eligibility="NOT_EVALUATED_NO_VALID_FORECAST",
                )
                decision_records.append(record)
                continue

            fc = batch_forecasts[sym]
            entry_close = meta["entry_close"]

            if not fc.valid or fc.expected_reference_return_bps is None:
                record = DecisionSlotRecord(
                    session_date=d_str,
                    decision_timestamp_ist=decision_dt.isoformat(),
                    symbol=sym,
                    security_id=model.security_ids[sym],
                    eligible=True,
                    eligibility_reason="ELIGIBLE",
                    forecast_valid=False,
                    abstention_reason=fc.abstention_reason,
                    expected_reference_return_bps=None,
                    q10_bps=None,
                    q50_bps=None,
                    q90_bps=None,
                    adverse_probability=None,
                    uncertainty_bps=None,
                    forecast_reference_timestamp_ist=decision_dt.replace(
                        hour=14, minute=44, second=0, microsecond=0
                    ).isoformat(),
                    forecast_reference_inr=entry_close,
                    matured=False,
                    outcome_reference_timestamp_ist=None,
                    outcome_reference_inr=None,
                    observed_reference_return_bps=None,
                    censored_reason=None,
                    expected_error_bps=None,
                    q10_pinball=None,
                    q50_pinball=None,
                    q90_pinball=None,
                    is_adverse=None,
                    reference_policy_selected=False,
                    trade_pnl_eligibility="NOT_EVALUATED_NO_VALID_FORECAST",
                )
                diag["abstentions"][fc.abstention_reason or "UNKNOWN_FORECAST_ABSTENTION"] += 1
                decision_records.append(record)
                continue

            diag["forecasts_count"] += 1

            # 5f. Evaluate Outcome Maturity
            matured = False
            censored_reason = None
            exit_close = None
            observed_return_bps = None
            exp_err = None
            p_q10 = None
            p_q50 = None
            p_q90 = None
            is_adverse = None

            if next_session_date is None:
                censored_reason = "FINAL_SESSION_IN_REPLAY_NO_SUBSEQUENT_DATE"
                diag["censored"]["FINAL_SESSION_IN_REPLAY_NO_SUBSEQUENT_DATE"] += 1
            else:
                days_gap = (datetime.fromisoformat(next_session_date) - datetime.fromisoformat(d_str)).days
                if days_gap > 5:
                    censored_reason = f"CALENDAR_GAP_EXCEEDED:{days_gap}_DAYS"
                    diag["censored"]["CALENDAR_GAP_EXCEEDED"] += 1
                elif next_session_date in CORPORATE_ACTION_EX_DATES.get(sym, set()):
                    censored_reason = "EXIT_DATE_CORPORATE_ACTION_EX_DATE"
                    diag["censored"]["EXIT_DATE_CORPORATE_ACTION_EX_DATE"] += 1
                else:
                    next_day_bars = bars.get(sym, {}).get(next_session_date, {})
                    exit_bar = next_day_bars.get(REFERENCE_TIME)
                    if exit_bar is None or float(exit_bar["c"]) <= 0.0:
                        censored_reason = "MISSING_EXIT_REFERENCE_CANDLE"
                        diag["censored"]["MISSING_EXIT_REFERENCE_CANDLE"] += 1
                    else:
                        exit_close = float(exit_bar["c"])
                        observed_return_bps = (exit_close / entry_close - 1.0) * 10_000.0
                        matured = True
                        diag["matured_count"] += 1
                        diag["actual_returns_bps"].append(observed_return_bps)
                        diag["expected_forecasts_bps"].append(fc.expected_reference_return_bps)
                        diag["q10_forecasts_bps"].append(fc.q10_bps)
                        diag["q50_forecasts_bps"].append(fc.q50_bps)
                        diag["q90_forecasts_bps"].append(fc.q90_bps)
                        diag["adverse_probs"].append(fc.adverse_probability)

                        exp_err = abs(observed_return_bps - fc.expected_reference_return_bps)
                        p_q10 = _pinball_loss(observed_return_bps, fc.q10_bps, 0.10)
                        p_q50 = _pinball_loss(observed_return_bps, fc.q50_bps, 0.50)
                        p_q90 = _pinball_loss(observed_return_bps, fc.q90_bps, 0.90)
                        is_adverse = observed_return_bps < FUSION2_ADVERSE_THRESHOLD_BPS

            # Evaluate executable price evidence if available
            entry_evidence: ExecutablePriceEvidence | None = None
            exit_evidence: ExecutablePriceEvidence | None = None
            entry_book: ExecutableBookEvidence | None = None
            exit_book: ExecutableBookEvidence | None = None

            if executable_evidence is not None:
                sec_id = model.security_ids[sym]
                entry_item = executable_evidence.get((sym, d_str)) or executable_evidence.get((sec_id, d_str))
                if isinstance(entry_item, ExecutableBookEvidence):
                    entry_book = entry_item
                    entry_evidence = entry_item.ask
                elif isinstance(entry_item, ExecutablePriceEvidence):
                    entry_evidence = entry_item

                if next_session_date is not None:
                    exit_item = executable_evidence.get((sym, next_session_date)) or executable_evidence.get((sec_id, next_session_date))
                    if isinstance(exit_item, ExecutableBookEvidence):
                        exit_book = exit_item
                        exit_evidence = exit_item.bid
                    elif isinstance(exit_item, ExecutablePriceEvidence):
                        exit_evidence = exit_item

            maturity_dt = (
                datetime.combine(
                    datetime.fromisoformat(next_session_date).date(),
                    time(14, 44),
                    tzinfo=IST,
                )
                if next_session_date is not None
                else None
            )

            pnl_eligibility = _pnl_eligibility_status(
                security_id=model.security_ids[sym],
                decision_timestamp=decision_dt,
                maturity_timestamp=maturity_dt,
                entry=entry_evidence,
                exit_=exit_evidence,
                entry_book=entry_book,
                exit_book=exit_book,
            )

            hypo_entry_inr: float | None = None
            hypo_exit_inr: float | None = None
            hypo_gross_bps: float | None = None
            hypo_net_bps: float | None = None
            hypo_trade_return_bps: float | None = None
            hypo_fees_inr: float | None = None
            hypo_friction_bps: float | None = None

            if (
                pnl_eligibility == "ELIGIBLE_EXECUTABLE_PRICES"
                and entry_evidence is not None
                and exit_evidence is not None
            ):
                p_buy = Decimal(str(entry_evidence.price_inr))
                p_sell = Decimal(str(exit_evidence.price_inr))
                ref_shares = int(MAX_REFERENCE_NOTIONAL // p_buy) if p_buy > Decimal("0") else 0
                if ref_shares < 1:
                    pnl_eligibility = "UNKNOWN_UNAFFORDABLE_CAPITAL_LIMIT"
                    hypo_entry_inr = None
                    hypo_exit_inr = None
                    hypo_gross_bps = None
                    hypo_net_bps = None
                    hypo_trade_return_bps = None
                    hypo_fees_inr = None
                    hypo_friction_bps = None
                else:
                    notional_buy = p_buy * ref_shares
                    notional_sell = p_sell * ref_shares
                    fee_dict = published_overnight_fees(notional_buy, notional_sell)
                    fee_total = Decimal(fee_dict["total"])
                    friction = (notional_buy * FRICTION_BPS / Decimal("10000")).quantize(Decimal("0.01"))
                    net_inr = notional_sell - notional_buy - fee_total - friction
                    hypo_entry_inr = float(p_buy)
                    hypo_exit_inr = float(p_sell)
                    hypo_gross_bps = round(float((p_sell / p_buy - Decimal("1.0")) * Decimal("10000")), 4)
                    hypo_net_bps = float(round((net_inr / notional_buy) * Decimal("10000"), 4))
                    hypo_fees_inr = float(fee_total)
                    hypo_friction_bps = float(FRICTION_BPS)
                    hypo_trade_return_bps = hypo_net_bps

            record = DecisionSlotRecord(
                session_date=d_str,
                decision_timestamp_ist=decision_dt.isoformat(),
                symbol=sym,
                security_id=model.security_ids[sym],
                eligible=True,
                eligibility_reason="ELIGIBLE",
                forecast_valid=True,
                abstention_reason=None,
                expected_reference_return_bps=fc.expected_reference_return_bps,
                q10_bps=fc.q10_bps,
                q50_bps=fc.q50_bps,
                q90_bps=fc.q90_bps,
                adverse_probability=fc.adverse_probability,
                uncertainty_bps=fc.uncertainty_bps,
                forecast_reference_timestamp_ist=decision_dt.replace(
                    hour=14, minute=44, second=0, microsecond=0
                ).isoformat(),
                forecast_reference_inr=entry_close,
                matured=matured,
                outcome_reference_timestamp_ist=(
                    maturity_dt.isoformat()
                    if matured and maturity_dt is not None
                    else None
                ),
                outcome_reference_inr=exit_close,
                observed_reference_return_bps=observed_return_bps,
                censored_reason=censored_reason,
                expected_error_bps=exp_err,
                q10_pinball=p_q10,
                q50_pinball=p_q50,
                q90_pinball=p_q90,
                is_adverse=is_adverse,
                reference_policy_selected=sym == selected_symbol,
                trade_pnl_eligibility=pnl_eligibility,
                hypothetical_trade_return_bps=hypo_trade_return_bps,
                hypothetical_entry_price_inr=hypo_entry_inr,
                hypothetical_exit_price_inr=hypo_exit_inr,
                hypothetical_gross_return_bps=hypo_gross_bps,
                hypothetical_net_return_bps=hypo_net_bps,
                hypothetical_fees_inr=hypo_fees_inr,
                hypothetical_friction_bps=hypo_friction_bps,
                entry_source_sha256=entry_evidence.source_sha256 if entry_evidence else None,
                exit_source_sha256=exit_evidence.source_sha256 if exit_evidence else None,
                entry_source_byte_length=entry_evidence.source_byte_length if entry_evidence else None,
                exit_source_byte_length=exit_evidence.source_byte_length if exit_evidence else None,
                source_authenticity_verified=(
                    bool(entry_evidence.source_authenticated and exit_evidence.source_authenticated)
                    if entry_evidence and exit_evidence
                    else False
                ),
                is_guaranteed_fill=False,
                execution_basis="HYPOTHETICAL_EXECUTION_REFERENCE",
                actual_portfolio_equity_status="UNKNOWN_NO_PORTFOLIO_LEDGER",
            )
            decision_records.append(record)

        # Session summary diagnostics
        matured_this_session = [r for r in decision_records[-len(symbols):] if r.matured]
        if matured_this_session:
            s_actuals = [r.observed_reference_return_bps for r in matured_this_session]
            s_preds = [r.expected_reference_return_bps for r in matured_this_session]
            s_maes = [r.expected_error_bps for r in matured_this_session]
            session_diagnostics.append({
                "session_date": d_str,
                "eligible_forecasts": len(matured_this_session),
                "mean_observed_reference_return_bps": float(np.mean(s_actuals)),
                "mean_predicted_reference_return_bps": float(np.mean(s_preds)),
                "session_mae_bps": float(np.mean(s_maes)),
                "session_dispersion_bps": float(np.std(s_actuals)),
                "adverse_occurrences": sum(1 for r in matured_this_session if r.is_adverse),
            })

    # 6. Global Metrics Aggregation
    matured_all = [r for r in decision_records if r.matured]
    valid_forecasts = [r for r in decision_records if r.forecast_valid]
    abstentions = [r for r in decision_records if not r.forecast_valid]
    censored_records = [r for r in decision_records if r.forecast_valid and not r.matured]

    all_actuals = np.array([r.observed_reference_return_bps for r in matured_all], dtype=np.float64)
    all_expected = np.array([r.expected_reference_return_bps for r in matured_all], dtype=np.float64)
    all_q10 = np.array([r.q10_bps for r in matured_all], dtype=np.float64)
    all_q50 = np.array([r.q50_bps for r in matured_all], dtype=np.float64)
    all_q90 = np.array([r.q90_bps for r in matured_all], dtype=np.float64)
    all_adverse_prob = np.array([r.adverse_probability for r in matured_all], dtype=np.float64)
    all_is_adverse = (all_actuals < FUSION2_ADVERSE_THRESHOLD_BPS).astype(np.float64)

    # Forecasting error metrics
    fusion_mae = float(np.mean(np.abs(all_actuals - all_expected)))
    baseline_train_mean_mae = float(np.mean(np.abs(all_actuals - unconditional_train_mean_bps)))
    baseline_zero_mae = float(np.mean(np.abs(all_actuals - 0.0)))
    fusion_mse = float(np.mean((all_actuals - all_expected) ** 2))
    fusion_rmse = float(np.sqrt(fusion_mse))

    # Correlations
    pearson_r, pearson_p = stats.pearsonr(all_expected, all_actuals)
    spearman_rho, spearman_p = stats.spearmanr(all_expected, all_actuals)

    # Quantile Pinball Losses & Empirical Coverage
    pinball_q10 = float(np.mean([_pinball_loss(y, q, 0.10) for y, q in zip(all_actuals, all_q10, strict=True)]))
    pinball_q50 = float(np.mean([_pinball_loss(y, q, 0.50) for y, q in zip(all_actuals, all_q50, strict=True)]))
    pinball_q90 = float(np.mean([_pinball_loss(y, q, 0.90) for y, q in zip(all_actuals, all_q90, strict=True)]))

    coverage_q10 = float(np.mean(all_actuals <= all_q10))
    coverage_q50 = float(np.mean(all_actuals <= all_q50))
    coverage_q90 = float(np.mean(all_actuals <= all_q90))
    coverage_interval_80 = float(np.mean((all_actuals >= all_q10) & (all_actuals <= all_q90)))

    # Downside / Adverse-Event Calibration
    actual_adverse_rate = float(np.mean(all_is_adverse))
    predicted_adverse_rate_mean = float(np.mean(all_adverse_prob))
    adverse_brier = float(np.mean((all_is_adverse - all_adverse_prob) ** 2))
    null_adverse_brier = float(np.mean((all_is_adverse - actual_adverse_rate) ** 2))
    brier_skill_score = float(1.0 - (adverse_brier / null_adverse_brier)) if null_adverse_brier > 0 else 0.0

    # Uncertainty metrics
    all_uncertainty = (all_q90 - all_q10) / 2.0
    mean_uncertainty = float(np.mean(all_uncertainty))

    # Abstention distribution breakdown
    abstention_counts: dict[str, int] = defaultdict(int)
    for r in abstentions:
        abstention_counts[r.abstention_reason or "UNKNOWN"] += 1

    censored_counts: dict[str, int] = defaultdict(int)
    for r in censored_records:
        censored_counts[r.censored_reason or "UNKNOWN"] += 1

    # Per-symbol breakdown
    per_symbol_summary: dict[str, Any] = {}
    for sym in symbols:
        d = symbol_diagnostics[sym]
        s_acts = np.array(d["actual_returns_bps"], dtype=np.float64)
        s_exps = np.array(d["expected_forecasts_bps"], dtype=np.float64)
        s_q10 = np.array(d["q10_forecasts_bps"], dtype=np.float64)
        s_q50 = np.array(d["q50_forecasts_bps"], dtype=np.float64)
        s_q90 = np.array(d["q90_forecasts_bps"], dtype=np.float64)
        s_adv_p = np.array(d["adverse_probs"], dtype=np.float64)

        if len(s_acts) > 0:
            s_adv_act = (s_acts < FUSION2_ADVERSE_THRESHOLD_BPS).astype(np.float64)
            per_symbol_summary[sym] = {
                "symbol": sym,
                "security_id": d["security_id"],
                "total_slots": d["total_slots"],
                "valid_forecasts": d["forecasts_count"],
                "matured_outcomes": d["matured_count"],
                "observed_mean_reference_return_bps": float(np.mean(s_acts)),
                "predicted_mean_reference_return_bps": float(np.mean(s_exps)),
                "mae_bps": float(np.mean(np.abs(s_acts - s_exps))),
                "baseline_train_mean_mae_bps": float(np.mean(np.abs(s_acts - unconditional_train_mean_bps))),
                "coverage_q10": float(np.mean(s_acts <= s_q10)),
                "coverage_q50": float(np.mean(s_acts <= s_q50)),
                "coverage_q90": float(np.mean(s_acts <= s_q90)),
                "adverse_brier": float(np.mean((s_adv_act - s_adv_p) ** 2)),
                "abstentions_count": sum(d["abstentions"].values()),
                "censored_count": sum(d["censored"].values()),
            }
        else:
            per_symbol_summary[sym] = {
                "symbol": sym,
                "security_id": d["security_id"],
                "total_slots": d["total_slots"],
                "valid_forecasts": 0,
                "matured_outcomes": 0,
                "observed_mean_reference_return_bps": None,
                "predicted_mean_reference_return_bps": None,
                "mae_bps": None,
                "baseline_train_mean_mae_bps": None,
                "coverage_q10": None,
                "coverage_q50": None,
                "coverage_q90": None,
                "adverse_brier": None,
                "abstentions_count": sum(d["abstentions"].values()),
                "censored_count": sum(d["censored"].values()),
            }

    selected_reference_records = [
        record
        for record in decision_records
        if record.reference_policy_selected and record.matured
    ]
    reference_policy_summary = {
        "status": "FORECAST_REFERENCE_ONLY_NOT_TRADE_PNL",
        "selection_rule": FROZEN_REFERENCE_POLICY["selection"],
        "selected_forecast_sessions": len(reference_policy_selections),
        "matured_reference_outcomes": len(selected_reference_records),
        "censored_reference_outcomes": len(reference_policy_selections)
        - len(selected_reference_records),
        "mean_observed_reference_return_bps": (
            float(
                np.mean(
                    [record.observed_reference_return_bps for record in selected_reference_records]
                )
            )
            if selected_reference_records
            else None
        ),
        "not_a_trade_pnl": True,
    }
    eligible_selected = [
        record
        for record in selected_reference_records
        if record.trade_pnl_eligibility == "ELIGIBLE_EXECUTABLE_PRICES"
    ]
    if eligible_selected:
        gross_list = [
            r.hypothetical_gross_return_bps
            for r in eligible_selected
            if r.hypothetical_gross_return_bps is not None
        ]
        net_list = [
            r.hypothetical_net_return_bps
            for r in eligible_selected
            if r.hypothetical_net_return_bps is not None
        ]
        economic_summary = {
            "status": "HYPOTHETICAL_EXECUTION_REFERENCES_EVALUATED",
            "model_approval": "UNAPPROVED_NO_TRADE",
            "is_guaranteed_fill": False,
            "execution_basis": "HYPOTHETICAL_EXECUTION_REFERENCE",
            "disclaimer": (
                "Observed bid/ask quotes used as hypothetical execution references only (ASK entry, BID exit); "
                "not guaranteed fills. Realized execution requires live exchange queue priority and broker fill."
            ),
            "selected_forecast_sessions": len(selected_reference_records),
            "eligible_executable_trades_count": len(eligible_selected),
            "ineligible_or_unknown_trades_count": len(selected_reference_records)
            - len(eligible_selected),
            "mean_hypothetical_gross_return_bps": (
                float(np.mean(gross_list)) if gross_list else None
            ),
            "mean_hypothetical_net_return_bps": (
                float(np.mean(net_list)) if net_list else None
            ),
            "actual_portfolio_equity": None,
        }
    else:
        economic_summary = {
            "status": "UNKNOWN_NO_EXECUTABLE_ENTRY_OR_EXIT_PRICE",
            "model_approval": "UNAPPROVED_NO_TRADE",
            "is_guaranteed_fill": False,
            "execution_basis": "HYPOTHETICAL_EXECUTION_REFERENCE",
            "hypothetical_trade_pnl": None,
            "actual_portfolio_equity": None,
            "reason": (
                "Historical OHLCV reference labels have no independently evidenced executable "
                "entry/exit prices or portfolio ledger. Missing evidence stays UNKNOWN."
            ),
        }

    total_elapsed_seconds = clock.perf_counter() - total_start_time
    mean_batch_latency_ms = float(np.mean(inference_times_ms)) if inference_times_ms else 0.0
    throughput_requests_per_sec = float(total_inferences / (sum(inference_times_ms) / 1000.0)) if inference_times_ms and sum(inference_times_ms) > 0 else 0.0

    summary: dict[str, Any] = {
        "simulation_protocol": REPLAY_PROTOCOL,
        "replay_timestamp_utc": datetime.now(IST).isoformat(),
        "model_version": FUSION2_MODEL_VERSION,
        "schema_version": FUSION2_SCHEMA_VERSION,
        "dataset_snapshot_root_sha256": snapshot_root,
        "replay_identity": replay_identity,
        "partition": partition,
        "start_date": selected_dates[0],
        "end_date": selected_dates[-1],
        "sessions_count": len(selected_dates),
        "universe_size": len(symbols),
        "total_decision_slots": len(decision_records),
        "valid_forecasts_count": len(valid_forecasts),
        "abstentions_count": len(abstentions),
        "matured_outcomes_count": len(matured_all),
        "censored_outcomes_count": len(censored_records),
        "abstention_distribution": dict(sorted(abstention_counts.items(), key=lambda x: x[1], reverse=True)),
        "censored_distribution": dict(sorted(censored_counts.items(), key=lambda x: x[1], reverse=True)),
        "forecasting_accuracy": {
            "observed_mean_reference_return_bps": float(np.mean(all_actuals)),
            "predicted_mean_reference_return_bps": float(np.mean(all_expected)),
            "fusion_expected_mae_bps": fusion_mae,
            "baseline_train_mean_mae_bps": baseline_train_mean_mae,
            "baseline_zero_mae_bps": baseline_zero_mae,
            "mae_reduction_vs_train_mean_bps": float(baseline_train_mean_mae - fusion_mae),
            "mae_reduction_percentage": float((baseline_train_mean_mae - fusion_mae) / baseline_train_mean_mae * 100.0),
            "fusion_rmse_bps": fusion_rmse,
            "pearson_r": float(pearson_r),
            "pearson_p": float(pearson_p),
            "spearman_rho": float(spearman_rho),
            "spearman_p": float(spearman_p),
        },
        "quantile_calibration": {
            "pinball_loss": {
                "q10": pinball_q10,
                "q50": pinball_q50,
                "q90": pinball_q90,
            },
            "empirical_coverage": {
                "below_q10": coverage_q10,
                "below_q50": coverage_q50,
                "below_q90": coverage_q90,
                "interval_q10_q90_80pct": coverage_interval_80,
            },
            "nominal_target": {
                "below_q10": 0.10,
                "below_q50": 0.50,
                "below_q90": 0.90,
                "interval_q10_q90_80pct": 0.80,
            },
        },
        "downside_calibration": {
            "adverse_threshold_bps": FUSION2_ADVERSE_THRESHOLD_BPS,
            "observed_adverse_rate": actual_adverse_rate,
            "predicted_adverse_probability_mean": predicted_adverse_rate_mean,
            "adverse_brier_score": adverse_brier,
            "null_adverse_brier_score": null_adverse_brier,
            "brier_skill_score": brier_skill_score,
        },
        "uncertainty_diagnostics": {
            "mean_quantile_spread_bps": mean_uncertainty,
            "session_mae_std_bps": float(np.std([s["session_mae_bps"] for s in session_diagnostics])) if session_diagnostics else 0.0,
            "session_dispersion_mean_bps": float(np.mean([s["session_dispersion_bps"] for s in session_diagnostics])) if session_diagnostics else 0.0,
        },
        "reference_policy_diagnostic": reference_policy_summary,
        "economic_eligibility": economic_summary,
        "runtime_performance": {
            "bars_load_seconds": bars_load_time,
            "total_elapsed_seconds": total_elapsed_seconds,
            "mean_batch_latency_ms": mean_batch_latency_ms,
            "throughput_requests_per_sec": throughput_requests_per_sec,
            "total_inferences_evaluated": total_inferences,
            "device": "cpu",
        },
    }

    return {
        "summary": summary,
        "decision_records": decision_records,
        "per_symbol_summary": per_symbol_summary,
        "session_diagnostics": session_diagnostics,
    }


def save_replay_artifacts(
    *,
    results: dict[str, Any],
    output_dir: Path,
    mirror_dir: Path | None = None,
) -> dict[str, str]:
    """Persist a new replay artifact without altering any prior replay evidence."""
    if output_dir.exists():
        raise FileExistsError(f"REPLAY_OUTPUT_ALREADY_EXISTS:{output_dir}")
    if mirror_dir is not None and mirror_dir.exists():
        raise FileExistsError(f"REPLAY_MIRROR_ALREADY_EXISTS:{mirror_dir}")
    output_dir.mkdir(parents=True, exist_ok=False)
    summary = results["summary"]
    records = results["decision_records"]
    symbol_sum = results["per_symbol_summary"]
    session_diag = results["session_diagnostics"]

    # 1. Summary JSON
    summary_path = output_dir / "replay_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, sort_keys=True))

    # 2. JSONL Forecasts & Outcomes
    jsonl_path = output_dir / "forecasts_and_outcomes.jsonl"
    with open(jsonl_path, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r.to_dict()) + "\n")

    # 3. Per-stock diagnostics
    stock_path = output_dir / "per_stock_diagnostics.json"
    stock_path.write_text(json.dumps(symbol_sum, indent=2, sort_keys=True))

    # 4. Per-session diagnostics
    session_path = output_dir / "per_session_diagnostics.json"
    session_path.write_text(json.dumps(session_diag, indent=2, sort_keys=True))

    # 5. Reproducibility metadata
    hashes = {
        item.name: hashlib.sha256(item.read_bytes()).hexdigest()
        for item in (summary_path, jsonl_path, stock_path, session_path)
    }
    reproducibility = {
        "protocol": REPLAY_PROTOCOL,
        "created_at_utc": datetime.now(IST).isoformat(),
        "replay_identity": summary["replay_identity"],
        "files": hashes,
    }
    repro_path = output_dir / "reproducibility.json"
    repro_path.write_text(json.dumps(reproducibility, indent=2, sort_keys=True))

    # Mirror to repo if provided
    if mirror_dir is not None:
        mirror_dir.mkdir(parents=True, exist_ok=True)
        (mirror_dir / "replay_summary.json").write_text(summary_path.read_text())
        (mirror_dir / "per_stock_diagnostics.json").write_text(stock_path.read_text())
        (mirror_dir / "per_session_diagnostics.json").write_text(session_path.read_text())
        (mirror_dir / "reproducibility.json").write_text(repro_path.read_text())
        # Sample first 200 records in mirror JSONL to keep repository lightweight
        with open(mirror_dir / "forecasts_and_outcomes.sample.jsonl", "w", encoding="utf-8") as f:
            for r in records[:200]:
                f.write(json.dumps(r.to_dict()) + "\n")

    return hashes


def main() -> int:
    parser = argparse.ArgumentParser(description="Alpha Grid Fusion 2.0 Forecast-Reference Replay")
    parser.add_argument("--hdd-root", type=Path, default=DEFAULT_HDD_ROOT)
    parser.add_argument("--model-dir", type=Path, default=DEFAULT_MODEL_DIR)
    parser.add_argument("--partition", choices=["calibration", "train", "all_dev"], default="calibration")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--mirror-dir", type=Path, default=DEFAULT_MIRROR_DIR)
    parser.add_argument(
        "--no-reference-policy",
        action="store_true",
        help="Disable the frozen forecast-reference selection diagnostic",
    )
    parser.add_argument(
        "--quote-evidence-file",
        type=Path,
        default=None,
        help="Optional path to JSON file containing verified timestamped quote evidence",
    )
    args = parser.parse_args()

    executable_evidence = None
    if args.quote_evidence_file:
        executable_evidence = load_executable_evidence_json(args.quote_evidence_file)

    try:
        results = run_fusion2_simulation(
            hdd_root=args.hdd_root,
            model_dir=args.model_dir,
            partition=args.partition,
            reference_policy=not args.no_reference_policy,
            executable_evidence=executable_evidence,
        )
    except Exception as exc:
        print(f"\n[!] REPLAY_EXECUTION_BLOCKED: {exc}", file=sys.stderr)
        return 2

    save_replay_artifacts(
        results=results,
        output_dir=args.output_dir,
        mirror_dir=args.mirror_dir,
    )

    s = results["summary"]
    fa = s["forecasting_accuracy"]
    qc = s["quantile_calibration"]
    dc = s["downside_calibration"]
    rp = s["reference_policy_diagnostic"]
    ee = s["economic_eligibility"]

    print("\n" + "=" * 80)
    print("FUSION 2.0 REPLAY EXECUTION SUMMARY")
    print("=" * 80)
    print(f"Replay Period:         {s['start_date']} to {s['end_date']} ({s['sessions_count']} sessions)")
    print(f"Total Decision Slots:  {s['total_decision_slots']:,}")
    print(f"Valid Forecasts:       {s['valid_forecasts_count']:,}")
    print(f"Matured Outcomes:      {s['matured_outcomes_count']:,}")
    print(f"Abstentions:           {s['abstentions_count']:,}")
    print(f"Censored Outcomes:     {s['censored_outcomes_count']:,}")
    print("-" * 80)
    print("FORECAST ACCURACY VS BASELINES:")
    print(f"  Fusion Expected MAE: {fa['fusion_expected_mae_bps']:.2f} bps")
    print(f"  Train Mean Baseline: {fa['baseline_train_mean_mae_bps']:.2f} bps")
    print(f"  Zero Baseline MAE:   {fa['baseline_zero_mae_bps']:.2f} bps")
    print(f"  MAE Reduction:       {fa['mae_reduction_vs_train_mean_bps']:.2f} bps ({fa['mae_reduction_percentage']:.2f}%)")
    print(f"  Pearson r:           {fa['pearson_r']:.4f} (p = {fa['pearson_p']:.2e})")
    print(f"  Spearman rho:        {fa['spearman_rho']:.4f} (p = {fa['spearman_p']:.2e})")
    print("-" * 80)
    print("QUANTILE CALIBRATION & PINBALL LOSS:")
    print(f"  q10 Pinball: {qc['pinball_loss']['q10']:.2f} bps  | Coverage: {qc['empirical_coverage']['below_q10']*100:.2f}% (Nominal 10.0%)")
    print(f"  q50 Pinball: {qc['pinball_loss']['q50']:.2f} bps  | Coverage: {qc['empirical_coverage']['below_q50']*100:.2f}% (Nominal 50.0%)")
    print(f"  q90 Pinball: {qc['pinball_loss']['q90']:.2f} bps  | Coverage: {qc['empirical_coverage']['below_q90']*100:.2f}% (Nominal 90.0%)")
    print(f"  80% Interval Coverage: {qc['empirical_coverage']['interval_q10_q90_80pct']*100:.2f}% (Nominal 80.0%)")
    print("-" * 80)
    print("DOWNSIDE CALIBRATION (R < -25 bps):")
    print(f"  Adverse Event Rate:  {dc['observed_adverse_rate']*100:.2f}%")
    print(f"  Predicted Rate Mean: {dc['predicted_adverse_probability_mean']*100:.2f}%")
    print(f"  Adverse Brier Score: {dc['adverse_brier_score']:.4f} (Null: {dc['null_adverse_brier_score']:.4f})")
    print(f"  Brier Skill Score:   {dc['brier_skill_score']*100:.2f}%")
    print("-" * 80)
    print("FROZEN FORECAST-REFERENCE DIAGNOSTIC:")
    print(f"  Selected Forecasts:  {rp['selected_forecast_sessions']}")
    print(f"  Matured References:  {rp['matured_reference_outcomes']}")
    print(f"  Mean Reference Ret.: {rp['mean_observed_reference_return_bps']}")
    print(f"  Trade P&L Status:    {ee['status']}")
    print(f"  Portfolio Equity:    {ee['actual_portfolio_equity']}")
    print("-" * 80)
    print("PERFORMANCE & PROVENANCE:")
    print(f"  Total Runtime:       {s['runtime_performance']['total_elapsed_seconds']:.2f}s")
    print(f"  Batch Latency:       {s['runtime_performance']['mean_batch_latency_ms']:.2f} ms")
    print(f"  Throughput:          {s['runtime_performance']['throughput_requests_per_sec']:.1f} req/s")
    print(f"  Output Artifacts:    {args.output_dir}")
    print("=" * 80)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
