from __future__ import annotations

from pathlib import Path

import pandas as pd

from quant.research.aggregate_eod_reports import MASTER_FILENAME, aggregate_reports


def test_aggregate_reports_deduplicates_and_sorts_signal_times(tmp_path: Path) -> None:
    reports_dir = tmp_path / "eod-reports"
    reports_dir.mkdir()
    first = pd.DataFrame(
        [
            {"symbol": "INFY", "predicted_direction": "SELL", "signal_time": "2026-11-17T11:00:00+05:30", "expected_gross_return_bps": "", "actual_60m_forward_return_bps": ""},
            {"symbol": "RELIANCE", "predicted_direction": "BUY", "signal_time": "2026-11-17T10:00:00+05:30", "expected_gross_return_bps": "12.5", "actual_60m_forward_return_bps": "20"},
        ]
    )
    second = pd.DataFrame(
        [
            {"symbol": "RELIANCE", "predicted_direction": "BUY", "signal_time": "2026-11-17T10:00:00+05:30", "expected_gross_return_bps": "12.5", "actual_60m_forward_return_bps": "20"},
            {"symbol": "TCS", "predicted_direction": "BUY", "signal_time": "2026-11-18T10:00:00+05:30", "expected_gross_return_bps": "5", "actual_60m_forward_return_bps": ""},
        ]
    )
    first.to_csv(reports_dir / "ml_performance_20261117.csv", index=False)
    second.to_csv(reports_dir / "ml_performance_20261118.csv", index=False)

    output, days, signals = aggregate_reports(reports_dir)

    assert output.name == MASTER_FILENAME
    assert days == 2
    assert signals == 3
    master = pd.read_csv(output, keep_default_na=False)
    assert master["symbol"].tolist() == ["RELIANCE", "INFY", "TCS"]


def test_aggregate_reports_writes_empty_master_when_no_daily_reports(tmp_path: Path) -> None:
    output, days, signals = aggregate_reports(tmp_path / "eod-reports")

    assert output.exists()
    assert days == 0
    assert signals == 0
    assert pd.read_csv(output).columns.tolist() == [
        "symbol",
        "predicted_direction",
        "signal_time",
        "expected_gross_return_bps",
        "actual_60m_forward_return_bps",
    ]
