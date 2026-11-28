from __future__ import annotations

import csv
from pathlib import Path

import pytest
import quant.research.analyze_diagnostics as diagnostics
from quant.research.analyze_diagnostics import (
    evaluate_forward_returns,
    export_eod_csv,
    format_report,
    load_diagnostics,
    summarize_diagnostics,
)


def test_diagnostics_summary_skips_invalid_lines_and_averages_fusion(tmp_path: Path) -> None:
    path = tmp_path / "ml-diagnostics.jsonl"
    path.write_text(
        "\n".join(
            [
                '{"symbol":"RELIANCE","predicted_direction":"BUY","model":"M1","expected_gross_return":null}',
                "not-json",
                '{"symbol":"RELIANCE","predicted_direction":"SELL","model":"FUSION2","expected_gross_return":12.5}',
                '{"symbol":"INFY","predicted_direction":"BUY","model":"FUSION2","expected_gross_return":"7.5"}',
                '{"symbol":"INFY","predicted_direction":"NEUTRAL","model":"FUSION2","expected_gross_return":"not-a-number"}',
            ]
        )
        + "\n"
    )

    records, skipped = load_diagnostics(path)
    summary = summarize_diagnostics(records, skipped)

    assert skipped == 1
    assert summary.by_symbol["RELIANCE"]["BUY"] == 1
    assert summary.by_symbol["RELIANCE"]["SELL"] == 1
    assert summary.by_symbol["INFY"]["BUY"] == 1
    assert summary.buy_count == 2
    assert summary.sell_count == 1
    assert summary.fusion_expected_returns_bps == (12.5, 7.5)
    report = format_report(summary, path, (25.0, -5.0))
    assert "BUY vs SELL: 2 vs 1 (ratio 2:1)" in report
    assert "Fusion average expected gross return: 10.00 bps" in report
    assert "Average 60-Min Forward Return (bps): 10.00 bps (2 evaluated)" in report


def test_forward_returns_require_exact_verified_bars(monkeypatch) -> None:
    monkeypatch.setattr(
        diagnostics,
        "_verified_historical_bars",
        lambda: {
            "RELIANCE": {
                "2026-11-17": {
                    diagnostics.time(10, 0): {"c": 100.0},
                    diagnostics.time(11, 0): {"c": 101.0},
                }
            }
        },
    )

    assert evaluate_forward_returns("RELIANCE", "2026-11-17T10:00:00+05:30", "BUY") == pytest.approx(100.0)
    assert evaluate_forward_returns("RELIANCE", "2026-11-17T10:00:00+05:30", "SELL") == pytest.approx(-100.0)
    assert evaluate_forward_returns("RELIANCE", "2026-11-17T10:01:00+05:30", "BUY") is None
    assert evaluate_forward_returns("RELIANCE", "2026-11-17T10:00:30+05:30", "BUY") is None


def test_eod_csv_exports_missing_returns_as_empty_fields(tmp_path: Path) -> None:
    evaluated = [
        (
            {
                "symbol": "RELIANCE",
                "predicted_direction": "BUY",
                "signal_time": "2026-11-17T10:00:00+05:30",
                "expected_gross_return": 12.5,
            },
            None,
        ),
        (
            {
                "symbol": "INFY",
                "predicted_direction": "SELL",
                "timestamp": "2026-11-17T10:00:00+05:30",
                "expected_gross_return": None,
            },
            None,
        ),
    ]
    path = export_eod_csv(evaluated, tmp_path / "eod-reports", "20261117")

    assert path.name == "ml_performance_20261117.csv"
    rows = list(csv.DictReader(path.open(newline="")))
    assert rows[0]["expected_gross_return_bps"] == "12.5"
    assert rows[0]["actual_60m_forward_return_bps"] == ""
    assert rows[1]["expected_gross_return_bps"] == ""
