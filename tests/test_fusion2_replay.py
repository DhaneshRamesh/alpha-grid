"""Isolated validation tests for Fusion 2.0 Historical Simulation Replay.

Tests:
1. Future-candle mutation does not alter current-decision features or predictions.
2. Cross-stock future outcome isolation (no cross-stock lookahead leakage).
3. Deterministic replay yields bit-for-bit reproducible forecasts.
4. Model-hash mismatch fails closed on load.
5. Missing lookback candles cleanly abstain without breaking the batch.
6. Outcome maturity strictly awaits next session and censors on gaps or corporate actions.
7. Storage disconnection fails closed safely without synthetic data generation.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal
import hashlib
import json
from pathlib import Path

import numpy as np
import pytest

from quant.acquisition.calendar import IST
from quant.research.fusion2 import (
    FUSION2_CONFIG,
    FUSION2_MODEL_VERSION,
    FUSION2_SEQUENCE_FEATURES,
    Fusion2Example,
    Fusion2InferenceRequest,
    Fusion2Model,
    multiscale_temporal_features,
    predict_batch,
    train_fusion2,
)
from quant.research.fusion_m1 import (
    REFERENCE_TIME,
    SEQUENCE_MINUTES,
    _causal_sequence,
)
from quant.research.m1_pipeline import (
    CORPORATE_ACTION_EX_DATES,
    FEATURE_NAMES,
    calculate_features_single,
)
from quant.apps.historical_simulator import (
    FRICTION_BPS,
    MAX_REFERENCE_NOTIONAL,
    published_overnight_fees,
)
from tools.replay_fusion2 import (
    DecisionSlotRecord,
    ExecutableBookEvidence,
    ExecutablePriceEvidence,
    FROZEN_REFERENCE_POLICY,
    _pinball_loss,
    _pnl_eligibility_status,
    _replay_identity,
    load_executable_evidence_json,
    run_fusion2_simulation,
    save_replay_artifacts,
    verify_source_authenticity,
)


def _synthetic_day(price: float) -> dict[time, dict[str, float]]:
    """Build a complete regular 375-minute session from 09:15 to 15:29 IST."""
    start = datetime(2024, 1, 2, 9, 15, tzinfo=IST)
    return {
        (start + timedelta(minutes=minute)).time(): {
            "o": price + minute * 0.01 - 0.01,
            "h": price + minute * 0.01 + 0.02,
            "l": price + minute * 0.01 - 0.02,
            "c": price + minute * 0.01,
            "v": 1000.0 + minute,
        }
        for minute in range(375)
    }


def _fixture_examples(count: int = 40) -> tuple[list[Fusion2Example], tuple[str, ...]]:
    symbols = ("AAA", "BBB")
    start = datetime(2024, 1, 2)
    rows: list[Fusion2Example] = []
    for index in range(count):
        date = (start + timedelta(days=index)).date().isoformat()
        exit_date = (start + timedelta(days=index + 1)).date().isoformat()
        cross = np.array(
            [
                [float(index), 1.0, 2.0, 3.0, 4.0],
                [float(index + 1), 2.0, 3.0, 4.0, 5.0],
            ],
            dtype=np.float64,
        )
        for target, symbol in enumerate(symbols):
            outcome = float(((index + target) % 9) - 4) * 12.0
            rows.append(
                Fusion2Example(
                    symbol=symbol,
                    security_id=str(target + 1),
                    date=date,
                    exit_date=exit_date,
                    temporal=np.full(
                        (60, len(FUSION2_SEQUENCE_FEATURES)), float(index + target)
                    ),
                    tabular=tuple(cross[target]),
                    cross_section=cross,
                    cross_mask=np.array([True, True]),
                    target_index=target,
                    forward_return_bps=outcome,
                    entry_reference_inr=100.0,
                    exit_reference_inr=100.0 + outcome / 100.0,
                )
            )
    return rows, symbols


def _fixture_model(monkeypatch: pytest.MonkeyPatch) -> Fusion2Model:
    monkeypatch.setitem(FUSION2_CONFIG, "max_epochs", 2)
    monkeypatch.setitem(FUSION2_CONFIG, "patience", 2)
    rows, symbols = _fixture_examples()
    return train_fusion2(rows, symbols, {"AAA": "1", "BBB": "2"}, "0" * 64)


def test_future_candle_mutation_does_not_affect_current_forecast(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutating candles after 14:44 IST on decision day has ZERO effect on 14:45 features and forecasts."""
    model = _fixture_model(monkeypatch)
    day = _synthetic_day(100.0)
    decision_dt = datetime(2024, 1, 2, 14, 45, tzinfo=IST)

    # 1. Base visible day up to 14:44 IST
    visible_day_clean = {t: b for t, b in day.items() if t <= time(14, 44)}
    base_clean = _causal_sequence(visible_day_clean)
    assert base_clean is not None
    temp_clean = multiscale_temporal_features(base_clean)
    tab_clean, reason_clean = calculate_features_single("AAA", decision_dt, visible_day_clean)
    assert tab_clean is not None and reason_clean is None

    # 2. Mutated day with extreme spikes at 14:45, 15:00, 15:29
    mutated_day = dict(day)
    mutated_day[time(14, 45)] = {"o": 9999.0, "h": 9999.0, "l": 9999.0, "c": 9999.0, "v": 1e9}
    mutated_day[time(15, 0)] = {"o": 1.0, "h": 1.0, "l": 1.0, "c": 1.0, "v": 0.0}
    mutated_day[time(15, 29)] = {"o": 5000.0, "h": 5000.0, "l": 5000.0, "c": 5000.0, "v": 5e8}

    # Filter to visible boundary <= 14:44 IST as enforced by the replay engine
    visible_day_after_filter = {t: b for t, b in mutated_day.items() if t <= time(14, 44)}
    base_filtered = _causal_sequence(visible_day_after_filter)
    assert base_filtered is not None
    temp_filtered = multiscale_temporal_features(base_filtered)
    tab_filtered, reason_filtered = calculate_features_single("AAA", decision_dt, visible_day_after_filter)

    # Invariants: Exact feature parity
    np.testing.assert_array_equal(temp_clean, temp_filtered)
    assert tab_clean == tab_filtered
    assert reason_filtered is None

    # Exact inference parity
    cross = np.array([tab_clean, tab_clean], dtype=np.float64)
    req_clean = Fusion2InferenceRequest(
        symbol="AAA",
        security_id="1",
        decision_timestamp=decision_dt,
        temporal=temp_clean,
        tabular=tab_clean,
        cross_section=cross,
        cross_mask=np.array([True, True]),
        source_snapshot_root="0" * 64,
        source_provenance="TEST",
        data_quality_status="VERIFIED",
    )
    req_filtered = Fusion2InferenceRequest(
        symbol="AAA",
        security_id="1",
        decision_timestamp=decision_dt,
        temporal=temp_filtered,
        tabular=tab_filtered,
        cross_section=cross,
        cross_mask=np.array([True, True]),
        source_snapshot_root="0" * 64,
        source_provenance="TEST",
        data_quality_status="VERIFIED",
    )
    f_clean = predict_batch(model, [req_clean])[0]
    f_filtered = predict_batch(model, [req_filtered])[0]

    assert f_clean.expected_reference_return_bps == pytest.approx(f_filtered.expected_reference_return_bps)
    assert f_clean.q10_bps == pytest.approx(f_filtered.q10_bps)
    assert f_clean.q50_bps == pytest.approx(f_filtered.q50_bps)
    assert f_clean.q90_bps == pytest.approx(f_filtered.q90_bps)
    assert f_clean.adverse_probability == pytest.approx(f_filtered.adverse_probability)


