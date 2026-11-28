"""Private, non-actionable diagnostics for research-model predictions.

This module deliberately has no dependency on simulation ledgers, PaperOrder, or
broker code.  Its only output is ``.local/offline-dev/ml-diagnostics.jsonl``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import fcntl
import json
import os
from pathlib import Path
import stat
from typing import Any, Literal


PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_ML_DIAGNOSTICS_PATH = PROJECT_ROOT / ".local/offline-dev/ml-diagnostics.jsonl"


class MlDiagnosticLogger:
    """Append model observations to a ledger that cannot be mistaken for orders."""

    def __init__(self, path: Path = DEFAULT_ML_DIAGNOSTICS_PATH) -> None:
        self.path = path.resolve()
        if self.path.name != "ml-diagnostics.jsonl":
            raise ValueError("diagnostic ledger must be named ml-diagnostics.jsonl")

    def append(
        self,
        *,
        model: str,
        model_version: str,
        symbol: str,
        predicted_direction: Literal["BUY", "SELL", "NEUTRAL", "ABSTAIN"],
        expected_gross_return: float | Decimal | None,
        source_signal: str | None = None,
        signal_time: str | None = None,
    ) -> dict[str, Any]:
        """Durably append one diagnostics-only record.

        ``expected_gross_return`` is expressed in basis points when it exists.
        A missing M1 payoff estimate remains ``null``; this logger never invents
        an expected return from a class probability.
        """
        timestamp = datetime.now(timezone.utc).isoformat()
        record = {
            "schema_version": "alpha-grid-ml-diagnostics-v1",
            "timestamp": timestamp,
            "signal_time": signal_time or timestamp,
            "actionable": False,
            "status": "DIAGNOSTIC_ONLY",
            "model": model,
            "model_version": model_version,
            "symbol": symbol,
            "predicted_direction": predicted_direction,
            "expected_gross_return": (
                float(expected_gross_return) if expected_gross_return is not None else None
            ),
            "expected_gross_return_unit": "BPS",
            "source_signal": source_signal,
        }
        encoded = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(
            self.path,
            os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError("diagnostic ledger is not a private regular file")
            fcntl.flock(fd, fcntl.LOCK_EX)
            written = os.write(fd, encoded)
            if written != len(encoded):
                raise OSError("diagnostic ledger short write")
            os.fsync(fd)
        finally:
            os.close(fd)
        return record

    def log_m1(self, prediction: Any) -> dict[str, Any]:
        direction = {
            "OPPORTUNITY_FAVORABLE": "BUY",
            "RISK_ADVERSE": "SELL",
            "NEUTRAL": "NEUTRAL",
            "ABSTAIN": "ABSTAIN",
        }.get(prediction.signal, "ABSTAIN")
        return self.append(
            model="M1",
            model_version=prediction.model_version,
            symbol=prediction.symbol,
            predicted_direction=direction,
            expected_gross_return=None,
            source_signal=prediction.signal,
            signal_time=prediction.as_of_ist,
        )

    def log_fusion2(self, forecast: Any) -> dict[str, Any]:
        expected = forecast.expected_reference_return_bps
        direction: Literal["BUY", "SELL", "NEUTRAL", "ABSTAIN"]
        if not forecast.valid or expected is None:
            direction = "ABSTAIN"
        elif expected > 0:
            direction = "BUY"
        elif expected < 0:
            direction = "SELL"
        else:
            direction = "NEUTRAL"
        return self.append(
            model="FUSION2",
            model_version=forecast.model_version,
            symbol=forecast.symbol,
            predicted_direction=direction,
            expected_gross_return=expected,
            source_signal=forecast.abstention_reason,
            signal_time=forecast.decision_timestamp_ist,
        )
