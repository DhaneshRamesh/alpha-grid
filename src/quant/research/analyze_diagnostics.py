"""Read-only daily summary for the isolated ML diagnostics ledger."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from functools import cache
import json
import math
import os
from pathlib import Path
import stat
from typing import Any
from zoneinfo import ZoneInfo


PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_DIAGNOSTICS_PATH = PROJECT_ROOT / ".local/offline-dev/ml-diagnostics.jsonl"
DIRECTIONS = frozenset({"BUY", "SELL"})
IST = ZoneInfo("Asia/Kolkata")
DEFAULT_HDD_ROOT = Path(
    os.environ.get("ALPHA_GRID_HDD_ROOT", "/Volumes/Danny's HDD/AlphaGrid-Plain")
)
DEFAULT_EOD_REPORTS_DIR = PROJECT_ROOT / ".local/offline-dev/eod-reports"


@dataclass(frozen=True, slots=True)
class DiagnosticSummary:
    parsed_records: int
    skipped_lines: int
    directional_records: int
    non_directional_records: int
    by_symbol: dict[str, Counter[str]]
    buy_count: int
    sell_count: int
    fusion_expected_returns_bps: tuple[float, ...]


def load_diagnostics(path: Path) -> tuple[list[dict[str, Any]], int]:
    """Return valid JSON-object records and a count of malformed/unusable lines."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return [], 0
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ValueError("diagnostics path must be a regular file, not a symlink")

    records: list[dict[str, Any]] = []
    skipped_lines = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            skipped_lines += 1
            continue
        if not isinstance(record, dict):
            skipped_lines += 1
            continue
        records.append(record)
    return records, skipped_lines


def summarize_diagnostics(
    records: list[dict[str, Any]], skipped_lines: int = 0
) -> DiagnosticSummary:
    """Summarize directional records without treating them as trade instructions."""
    by_symbol: dict[str, Counter[str]] = defaultdict(Counter)
    buy_count = 0
    sell_count = 0
    non_directional_records = 0
    fusion_expected_returns_bps: list[float] = []

    for record in records:
        symbol = record.get("symbol")
        direction = record.get("predicted_direction")
        if isinstance(symbol, str) and symbol and direction in DIRECTIONS:
            by_symbol[symbol][direction] += 1
            if direction == "BUY":
                buy_count += 1
            else:
                sell_count += 1
        else:
            non_directional_records += 1

        expected = record.get("expected_gross_return")
        if record.get("model") == "FUSION2" and expected is not None:
            try:
                expected_bps = float(expected)
            except (TypeError, ValueError):
                continue
            if math.isfinite(expected_bps):
                fusion_expected_returns_bps.append(expected_bps)

    return DiagnosticSummary(
        parsed_records=len(records),
        skipped_lines=skipped_lines,
        directional_records=buy_count + sell_count,
        non_directional_records=non_directional_records,
        by_symbol=dict(sorted(by_symbol.items())),
        buy_count=buy_count,
        sell_count=sell_count,
        fusion_expected_returns_bps=tuple(fusion_expected_returns_bps),
    )


@cache
def _verified_historical_bars() -> dict[str, dict[str, dict[time, dict[str, float]]]]:
    """Read Alpha Grid's existing hash-verified historical minute-bar snapshot."""
    from quant.research.fusion_m1 import load_verified_hdd_bars

    bars, _universe, _snapshot_root = load_verified_hdd_bars(
        DEFAULT_HDD_ROOT, include_holdout=True
    )
    return bars


def _parse_minute(signal_time: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(signal_time.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.second or parsed.microsecond:
        return None
    return parsed.astimezone(IST)


def evaluate_forward_returns(symbol: str, signal_time: str, direction: str) -> float | None:
    """Return an exact, directional 60-minute close-to-close reference return.

    The function uses only the existing hash-verified historical snapshot. It
    does not substitute a nearby bar, cross a missing session, or infer a fill.
    Missing/unavailable source data therefore returns ``None``.
    """
    if direction not in DIRECTIONS:
        return None
    start = _parse_minute(signal_time)
    if start is None:
        return None
    try:
        symbol_bars = _verified_historical_bars()[symbol]
        entry = symbol_bars[start.date().isoformat()][start.time()]["c"]
        end = start + timedelta(minutes=60)
        exit_ = symbol_bars[end.date().isoformat()][end.time()]["c"]
    except (KeyError, OSError, ValueError):
        return None
    if entry <= 0 or exit_ <= 0:
        return None
    gross_bps = (exit_ / entry - 1.0) * 10_000.0
    return -gross_bps if direction == "SELL" else gross_bps


def _signal_time(record: dict[str, Any]) -> str | None:
    value = record.get("signal_time")
    if isinstance(value, str):
        return value
    timestamp = record.get("timestamp")
    return timestamp if isinstance(timestamp, str) else None


def evaluate_records(
    records: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], float | None]]:
    """Evaluate every diagnostic record when it provides usable signal fields."""
    evaluated: list[tuple[dict[str, Any], float | None]] = []
    for record in records:
        symbol = record.get("symbol")
        direction = record.get("predicted_direction")
        signal_time = _signal_time(record)
        result = (
            evaluate_forward_returns(symbol, signal_time, direction)
            if isinstance(symbol, str)
            and isinstance(direction, str)
            and signal_time is not None
            else None
        )
        evaluated.append((record, result))
    return evaluated