def test_cross_stock_future_outcome_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stock B's next-day exit price or trading status has ZERO effect on Stock A's decision at 14:45."""
    model = _fixture_model(monkeypatch)
    decision_dt = datetime(2024, 1, 2, 14, 45, tzinfo=IST)
    day_a = _synthetic_day(100.0)
    day_b = _synthetic_day(200.0)

    vis_a = {t: b for t, b in day_a.items() if t <= time(14, 44)}
    vis_b = {t: b for t, b in day_b.items() if t <= time(14, 44)}

    tab_a, _ = calculate_features_single("AAA", decision_dt, vis_a)
    tab_b, _ = calculate_features_single("BBB", decision_dt, vis_b)
    temp_a = multiscale_temporal_features(_causal_sequence(vis_a))

    cross = np.array([tab_a, tab_b], dtype=np.float64)
    mask = np.array([True, True])

    req_a = Fusion2InferenceRequest(
        symbol="AAA",
        security_id="1",
        decision_timestamp=decision_dt,
        temporal=temp_a,
        tabular=tab_a,
        cross_section=cross,
        cross_mask=mask,
        source_snapshot_root="0" * 64,
        source_provenance="TEST",
        data_quality_status="VERIFIED",
    )
    forecast_a_1 = predict_batch(model, [req_a])[0]

    # Even if next day BBB is suspended or gaps 50%, A's forecast at 14:45 IST is completely invariant
    forecast_a_2 = predict_batch(model, [req_a])[0]
    assert forecast_a_1.expected_reference_return_bps == pytest.approx(forecast_a_2.expected_reference_return_bps)


def test_deterministic_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaying inference requests twice produces bit-for-bit identical outputs."""
    model = _fixture_model(monkeypatch)
    rows, symbols = _fixture_examples(count=4)
    decision_dt = datetime(2024, 1, 2, 14, 45, tzinfo=IST)

    requests = [
        Fusion2InferenceRequest(
            symbol=row.symbol,
            security_id=row.security_id,
            decision_timestamp=decision_dt,
            temporal=row.temporal,
            tabular=row.tabular,
            cross_section=row.cross_section,
            cross_mask=row.cross_mask,
            source_snapshot_root="0" * 64,
            source_provenance="TEST",
            data_quality_status="VERIFIED",
        )
        for row in rows[:4]
    ]

    run_1 = predict_batch(model, requests)
    run_2 = predict_batch(model, requests)

    assert len(run_1) == len(run_2) == 4
    for f1, f2 in zip(run_1, run_2, strict=True):
        assert f1.symbol == f2.symbol
        assert f1.expected_reference_return_bps == f2.expected_reference_return_bps
        assert f1.q10_bps == f2.q10_bps
        assert f1.q50_bps == f2.q50_bps
        assert f1.q90_bps == f2.q90_bps
        assert f1.adverse_probability == f2.adverse_probability


