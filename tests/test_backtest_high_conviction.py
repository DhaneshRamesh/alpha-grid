"""Tests for the isolated high-conviction reference-return backtest."""

import numpy as np
import pytest

from quant.research.experiments.backtest_high_conviction import (
    TOTAL_MODELED_COST_BPS,
    calculate_high_conviction_backtest,
)


def test_backtest_strictly_selects_predictions_above_15_point_5_bps() -> None:
    result = calculate_high_conviction_backtest(
        np.asarray([15.5, 15.5001, 20.0]), np.asarray([100.0, 20.0, 10.0])
    )

    assert result.signals == 2
    assert result.total_net_return_bps == pytest.approx(30.0 - 2 * TOTAL_MODELED_COST_BPS)
    assert result.win_rate_percent == pytest.approx(50.0)
    assert result.average_net_trade_bps == pytest.approx(
        (30.0 - 2 * TOTAL_MODELED_COST_BPS) / 2
    )


def test_backtest_handles_no_selected_signals_without_dividing_by_zero() -> None:
    result = calculate_high_conviction_backtest(
        np.asarray([-1.0, 0.0, 15.5]), np.asarray([10.0, 20.0, 30.0])
    )

    assert result.signals == 0
    assert result.total_net_return_bps == 0.0
    assert result.win_rate_percent is None
    assert result.average_net_trade_bps is None


def test_backtest_rejects_unaligned_inputs() -> None:
    with pytest.raises(ValueError, match="aligned"):
        calculate_high_conviction_backtest(np.asarray([16.0]), np.asarray([1.0, 2.0]))