def export_eod_csv(
    evaluated_records: list[tuple[dict[str, Any], float | None]],
    reports_dir: Path = DEFAULT_EOD_REPORTS_DIR,
    report_date: str | None = None,
) -> Path:
    """Write diagnostics and available reference returns to a private EOD CSV."""
    reports_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    date_label = report_date or datetime.now(IST).strftime("%Y%m%d")
    output_path = reports_dir / f"ml_performance_{date_label}.csv"
    with output_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=(
                "symbol",
                "predicted_direction",
                "signal_time",
                "expected_gross_return_bps",
                "actual_60m_forward_return_bps",
            ),
        )
        writer.writeheader()
        for record, forward_return in evaluated_records:
            expected_return = record.get("expected_gross_return")
            writer.writerow(
                {
                    "symbol": record.get("symbol", ""),
                    "predicted_direction": record.get("predicted_direction", ""),
                    "signal_time": _signal_time(record) or "",
                    "expected_gross_return_bps": (
                        "" if expected_return is None else expected_return
                    ),
                    "actual_60m_forward_return_bps": (
                        "" if forward_return is None else forward_return
                    ),
                }
            )
    os.chmod(output_path, 0o600)
    return output_path


def format_report(
    summary: DiagnosticSummary, path: Path, forward_returns_bps: tuple[float, ...] = ()
) -> str:
    """Format the daily diagnostic-only summary for a terminal."""
    total_directional = summary.directional_records
    ratio = (
        f"{summary.buy_count}:{summary.sell_count}"
        if summary.sell_count
        else (f"{summary.buy_count}:0" if summary.buy_count else "N/A")
    )
    fusion_average = (
        f"{sum(summary.fusion_expected_returns_bps) / len(summary.fusion_expected_returns_bps):.2f} bps"
        if summary.fusion_expected_returns_bps
        else "N/A"
    )
    forward_average = (
        f"{sum(forward_returns_bps) / len(forward_returns_bps):.2f} bps"
        if forward_returns_bps
        else "N/A"
    )
    lines = [
        "ML DIAGNOSTICS DAILY SUMMARY · DIAGNOSTIC ONLY",
        f"Source: {path}",
        f"Parsed records: {summary.parsed_records} | Skipped malformed/unusable lines: {summary.skipped_lines}",
        f"Directional records: {total_directional} | Non-directional: {summary.non_directional_records}",
        "",
        f"{'Symbol':<16} {'Total':>7} {'BUY':>7} {'SELL':>7}",
        "-" * 40,
    ]
    if summary.by_symbol:
        lines.extend(
            f"{symbol:<16} {counts['BUY'] + counts['SELL']:>7} {counts['BUY']:>7} {counts['SELL']:>7}"
            for symbol, counts in summary.by_symbol.items()
        )
    else:
        lines.append("No BUY or SELL diagnostic signals recorded.")
    lines.extend(
        [
            "",
            f"BUY vs SELL: {summary.buy_count} vs {summary.sell_count} (ratio {ratio})",
            f"Fusion average expected gross return: {fusion_average}",
            f"Average 60-Min Forward Return (bps): {forward_average} ({len(forward_returns_bps)} evaluated)",
        ]
    )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Summarize Alpha Grid ML diagnostics.")
    parser.add_argument("--path", type=Path, default=DEFAULT_DIAGNOSTICS_PATH)
    args = parser.parse_args()
    try:
        records, skipped_lines = load_diagnostics(args.path)
    except (OSError, ValueError) as error:
        print(f"Unable to read diagnostics: {error}")
        return 1
    evaluated_records = evaluate_records(records)
    forward_returns_bps = tuple(
        result for _record, result in evaluated_records if result is not None
    )
    print(
        format_report(
            summarize_diagnostics(records, skipped_lines), args.path, forward_returns_bps
        )
    )
    try:
        csv_path = export_eod_csv(evaluated_records)
    except OSError as error:
        print(f"Unable to write EOD CSV: {error}")
        return 1
    print(f"EOD CSV report: {csv_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