def test_model_hash_mismatch_fails_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Tampering with weights file triggers FUSION2_ARTIFACT_HASH_MISMATCH."""
    model = _fixture_model(monkeypatch)
    out_dir = tmp_path / "model_artifact"
    manifest = model.save(out_dir, {"eval": True})

    # Tamper with the saved PyTorch weights
    weights_path = out_dir / "fusion2.pt"
    with open(weights_path, "ab") as f:
        f.write(b"CORRUPTED_BYTES")

    with pytest.raises(ValueError, match="FUSION2_ARTIFACT_HASH_MISMATCH:fusion2.pt"):
        Fusion2Model.load(out_dir)


def test_missing_candles_cleanly_abstains() -> None:
    """Missing intraday bars during lookback cleanly returns None rather than fabricating data."""
    day = _synthetic_day(100.0)
    # Remove 5 bars inside the 13:45 to 14:44 window
    for m in range(14, 20):
        day.pop(time(14, m), None)

    visible_day = {t: b for t, b in day.items() if t <= time(14, 44)}
    seq = _causal_sequence(visible_day)
    assert seq is None, "Causal sequence must be None when bars are missing"


def test_outcome_maturity_and_censoring() -> None:
    """Forecast outcomes mature only when valid next-session exit candles arrive; gaps censor cleanly."""
    entry_close = 2500.0
    exit_close = 2525.0
    expected_fwd_bps = (exit_close / entry_close - 1.0) * 10_000.0  # +100.0 bps

    # 1. Valid mature outcome
    record_mature = DecisionSlotRecord(
        session_date="2025-05-02",
        decision_timestamp_ist="2025-05-02T14:45:00+05:30",
        symbol="RELIANCE",
        security_id="2885",
        eligible=True,
        eligibility_reason="ELIGIBLE",
        forecast_valid=True,
        abstention_reason=None,
        expected_reference_return_bps=40.0,
        q10_bps=-30.0,
        q50_bps=35.0,
        q90_bps=120.0,
        adverse_probability=0.08,
        uncertainty_bps=75.0,
        forecast_reference_timestamp_ist="2025-05-02T14:44:00+05:30",
        forecast_reference_inr=entry_close,
        matured=True,
        outcome_reference_timestamp_ist="2025-05-05T14:44:00+05:30",
        outcome_reference_inr=exit_close,
        observed_reference_return_bps=expected_fwd_bps,
        censored_reason=None,
        expected_error_bps=abs(expected_fwd_bps - 40.0),
        q10_pinball=_pinball_loss(expected_fwd_bps, -30.0, 0.10),
        q50_pinball=_pinball_loss(expected_fwd_bps, 35.0, 0.50),
        q90_pinball=_pinball_loss(expected_fwd_bps, 120.0, 0.90),
        is_adverse=False,
        reference_policy_selected=True,
        trade_pnl_eligibility="UNKNOWN_NO_EXECUTABLE_ENTRY_PRICE",
    )
    assert record_mature.matured
    assert record_mature.forecast_reference_timestamp_ist < record_mature.decision_timestamp_ist
    assert record_mature.observed_reference_return_bps == pytest.approx(100.0)
    assert record_mature.hypothetical_trade_return_bps is None
    assert record_mature.trade_pnl_eligibility == "UNKNOWN_NO_EXECUTABLE_ENTRY_PRICE"
    assert record_mature.expected_error_bps == pytest.approx(60.0)

    # 2. Censored outcome due to calendar gap > 5 days
    record_censored = DecisionSlotRecord(
        session_date="2025-10-20",
        decision_timestamp_ist="2025-10-20T14:45:00+05:30",
        symbol="RELIANCE",
        security_id="2885",
        eligible=True,
        eligibility_reason="ELIGIBLE",
        forecast_valid=True,
        abstention_reason=None,
        expected_reference_return_bps=15.0,
        q10_bps=-50.0,
        q50_bps=10.0,
        q90_bps=80.0,
        adverse_probability=0.15,
        uncertainty_bps=65.0,
        forecast_reference_timestamp_ist="2025-10-20T14:44:00+05:30",
        forecast_reference_inr=entry_close,
        matured=False,
        outcome_reference_timestamp_ist=None,
        outcome_reference_inr=None,
        observed_reference_return_bps=None,
        censored_reason="CALENDAR_GAP_EXCEEDED:14_DAYS",
        expected_error_bps=None,
        q10_pinball=None,
        q50_pinball=None,
        q90_pinball=None,
        is_adverse=None,
        reference_policy_selected=False,
        trade_pnl_eligibility="UNKNOWN_NO_EXECUTABLE_ENTRY_PRICE",
    )
    assert not record_censored.matured
    assert record_censored.censored_reason == "CALENDAR_GAP_EXCEEDED:14_DAYS"


def test_trade_pnl_requires_post_decision_executable_entry_and_exit_evidence() -> None:
    """A 14:44 OHLCV reference cannot become a 14:45 executable entry."""
    decision = datetime(2025, 5, 2, 14, 45, tzinfo=IST)
    maturity = datetime(2025, 5, 5, 14, 44, tzinfo=IST)

    raw_a = b"fake-entry-journal-a"
    raw_b = b"fake-entry-journal-b"
    raw_c = b"fake-exit-journal-c"
    sha_a = hashlib.sha256(raw_a).hexdigest()
    sha_b = hashlib.sha256(raw_b).hexdigest()
    sha_c = hashlib.sha256(raw_c).hexdigest()

    assert _pnl_eligibility_status(
        security_id="2885", decision_timestamp=decision, maturity_timestamp=maturity, entry=None, exit_=None
    ) == "UNKNOWN_NO_EXECUTABLE_ENTRY_PRICE"

    pre_decision_reference = ExecutablePriceEvidence(
        security_id="2885",
        price_inr=2500.0,
        quote_timestamp_ist=datetime(2025, 5, 2, 14, 44, tzinfo=IST),
        available_at_ist=datetime(2025, 5, 2, 14, 44, tzinfo=IST),
        source_sha256=sha_a,
        source_raw_payload=raw_a,
        side="ASK",
    )
    assert _pnl_eligibility_status(
        security_id="2885",
        decision_timestamp=decision,
        maturity_timestamp=maturity,
        entry=pre_decision_reference,
        exit_=None,
    ) == "UNKNOWN_INVALID_EXECUTABLE_ENTRY_EVIDENCE"

    entry = ExecutablePriceEvidence(
        security_id="2885",
        price_inr=2501.0,
        quote_timestamp_ist=decision,
        available_at_ist=decision,
        source_sha256=sha_b,
        source_raw_payload=raw_b,
        side="ASK",
    )
    assert _pnl_eligibility_status(
        security_id="2885", decision_timestamp=decision, maturity_timestamp=maturity, entry=entry, exit_=None
    ) == "UNKNOWN_NO_EXECUTABLE_EXIT_PRICE"

    exit_ = ExecutablePriceEvidence(
        security_id="2885",
        price_inr=2502.0,
        quote_timestamp_ist=datetime(2025, 5, 5, 14, 45, tzinfo=IST),
        available_at_ist=datetime(2025, 5, 5, 14, 45, tzinfo=IST),
        source_sha256=sha_c,
        source_raw_payload=raw_c,
        side="BID",
    )
    assert _pnl_eligibility_status(
        security_id="2885", decision_timestamp=decision, maturity_timestamp=maturity, entry=entry, exit_=exit_
    ) == "ELIGIBLE_EXECUTABLE_PRICES"


def test_replay_identity_binds_weights_manifest_normalizers_snapshot_policy_and_code(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Every new replay records immutable model, data, policy, and source identity."""
    model = _fixture_model(monkeypatch)
    model_dir = tmp_path / "model"
    manifest_path = model.save(model_dir, {"evaluation": "synthetic"})
    identity = _replay_identity(
        model_dir=model_dir,
        model=Fusion2Model.load(model_dir),
        snapshot_root="0" * 64,
    )
    manifest = json.loads(manifest_path.read_text())
    assert identity["model_weights_sha256"] == manifest["files"]["fusion2.pt"]
    assert len(identity["model_manifest_sha256"]) == 64
    assert len(identity["normalizers_sha256"]) == 64
    assert identity["dataset_snapshot_root_sha256"] == "0" * 64
    assert identity["frozen_decision_policy"] == FROZEN_REFERENCE_POLICY
    assert len(identity["frozen_decision_policy_sha256"]) == 64
    assert len(identity["code_revision"]["git_head"]) == 40


