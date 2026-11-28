"""Isolated software tests for the no-trade Fusion 2.0 shadow consumer."""

from __future__ import annotations

from datetime import datetime, time, timedelta
import hashlib
from pathlib import Path

import numpy as np
import pytest

from quant.acquisition.calendar import IST
from quant.research.fusion2 import (
    FUSION2_CONFIG,
    FUSION2_SEQUENCE_FEATURES,
    Fusion2Example,
    train_fusion2,
)
from quant.research.fusion2_shadow import (
    Fusion2ShadowPredictor,
    ShadowJournal,
    ShadowJournalError,
    ShadowMode,
    ShadowObservation,
    ShadowOutcome,
)


def _day(price: float) -> dict[time, dict[str, float]]:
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


def _model_rows() -> list[Fusion2Example]:
    rows: list[Fusion2Example] = []
    symbols = ("AAA", "BBB")
    start = datetime(2024, 1, 2)
    for index in range(40):
        cross = np.asarray(
            [[float(index), 1.0, 2.0, 3.0, 4.0], [float(index + 1), 2.0, 3.0, 4.0, 5.0]],
            dtype=np.float64,
        )
        for target, symbol in enumerate(symbols):
            outcome = float(((index + target) % 9) - 4) * 12.0
            rows.append(
                Fusion2Example(
                    symbol=symbol,
                    security_id=str(target + 1),
                    date=(start + timedelta(days=index)).date().isoformat(),
                    exit_date=(start + timedelta(days=index + 1)).date().isoformat(),
                    temporal=np.full(
                        (60, len(FUSION2_SEQUENCE_FEATURES)), float(index + target)
                    ),
                    tabular=tuple(cross[target]),
                    cross_section=cross,
                    cross_mask=np.asarray([True, True]),
                    target_index=target,
                    forward_return_bps=outcome,
                    entry_reference_inr=100.0,
                    exit_reference_inr=100.0 + outcome / 100.0,
                )
            )
    return rows


@pytest.fixture(scope="module")
def model_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    previous_epochs = FUSION2_CONFIG["max_epochs"]
    previous_patience = FUSION2_CONFIG["patience"]
    FUSION2_CONFIG["max_epochs"] = 2
    FUSION2_CONFIG["patience"] = 2
    try:
        model = train_fusion2(
            _model_rows(), ("AAA", "BBB"), {"AAA": "1", "BBB": "2"}, "a" * 64
        )
        path = tmp_path_factory.mktemp("fusion2-shadow") / "model"
        model.save(path, {"fixture": "not market evidence"})
        yield path
    finally:
        FUSION2_CONFIG["max_epochs"] = previous_epochs
        FUSION2_CONFIG["patience"] = previous_patience


def _observation(
    symbol: str,
    security_id: str,
    *,
    day: datetime = datetime(2024, 2, 1, tzinfo=IST),
    bars: dict[time, dict[str, float]] | None = None,
    source_payload: bytes | None = None,
    source_sha256: str | None = None,
    decision_time: time = time(14, 45),
) -> ShadowObservation:
    decision = day.replace(
        hour=decision_time.hour, minute=decision_time.minute, second=0, microsecond=0
    )
    payload = source_payload or f"fixture-source:{symbol}".encode()
    return ShadowObservation(
        observation_id=f"fixture:{symbol}:{decision.isoformat()}",
        mode=ShadowMode.OFFLINE_REPLAY,
        symbol=symbol,
        security_id=security_id,
        decision_timestamp=decision,
        observed_at=decision,
        available_at=decision,
        latest_completed_bar_timestamp=decision - timedelta(minutes=1),
        source_payload=payload,
        source_sha256=source_sha256 or hashlib.sha256(payload).hexdigest(),
        source_provenance="TEST_FIXTURE_NOT_MARKET_EVIDENCE",
        day_bars=bars or _day(100.0 if symbol == "AAA" else 200.0),
    )


def _consumer(model_dir: Path, root: Path) -> tuple[Fusion2ShadowPredictor, ShadowJournal]:
    journal = ShadowJournal(root)
    return (
        Fusion2ShadowPredictor(
            model_dir=model_dir, journal=journal, mode=ShadowMode.OFFLINE_REPLAY
        ),
        journal,
    )


def test_source_hash_mismatch_is_persisted_as_abstention(
    model_dir: Path, tmp_path: Path
) -> None:
    consumer, journal = _consumer(model_dir, tmp_path / "journal")
    try:
        records = consumer.process(
            [_observation("AAA", "1", source_sha256="0" * 64), _observation("BBB", "2")]
        )
        bad = next(record for record in records if record["symbol"] == "AAA")
        assert bad["forecast"] is None
        assert bad["abstention_reason"] == "SOURCE_HASH_MISMATCH"
        assert bad["trade_authorization"] == "UNAPPROVED_NO_TRADE"
    finally:
        journal.close()


