"""Merge daily ML diagnostic CSV exports into one read-only master tracker."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

import pandas as pd


PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_REPORTS_DIR = PROJECT_ROOT / ".local/offline-dev/eod-reports"
MASTER_FILENAME = "master_ml_performance.csv"
REQUIRED_COLUMNS = (
    "symbol",
    "predicted_direction",
    "signal_time",
    "expected_gross_return_bps",
    "actual_60m_forward_return_bps",
)


def aggregate_reports(reports_dir: Path = DEFAULT_REPORTS_DIR) -> tuple[Path, int, int]:
    """Merge daily reports, deduplicate exact rows, and write the master CSV."""
    reports_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    output_path = reports_dir / MASTER_FILENAME
    daily_files = sorted(
        path for path in reports_dir.glob("ml_performance_*.csv") if path != output_path
    )
    frames = [pd.read_csv(path, dtype=str, keep_default_na=False) for path in daily_files]
    if frames:
        combined = pd.concat(frames, ignore_index=True).drop_duplicates()
    else:
        combined = pd.DataFrame(columns=REQUIRED_COLUMNS)
    if "signal_time" not in combined:
        combined["signal_time"] = ""
    combined["_signal_time_order"] = pd.to_datetime(
        combined["signal_time"], errors="coerce", utc=True
    )
    combined = combined.sort_values(
        "_signal_time_order", kind="stable", na_position="last"
    ).drop(columns="_signal_time_order")
    combined.to_csv(output_path, index=False)
    os.chmod(output_path, 0o600)
    return output_path, len(daily_files), len(combined)


def main() -> int:
    parser = argparse.ArgumentParser(description="Aggregate Alpha Grid EOD ML reports.")
    parser.add_argument("--reports-dir", type=Path, default=DEFAULT_REPORTS_DIR)
    args = parser.parse_args()
    try:
        output_path, days, signals = aggregate_reports(args.reports_dir)
    except (OSError, pd.errors.ParserError) as error:
        print(f"Unable to aggregate EOD reports: {error}")
        return 1
    print(f"Aggregated {days} day(s) into {output_path}")
    print(f"Master signals: {signals}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