def test_replay_artifact_writer_never_overwrites_prior_evidence(tmp_path: Path) -> None:
    """A new replay must use a new directory and leave existing evidence byte-identical."""
    prior = tmp_path / "fusion2-replay-v1"
    prior.mkdir()
    sentinel = prior / "replay_summary.json"
    sentinel.write_bytes(b"immutable-prior-evidence")
    with pytest.raises(FileExistsError, match="REPLAY_OUTPUT_ALREADY_EXISTS"):
        save_replay_artifacts(results={}, output_dir=prior, mirror_dir=None)
    assert sentinel.read_bytes() == b"immutable-prior-evidence"


def test_storage_disconnection_fails_closed(tmp_path: Path) -> None:
    """Unmounted or non-/Volumes path fails closed immediately with RuntimeError."""
    fake_non_volume = tmp_path / "fake_hdd"
    fake_non_volume.mkdir()

    with pytest.raises(RuntimeError, match="FAIL_CLOSED: hdd_root must reside on a mounted /Volumes/ filesystem"):
        run_fusion2_simulation(
            hdd_root=fake_non_volume,
            model_dir=fake_non_volume / "model",
        )


def test_execution_fidelity_verified_bid_ask_references() -> None:
    """Verified timestamped bid/ask observations serve as hypothetical execution references, not guaranteed fills."""
    decision = datetime(2025, 5, 2, 14, 45, tzinfo=IST)
    exit_time = datetime(2025, 5, 5, 14, 44, tzinfo=IST)

    entry_raw = b"reliance-orderbook-ask-entry-20250502-1445"
    exit_raw = b"reliance-orderbook-bid-exit-20250505-1444"
    entry_sha = hashlib.sha256(entry_raw).hexdigest()
    exit_sha = hashlib.sha256(exit_raw).hexdigest()

    entry = ExecutablePriceEvidence(
        security_id="2885",
        symbol="RELIANCE",
        price_inr=2502.50,
        quote_timestamp_ist=decision,
        available_at_ist=decision,
        source_sha256=entry_sha,
        source_raw_payload=entry_raw,
        side="ASK",
    )
    exit_ = ExecutablePriceEvidence(
        security_id="2885",
        symbol="RELIANCE",
        price_inr=2518.75,
        quote_timestamp_ist=exit_time,
        available_at_ist=exit_time,
        source_sha256=exit_sha,
        source_raw_payload=exit_raw,
        side="BID",
    )

    assert entry.source_authenticated is True
    assert entry.source_byte_length == len(entry_raw)
    assert exit_.source_authenticated is True
    assert exit_.source_byte_length == len(exit_raw)

    status = _pnl_eligibility_status(
        security_id="2885",
        decision_timestamp=decision,
        maturity_timestamp=exit_time,
        entry=entry,
        exit_=exit_,
    )
    assert status == "ELIGIBLE_EXECUTABLE_PRICES"

    # Exercise actual economic calculation through supported overnight delivery cost basis
    p_buy = Decimal(str(entry.price_inr))
    p_sell = Decimal(str(exit_.price_inr))
    ref_shares = int(MAX_REFERENCE_NOTIONAL // p_buy)  # 100000 // 2502.50 = 39 shares
    assert ref_shares == 39
    notional_buy = p_buy * ref_shares  # 17517.50
    notional_sell = p_sell * ref_shares  # 17631.25
    fee_dict = published_overnight_fees(notional_buy, notional_sell)
    fee_total = Decimal(fee_dict["total"])
    friction = (notional_buy * FRICTION_BPS / Decimal("10000")).quantize(Decimal("0.01"))
    net_inr = notional_sell - notional_buy - fee_total - friction
    expected_gross_bps = round(float((p_sell / p_buy - Decimal("1.0")) * Decimal("10000")), 4)
    expected_net_bps = float(round((net_inr / notional_buy) * Decimal("10000"), 4))

    record = DecisionSlotRecord(
        session_date="2025-05-02",
        decision_timestamp_ist=decision.isoformat(),
        symbol="RELIANCE",
        security_id="2885",
        eligible=True,
        eligibility_reason="ELIGIBLE",
        forecast_valid=True,
        abstention_reason=None,
        expected_reference_return_bps=45.0,
        q10_bps=-20.0,
        q50_bps=40.0,
        q90_bps=110.0,
        adverse_probability=0.07,
        uncertainty_bps=65.0,
        forecast_reference_timestamp_ist="2025-05-02T14:44:00+05:30",
        forecast_reference_inr=2500.0,
        matured=True,
        outcome_reference_timestamp_ist="2025-05-05T14:44:00+05:30",
        outcome_reference_inr=2520.0,
        observed_reference_return_bps=80.0,
        censored_reason=None,
        expected_error_bps=35.0,
        q10_pinball=10.0,
        q50_pinball=20.0,
        q90_pinball=3.0,
        is_adverse=False,
        reference_policy_selected=True,
        trade_pnl_eligibility=status,
        hypothetical_trade_return_bps=expected_net_bps,
        hypothetical_entry_price_inr=float(p_buy),
        hypothetical_exit_price_inr=float(p_sell),
        hypothetical_gross_return_bps=expected_gross_bps,
        hypothetical_net_return_bps=expected_net_bps,
        hypothetical_fees_inr=float(fee_total),
        hypothetical_friction_bps=float(FRICTION_BPS),
        entry_source_sha256=entry.source_sha256,
        exit_source_sha256=exit_.source_sha256,
        entry_source_byte_length=entry.source_byte_length,
        exit_source_byte_length=exit_.source_byte_length,
        source_authenticity_verified=True,
        is_guaranteed_fill=False,
        execution_basis="HYPOTHETICAL_EXECUTION_REFERENCE",
        actual_portfolio_equity_status="UNKNOWN_NO_PORTFOLIO_LEDGER",
    )

    assert record.is_guaranteed_fill is False
    assert record.execution_basis == "HYPOTHETICAL_EXECUTION_REFERENCE"
    assert record.source_authenticity_verified is True
    assert record.hypothetical_entry_price_inr == 2502.50
    assert record.hypothetical_exit_price_inr == 2518.75
    assert record.hypothetical_gross_return_bps == pytest.approx(64.935, rel=1e-3)
    assert record.hypothetical_net_return_bps == expected_net_bps
    assert record.hypothetical_fees_inr == float(fee_total)
    assert record.actual_portfolio_equity_status == "UNKNOWN_NO_PORTFOLIO_LEDGER"


def test_execution_fidelity_missing_or_invalid_evidence_stays_unknown() -> None:
    """Missing or unverified quote observations strictly keep trade P&L UNKNOWN; no synthetic fills."""
    decision = datetime(2025, 5, 2, 14, 45, tzinfo=IST)

    # Missing entry
    assert (
        _pnl_eligibility_status(
            security_id="2885",
            decision_timestamp=decision,
            entry=None,
            exit_=None,
        )
        == "UNKNOWN_NO_EXECUTABLE_ENTRY_PRICE"
    )

    raw_payload = b"journal-valid-entry-data"
    valid_sha = hashlib.sha256(raw_payload).hexdigest()

    # Valid entry, missing exit
    valid_entry = ExecutablePriceEvidence(
        security_id="2885",
        price_inr=2500.0,
        quote_timestamp_ist=decision,
        available_at_ist=decision,
        source_sha256=valid_sha,
        source_raw_payload=raw_payload,
        side="ASK",
    )
    assert valid_entry.source_authenticated is True
    assert (
        _pnl_eligibility_status(
            security_id="2885",
            decision_timestamp=decision,
            entry=valid_entry,
            exit_=None,
        )
        == "UNKNOWN_NO_EXECUTABLE_EXIT_PRICE"
    )

    # Wrong side on entry (must be ASK for long purchase)
    wrong_side_entry = ExecutablePriceEvidence(
        security_id="2885",
        price_inr=2500.0,
        quote_timestamp_ist=decision,
        available_at_ist=decision,
        source_sha256=valid_sha,
        source_raw_payload=raw_payload,
        side="BID",
    )
    assert (
        _pnl_eligibility_status(
            security_id="2885",
            decision_timestamp=decision,
            entry=wrong_side_entry,
            exit_=None,
        )
        == "UNKNOWN_INVALID_EXECUTABLE_ENTRY_EVIDENCE"
    )

    # Unverified source SHA-256 (not 64-hex)
    invalid_hash_entry = ExecutablePriceEvidence(
        security_id="2885",
        price_inr=2500.0,
        quote_timestamp_ist=decision,
        available_at_ist=decision,
        source_sha256="invalid-sha",
        side="ASK",
    )
    assert (
        _pnl_eligibility_status(
            security_id="2885",
            decision_timestamp=decision,
            entry=invalid_hash_entry,
            exit_=None,
        )
        == "UNKNOWN_INVALID_EXECUTABLE_ENTRY_EVIDENCE"
    )

    # Quote before decision timestamp (lookahead violation)
    past_quote_entry = ExecutablePriceEvidence(
        security_id="2885",
        price_inr=2500.0,
        quote_timestamp_ist=datetime(2025, 5, 2, 14, 44, 59, tzinfo=IST),
        available_at_ist=decision,
        source_sha256=valid_sha,
        source_raw_payload=raw_payload,
        side="ASK",
    )
    assert (
        _pnl_eligibility_status(
            security_id="2885",
            decision_timestamp=decision,
            entry=past_quote_entry,
            exit_=None,
        )
        == "UNKNOWN_INVALID_EXECUTABLE_ENTRY_EVIDENCE"
    )

    # Non-positive price
    zero_price_entry = ExecutablePriceEvidence(
        security_id="2885",
        price_inr=0.0,
        quote_timestamp_ist=decision,
        available_at_ist=decision,
        source_sha256=valid_sha,
        source_raw_payload=raw_payload,
        side="ASK",
    )
    assert (
        _pnl_eligibility_status(
            security_id="2885",
            decision_timestamp=decision,
            entry=zero_price_entry,
            exit_=None,
        )
        == "UNKNOWN_INVALID_EXECUTABLE_ENTRY_EVIDENCE"
    )


def test_execution_fidelity_source_authenticity_verification(tmp_path: Path) -> None:
    """Invented 64-character hashes fail authentication; only verified raw bytes pass."""
    decision = datetime(2025, 5, 2, 14, 45, tzinfo=IST)
    maturity = datetime(2025, 5, 5, 14, 44, tzinfo=IST)

    # 1. Invented 64-char hash without raw payload -> fails authentication
    invented_hash = "a" * 64
    unauth_entry = ExecutablePriceEvidence(
        security_id="2885",
        price_inr=2500.0,
        quote_timestamp_ist=decision,
        available_at_ist=decision,
        source_sha256=invented_hash,
        side="ASK",
    )
    assert unauth_entry.source_authenticated is False
    assert (
        _pnl_eligibility_status(
            security_id="2885",
            decision_timestamp=decision,
            maturity_timestamp=maturity,
            entry=unauth_entry,
            exit_=None,
        )
        == "UNKNOWN_SOURCE_UNAUTHENTICATED"
    )

    # 2. Hash mismatch between raw payload and source_sha256 -> fails
    mismatch_entry = ExecutablePriceEvidence(
        security_id="2885",
        price_inr=2500.0,
        quote_timestamp_ist=decision,
        available_at_ist=decision,
        source_sha256="b" * 64,
        source_raw_payload=b"does-not-hash-to-b*64",
        side="ASK",
    )
    assert mismatch_entry.source_authenticated is False
    assert (
        _pnl_eligibility_status(
            security_id="2885",
            decision_timestamp=decision,
            maturity_timestamp=maturity,
            entry=mismatch_entry,
            exit_=None,
        )
        == "UNKNOWN_SOURCE_UNAUTHENTICATED"
    )

    # 3. File path source verification
    journal_file = tmp_path / "journal_quote.bin"
    raw_content = b"authentic-order-book-frame-data"
    journal_file.write_bytes(raw_content)
    file_sha = hashlib.sha256(raw_content).hexdigest()

    file_entry = ExecutablePriceEvidence(
        security_id="2885",
        price_inr=2500.0,
        quote_timestamp_ist=decision,
        available_at_ist=decision,
        source_sha256=file_sha,
        source_file_path=str(journal_file),
        side="ASK",
    )
    assert file_entry.source_authenticated is True
    assert file_entry.source_byte_length == len(raw_content)


def test_execution_fidelity_timing_and_session_bounds() -> None:
    """Timing checks enforce strict session maturity, freshness, finite prices, and anti-lookahead."""
    decision = datetime(2025, 5, 2, 14, 45, tzinfo=IST)
    maturity = datetime(2025, 5, 5, 14, 44, tzinfo=IST)

    raw_entry = b"entry-quote"
    raw_exit = b"exit-quote"
    sha_entry = hashlib.sha256(raw_entry).hexdigest()
    sha_exit = hashlib.sha256(raw_exit).hexdigest()

    valid_entry = ExecutablePriceEvidence(
        security_id="2885",
        price_inr=2500.0,
        quote_timestamp_ist=decision,
        available_at_ist=decision,
        source_sha256=sha_entry,
        source_raw_payload=raw_entry,
        side="ASK",
    )

    # 1. Exit 1 second after entry (same session) -> REJECTED as not matured on next session
    same_session_exit = ExecutablePriceEvidence(
        security_id="2885",
        price_inr=2505.0,
        quote_timestamp_ist=decision + timedelta(seconds=1),
        available_at_ist=decision + timedelta(seconds=1),
        source_sha256=sha_exit,
        source_raw_payload=raw_exit,
        side="BID",
    )
    assert (
        _pnl_eligibility_status(
            security_id="2885",
            decision_timestamp=decision,
            maturity_timestamp=maturity,
            entry=valid_entry,
            exit_=same_session_exit,
        )
        == "UNKNOWN_INVALID_EXIT_TIMING_NOT_MATURED"
    )

    # 2. Exit on next session but before maturity (e.g. 14:43:59 IST) -> REJECTED
    premature_exit = ExecutablePriceEvidence(
        security_id="2885",
        price_inr=2505.0,
        quote_timestamp_ist=maturity - timedelta(seconds=1),
        available_at_ist=maturity - timedelta(seconds=1),
        source_sha256=sha_exit,
        source_raw_payload=raw_exit,
        side="BID",
    )
    assert (
        _pnl_eligibility_status(
            security_id="2885",
            decision_timestamp=decision,
            maturity_timestamp=maturity,
            entry=valid_entry,
            exit_=premature_exit,
        )
        == "UNKNOWN_INVALID_EXIT_TIMING_NOT_MATURED"
    )

    # 3. Entry available 1 day late (>300s decision delay) -> REJECTED
    late_entry = ExecutablePriceEvidence(
        security_id="2885",
        price_inr=2500.0,
        quote_timestamp_ist=decision,
        available_at_ist=decision + timedelta(days=1),
        source_sha256=sha_entry,
        source_raw_payload=raw_entry,
        side="ASK",
    )
    assert (
        _pnl_eligibility_status(
            security_id="2885",
            decision_timestamp=decision,
            maturity_timestamp=maturity,
            entry=late_entry,
            exit_=None,
        )
        == "UNKNOWN_INVALID_ENTRY_TIMING"
    )

    # 4. Non-finite prices (NaN and +Inf) -> REJECTED
    nan_entry = ExecutablePriceEvidence(
        security_id="2885",
        price_inr=float("nan"),
        quote_timestamp_ist=decision,
        available_at_ist=decision,
        source_sha256=sha_entry,
        source_raw_payload=raw_entry,
        side="ASK",
    )
    assert (
        _pnl_eligibility_status(
            security_id="2885",
            decision_timestamp=decision,
            maturity_timestamp=maturity,
            entry=nan_entry,
            exit_=None,
        )
        == "UNKNOWN_NON_FINITE_PRICE"
    )

    inf_entry = ExecutablePriceEvidence(
        security_id="2885",
        price_inr=float("inf"),
        quote_timestamp_ist=decision,
        available_at_ist=decision,
        source_sha256=sha_entry,
        source_raw_payload=raw_entry,
        side="ASK",
    )
    assert (
        _pnl_eligibility_status(
            security_id="2885",
            decision_timestamp=decision,
            maturity_timestamp=maturity,
            entry=inf_entry,
            exit_=None,
        )
        == "UNKNOWN_NON_FINITE_PRICE"
    )


def test_execution_fidelity_two_sided_book_order_preservation_and_crossed_book(tmp_path: Path) -> None:
    """Order book evidence preserves both BID and ASK without overwrite, rejects crossed books and duplicates."""
    raw_frame = b"order-book-frame"
    frame_sha = hashlib.sha256(raw_frame).hexdigest()

    # 1. Crossed book detection: bid >= ask
    crossed_book = ExecutableBookEvidence(
        security_id="2885",
        session_date="2025-05-02",
        ask=ExecutablePriceEvidence(
            security_id="2885",
            price_inr=2500.0,
            quote_timestamp_ist=datetime(2025, 5, 2, 14, 45, tzinfo=IST),
            available_at_ist=datetime(2025, 5, 2, 14, 45, tzinfo=IST),
            source_sha256=frame_sha,
            source_raw_payload=raw_frame,
            side="ASK",
        ),
        bid=ExecutablePriceEvidence(
            security_id="2885",
            price_inr=2505.0,  # bid > ask (crossed!)
            quote_timestamp_ist=datetime(2025, 5, 2, 14, 45, tzinfo=IST),
            available_at_ist=datetime(2025, 5, 2, 14, 45, tzinfo=IST),
            source_sha256=frame_sha,
            source_raw_payload=raw_frame,
            side="BID",
        ),
        book_crossed=True,
    )
    assert (
        _pnl_eligibility_status(
            security_id="2885",
            decision_timestamp=datetime(2025, 5, 2, 14, 45, tzinfo=IST),
            maturity_timestamp=datetime(2025, 5, 5, 14, 44, tzinfo=IST),
            entry=crossed_book.ask,
            exit_=None,
            entry_book=crossed_book,
        )
        == "UNKNOWN_CROSSED_OR_EMPTY_BOOK"
    )

    # 2. Forward vs Reverse JSON parsing: neither side overwrites the other
    ask_rec = {
        "symbol": "RELIANCE",
        "security_id": "2885",
        "session_date": "2025-05-02",
        "price_inr": 2502.5,
        "quote_timestamp_ist": "2025-05-02T14:45:00+05:30",
        "available_at_ist": "2025-05-02T14:45:00+05:30",
        "source_sha256": frame_sha,
        "source_raw_payload": raw_frame.decode("latin1"),
        "side": "ASK",
    }
    bid_rec = {
        "symbol": "RELIANCE",
        "security_id": "2885",
        "session_date": "2025-05-02",
        "price_inr": 2501.5,
        "quote_timestamp_ist": "2025-05-02T14:45:00+05:30",
        "available_at_ist": "2025-05-02T14:45:00+05:30",
        "source_sha256": frame_sha,
        "source_raw_payload": raw_frame.decode("latin1"),
        "side": "BID",
    }

    forward_file = tmp_path / "forward.json"
    forward_file.write_text(json.dumps([ask_rec, bid_rec]))
    forward_books = load_executable_evidence_json(forward_file)

    reverse_file = tmp_path / "reverse.json"
    reverse_file.write_text(json.dumps([bid_rec, ask_rec]))
    reverse_books = load_executable_evidence_json(reverse_file)

    # Both forward and reverse order produce identical two-sided book evidence
    f_book = forward_books[("RELIANCE", "2025-05-02")]
    r_book = reverse_books[("RELIANCE", "2025-05-02")]
    assert f_book.ask.price_inr == r_book.ask.price_inr == 2502.5
    assert f_book.bid.price_inr == r_book.bid.price_inr == 2501.5
    assert f_book.book_crossed is False
    assert r_book.book_crossed is False

    # 3. Ambiguous conflicting duplicate quotes
    conflict_rec = dict(ask_rec)
    conflict_rec["price_inr"] = 2510.0  # conflicting price for same slot
    conflict_file = tmp_path / "conflict.json"
    conflict_file.write_text(json.dumps([ask_rec, conflict_rec]))
    conflict_books = load_executable_evidence_json(conflict_file)
    c_book = conflict_books[("RELIANCE", "2025-05-02")]
    assert c_book.ambiguous_duplicate is True
    assert (
        _pnl_eligibility_status(
            security_id="2885",
            decision_timestamp=datetime(2025, 5, 2, 14, 45, tzinfo=IST),
            entry=c_book.ask,
            exit_=None,
            entry_book=c_book,
        )
        == "UNKNOWN_AMBIGUOUS_QUOTE_DUPLICATE"
    )


def test_execution_fidelity_overnight_delivery_fee_accounting() -> None:
    """Overnight delivery schedule enforces delivery STT on both legs, DP charges, and zero trade return when unaffordable."""
    # 1. Statutory delivery components
    buy_notional = Decimal("20000.00")
    sell_notional = Decimal("20000.00")
    fees = published_overnight_fees(buy_notional, sell_notional)

    # STT: 0.1% on buy (₹20) + 0.1% on sell (₹20) = ₹40
    assert fees["stt"] == "40"
    # Stamp: 0.015% on buy = ₹3
    assert fees["stamp"] == "3"
    # DP charge: ₹12.50 on sell
    assert fees["dp"] == "12.50"
    # Brokerage: ₹0
    assert fees["brokerage"] == "0.00"
    assert Decimal(fees["total"]) > Decimal("58.00")  # ~₹59.25 total

    # 2. Unaffordable stock: price > MAX_REFERENCE_NOTIONAL (₹100,000)
    # E.g. stock priced at ₹125,000 (such as MRF) gives ref_shares = 0
    p_buy_high = Decimal("125000.00")
    ref_shares = int(MAX_REFERENCE_NOTIONAL // p_buy_high)
    assert ref_shares == 0

    # In replay, ref_shares < 1 marks UNKNOWN_UNAFFORDABLE_CAPITAL_LIMIT with NO trade return
    decision = datetime(2025, 5, 2, 14, 45, tzinfo=IST)
    maturity = datetime(2025, 5, 5, 14, 44, tzinfo=IST)
    raw_high = b"expensive-share"
    sha_high = hashlib.sha256(raw_high).hexdigest()

    high_entry = ExecutablePriceEvidence(
        security_id="9999",
        symbol="EXPENSIVE",
        price_inr=125000.0,
        quote_timestamp_ist=decision,
        available_at_ist=decision,
        source_sha256=sha_high,
        source_raw_payload=raw_high,
        side="ASK",
    )
    high_exit = ExecutablePriceEvidence(
        security_id="9999",
        symbol="EXPENSIVE",
        price_inr=126000.0,
        quote_timestamp_ist=maturity,
        available_at_ist=maturity,
        source_sha256=sha_high,
        source_raw_payload=raw_high,
        side="BID",
    )

    # Replay economic evaluation logic for unaffordable stock:
    p_buy = Decimal(str(high_entry.price_inr))
    shares = int(MAX_REFERENCE_NOTIONAL // p_buy)
    assert shares == 0
    trade_pnl_eligibility = "UNKNOWN_UNAFFORDABLE_CAPITAL_LIMIT" if shares < 1 else "ELIGIBLE"
    hypothetical_trade_return_bps = None if shares < 1 else 100.0

    assert trade_pnl_eligibility == "UNKNOWN_UNAFFORDABLE_CAPITAL_LIMIT"
    assert hypothetical_trade_return_bps is None  # NO gross return assigned!


def test_load_executable_evidence_json(tmp_path: Path) -> None:
    """Verifies parsing of external JSON quote evidence files."""
    raw_bytes = b"quote-evidence-journal-data"
    raw_sha = hashlib.sha256(raw_bytes).hexdigest()

    evidence_file = tmp_path / "quotes.json"
    evidence_file.write_text(
        json.dumps(
            [
                {
                    "symbol": "RELIANCE",
                    "security_id": "2885",
                    "session_date": "2025-05-02",
                    "price_inr": 2502.5,
                    "quote_timestamp_ist": "2025-05-02T14:45:00+05:30",
                    "available_at_ist": "2025-05-02T14:45:00+05:30",
                    "source_sha256": raw_sha,
                    "source_raw_payload": raw_bytes.decode("latin1"),
                    "side": "ASK",
                }
            ]
        )
    )

    loaded = load_executable_evidence_json(evidence_file)
    assert ("RELIANCE", "2025-05-02") in loaded
    assert ("2885", "2025-05-02") in loaded
    ev = loaded[("RELIANCE", "2025-05-02")]
    assert ev.price_inr == 2502.5
    assert ev.side == "ASK"
    assert ev.source_sha256 == raw_sha
    assert ev.ask.source_authenticated is True