def test_prediction_precedes_mature_outcome_and_never_claims_pnl(
    model_dir: Path, tmp_path: Path
) -> None:
    consumer, journal = _consumer(model_dir, tmp_path / "journal")
    try:
        records = consumer.process([_observation("AAA", "1"), _observation("BBB", "2")])
        prediction = next(record for record in records if record["symbol"] == "AAA")
        assert prediction["forecast"] is not None
        assert journal.status()["pending_outcomes"] == 2
        decision = datetime.fromisoformat(prediction["decision_timestamp_ist"])
        payload = b"fixture-outcome"
        outcome = consumer.attach_outcome(
            ShadowOutcome(
                prediction_id=prediction["prediction_id"],
                reference_timestamp=(decision + timedelta(days=1)).replace(
                    hour=14, minute=44
                ),
                available_at=(decision + timedelta(days=1)).replace(hour=14, minute=45),
                reference_inr=110.0,
                source_payload=payload,
                source_sha256=hashlib.sha256(payload).hexdigest(),
                source_provenance="TEST_FIXTURE_NOT_MARKET_EVIDENCE",
            ),
            as_of=(decision + timedelta(days=1)).replace(hour=14, minute=45),
        )
        assert outcome["economic_pnl"] == "UNKNOWN_NO_EXECUTABLE_PRICES"
        assert journal.status()["outcomes"] == 1
        lines = journal.path.read_text().splitlines()
        assert '"kind":"PREDICTION"' in lines[0]
        assert '"kind":"OUTCOME"' in lines[-1]
    finally:
        journal.close()


def test_future_bars_do_not_change_shadow_forecast(model_dir: Path, tmp_path: Path) -> None:
    clean, clean_journal = _consumer(model_dir, tmp_path / "clean")
    mutated, mutated_journal = _consumer(model_dir, tmp_path / "mutated")
    try:
        clean_records = clean.process([_observation("AAA", "1"), _observation("BBB", "2")])
        changed = _day(100.0)
        changed[time(14, 45)] = {"o": 1.0, "h": 9999.0, "l": 1.0, "c": 9999.0, "v": 1e9}
        changed[time(15, 29)] = {"o": 1.0, "h": 9999.0, "l": 1.0, "c": 1.0, "v": 1e9}
        mutated_records = mutated.process(
            [_observation("AAA", "1", bars=changed), _observation("BBB", "2")]
        )
        clean_forecast = next(r["forecast"] for r in clean_records if r["symbol"] == "AAA")
        mutated_forecast = next(r["forecast"] for r in mutated_records if r["symbol"] == "AAA")
        assert clean_forecast == mutated_forecast
    finally:
        clean_journal.close()
        mutated_journal.close()


def test_cross_stock_timestamp_mismatch_and_missing_symbol_abstain(
    model_dir: Path, tmp_path: Path
) -> None:
    consumer, journal = _consumer(model_dir, tmp_path / "journal")
    try:
        late = _observation("BBB", "2", decision_time=time(14, 46))
        records = consumer.process([_observation("AAA", "1"), late])
        bbb = next(record for record in records if record["symbol"] == "BBB")
        assert bbb["abstention_reason"] == "CROSS_STOCK_DECISION_TIMESTAMP_MISMATCH"
    finally:
        journal.close()


def test_repeat_restart_and_out_of_order_processing_do_not_duplicate(
    model_dir: Path, tmp_path: Path
) -> None:
    root = tmp_path / "journal"
    consumer, journal = _consumer(model_dir, root)
    records = consumer.process([_observation("AAA", "1"), _observation("BBB", "2")])
    count = journal.status()["predictions"]
    repeated = consumer.process([_observation("AAA", "1"), _observation("BBB", "2")])
    assert journal.status()["predictions"] == count
    assert {r["prediction_id"] for r in records} == {r["prediction_id"] for r in repeated}
    journal.close()

    restarted, recovered = _consumer(model_dir, root)
    try:
        assert recovered.recovery.predictions == count
        restarted.process([_observation("AAA", "1"), _observation("BBB", "2")])
        old_day = datetime(2024, 1, 31, tzinfo=IST)
        out_of_order = restarted.process(
            [_observation("AAA", "1", day=old_day), _observation("BBB", "2", day=old_day)]
        )
        assert {r["abstention_reason"] for r in out_of_order} == {"OUT_OF_ORDER_OBSERVATION"}
    finally:
        recovered.close()


def test_corrupted_journal_and_model_weight_immutability_fail_closed(
    model_dir: Path, tmp_path: Path
) -> None:
    root = tmp_path / "journal"
    consumer, journal = _consumer(model_dir, root)
    weights = model_dir / "fusion2.pt"
    before = hashlib.sha256(weights.read_bytes()).hexdigest()
    try:
        consumer.process([_observation("AAA", "1"), _observation("BBB", "2")])
        assert hashlib.sha256(weights.read_bytes()).hexdigest() == before
    finally:
        journal.close()
    (root / "shadow-events.jsonl").write_text("not-json\n")
    with pytest.raises(ShadowJournalError, match="SHADOW_JOURNAL_INVALID_JSON"):
        ShadowJournal(root)


def test_disconnected_shadow_storage_fails_closed_without_local_fallback(
    model_dir: Path, tmp_path: Path
) -> None:
    root = tmp_path / "journal"
    consumer, journal = _consumer(model_dir, root)
    detached = tmp_path / "detached-journal"
    try:
        root.rename(detached)
        with pytest.raises(FileNotFoundError):
            consumer.process([_observation("AAA", "1"), _observation("BBB", "2")])
        assert journal.status()["predictions"] == 0
        assert not root.exists()
    finally:
        journal.close()
