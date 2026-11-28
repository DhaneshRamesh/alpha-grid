# ruff: noqa: E501
"""Frozen, offline Fusion M1 challenger; never an order-generation path.

The challenger uses only completed Dhan one-minute bars.  At 14:45 IST it
uses the close reference labelled 14:44 and predicts the corresponding close
reference in the next observed trading session.  Prices are reference prices,
not fills.  Raw file bytes are hash-verified before parsing.
"""

from __future__ import annotations

import hashlib
import json
import pickle
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import numpy as np
import torch
from numpy.typing import NDArray
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import QuantileRegressor
from torch import Tensor, nn
from torch.nn import functional as F

from quant.acquisition.calendar import IST
from quant.apps.historical_simulator import published_intraday_fees
from quant.research.m1_pipeline import (
    CALIBRATION_END_DATE,
    CALIBRATION_START_DATE,
    CORPORATE_ACTION_EX_DATES,
    RESERVED_HOLDOUT_STOCKS,
    SPECIAL_DR_DATES,
    TEST_HOLDOUT_START_DATE,
    TRAIN_END_DATE,
    TRAIN_START_DATE,
    calculate_features_single,
)

FUSION_MODEL_VERSION = "alpha-grid-fusion-m1-challenger-v4"
FUSION_SCHEMA_VERSION = "alpha-grid-fusion-m1-artifact-v4"
SEQUENCE_MINUTES = 60
DECISION_TIME = time(14, 45)
REFERENCE_TIME = time(14, 44)
QUANTILES: tuple[float, float, float] = (0.10, 0.50, 0.90)
SEQUENCE_FEATURE_NAMES: tuple[str, ...] = (
    "one_minute_return_bps",
    "high_low_range_bps",
    "close_open_bps",
    "relative_minute_volume",
    "sequence_cumulative_return_bps",
)
TABULAR_FEATURE_NAMES: tuple[str, ...] = (
    "past_5m_return_bps",
    "breakout_distance_bps",
    "relative_volume_15m",
    "realized_volatility_15m_bps",
    "normalized_time_of_day",
)
FROZEN_CONFIG: dict[str, int | float] = {
    "seed": 20261112,
    "tcn_channels": 8,
    "tcn_kernel_size": 3,
    "tcn_epochs": 30,
    "tcn_oof_epochs": 15,
    "tcn_batch_size": 128,
    "tcn_learning_rate": 0.002,
    "hgb_max_iter": 100,
    "hgb_max_depth": 3,
    "hgb_min_samples_leaf": 40,
    "fusion_alpha": 0.01,
    "reference_notional_inr": 5000,
    "residual_friction_bps": 20,
    "slippage_bps": 2,
    "minimum_net_lower_quantile_bps": 5,
}


@dataclass(frozen=True, slots=True)
class FusionExample:
    symbol: str
    security_id: str
    date: str
    exit_date: str
    tabular: tuple[float, float, float, float, float]
    sequence: NDArray[np.float64]
    entry_reference_inr: float
    exit_reference_inr: float
    forward_return_bps: float


@dataclass(frozen=True, slots=True)
class SequenceScaler:
    mean: NDArray[np.float64]
    scale: NDArray[np.float64]

    @classmethod
    def fit(cls, sequences: NDArray[np.float64]) -> SequenceScaler:
        if sequences.ndim != 3 or sequences.shape[1:] != (SEQUENCE_MINUTES, 5):
            raise ValueError("expected [samples, 60, 5] sequence tensor")
        mean = sequences.mean(axis=(0, 1))
        scale = sequences.std(axis=(0, 1))
        return cls(mean=mean, scale=np.where(scale == 0.0, 1.0, scale))

    def transform(self, sequences: NDArray[np.float64]) -> NDArray[np.float64]:
        return ((sequences - self.mean) / self.scale).astype(np.float64)

    def to_dict(self) -> dict[str, list[float]]:
        return {"mean": self.mean.tolist(), "scale": self.scale.tolist()}


class TemporalConvQuantiles(nn.Module):
    """Small causal TCN with 3 frozen quantile outputs, CPU only."""

    def __init__(self, channels: int = 8, kernel_size: int = 3) -> None:
        super().__init__()
        self.kernel_size = kernel_size
        self.conv_a = nn.Conv1d(5, channels, kernel_size)
        self.conv_b = nn.Conv1d(channels, channels, kernel_size)
        self.head = nn.Linear(channels, len(QUANTILES))

    def forward(self, sequence: Tensor) -> Tensor:
        x = sequence.transpose(1, 2)
        x = F.relu(self.conv_a(F.pad(x, (self.kernel_size - 1, 0))))
        x = F.relu(self.conv_b(F.pad(x, (self.kernel_size - 1, 0))))
        return self.head(x[:, :, -1])


def _pinball_loss(prediction: Tensor, outcome: Tensor) -> Tensor:
    levels = torch.tensor(QUANTILES, dtype=prediction.dtype, device=prediction.device)
    error = outcome[:, None] - prediction
    return torch.maximum(levels * error, (levels - 1.0) * error).mean()


def _causal_sequence(day: dict[time, dict[str, float]]) -> NDArray[np.float64] | None:
    start = datetime.combine(datetime(2000, 1, 1), REFERENCE_TIME) - timedelta(
        minutes=SEQUENCE_MINUTES - 1
    )
    stamps = [
        (start + timedelta(minutes=index)).time() for index in range(SEQUENCE_MINUTES)
    ]
    prior = (start - timedelta(minutes=1)).time()
    bars = [day.get(stamp) for stamp in stamps]
    previous = day.get(prior)
    if previous is None or any(bar is None for bar in bars):
        return None
    valid = [bar for bar in bars if bar is not None]
    volumes = np.array([float(bar["v"]) for bar in valid], dtype=np.float64)
    volume_mean = float(np.mean(volumes))
    first_close = float(previous["c"])
    rows: list[list[float]] = []
    prev_close = first_close
    for bar in valid:
        close = float(bar["c"])
        open_ = float(bar["o"])
        if min(prev_close, close, open_) <= 0:
            return None
        rows.append(
            [
                (close / prev_close - 1.0) * 10_000.0,
                (float(bar["h"]) - float(bar["l"])) / close * 10_000.0,
                (close / open_ - 1.0) * 10_000.0,
                float(np.log1p(float(bar["v"]) / max(volume_mean, 1e-9))),
                (close / first_close - 1.0) * 10_000.0,
            ]
        )
        prev_close = close
    return np.asarray(rows, dtype=np.float64)


def _eligible_date(symbol: str, date: str) -> bool:
    return (
        symbol not in RESERVED_HOLDOUT_STOCKS
        and date < TEST_HOLDOUT_START_DATE
        and date not in CORPORATE_ACTION_EX_DATES.get(symbol, set())
        and date not in SPECIAL_DR_DATES
    )


def build_examples(
    bars_by_symbol_date: dict[str, dict[str, dict[time, dict[str, float]]]],
    universe_ids: dict[str, str],
) -> list[FusionExample]:
    """Construct one causal, next-session candidate per eligible stock/session."""
    examples: list[FusionExample] = []
    for symbol, by_date in sorted(bars_by_symbol_date.items()):
        dates = sorted(by_date)
        for current, following in zip(dates, dates[1:], strict=False):
            if not _eligible_date(symbol, current) or not _eligible_date(
                symbol, following
            ):
                continue
            # A very large gap is neither a normal weekend nor an auditable next session.
            if (
                datetime.fromisoformat(following) - datetime.fromisoformat(current)
            ).days > 5:
                continue
            current_bars, next_bars = by_date[current], by_date[following]
            sequence = _causal_sequence(current_bars)
            tabular, abstain = calculate_features_single(
                symbol,
                datetime.combine(
                    datetime.fromisoformat(current), DECISION_TIME, tzinfo=IST
                ),
                current_bars,
            )
            entry, exit_ = (
                current_bars.get(REFERENCE_TIME),
                next_bars.get(REFERENCE_TIME),
            )
            if (
                sequence is None
                or tabular is None
                or abstain is not None
                or entry is None
                or exit_ is None
            ):
                continue
            entry_close, exit_close = float(entry["c"]), float(exit_["c"])
            if min(entry_close, exit_close) <= 0:
                continue
            examples.append(
                FusionExample(
                    symbol=symbol,
                    security_id=universe_ids[symbol],
                    date=current,
                    exit_date=following,
                    tabular=tabular,
                    sequence=sequence,
                    entry_reference_inr=entry_close,
                    exit_reference_inr=exit_close,
                    forward_return_bps=(exit_close / entry_close - 1.0) * 10_000.0,
                )
            )
    return examples


def split_examples(
    examples: Sequence[FusionExample],
) -> tuple[list[FusionExample], list[FusionExample]]:
    train = [row for row in examples if TRAIN_START_DATE <= row.date <= TRAIN_END_DATE]
    calibration = [
        row
        for row in examples
        if CALIBRATION_START_DATE <= row.date <= CALIBRATION_END_DATE
    ]
    if not train or not calibration:
        raise ValueError("fusion training/calibration split is empty")
    return train, calibration


def _arrays(
    examples: Sequence[FusionExample],
) -> tuple[NDArray[np.float64], NDArray[np.float64], NDArray[np.float64]]:
    return (
        np.asarray([row.tabular for row in examples], dtype=np.float64),
        np.stack([row.sequence for row in examples]).astype(np.float64),
        np.asarray([row.forward_return_bps for row in examples], dtype=np.float64),
    )


def fit_tabular_quantiles(
    features: NDArray[np.float64],
    outcome: NDArray[np.float64],
    seed: int,
) -> list[HistGradientBoostingRegressor]:
    return [
        HistGradientBoostingRegressor(
            loss="quantile",
            quantile=quantile,
            max_iter=int(FROZEN_CONFIG["hgb_max_iter"]),
            max_depth=int(FROZEN_CONFIG["hgb_max_depth"]),
            learning_rate=0.05,
            l2_regularization=1.0,
            min_samples_leaf=int(FROZEN_CONFIG["hgb_min_samples_leaf"]),
            random_state=seed,
        ).fit(features, outcome)
        for quantile in QUANTILES
    ]


def train_temporal_quantiles(
    sequences: NDArray[np.float64],
    outcome: NDArray[np.float64],
    *,
    seed: int,
    epochs: int,
) -> TemporalConvQuantiles:
    torch.manual_seed(seed)
    torch.use_deterministic_algorithms(True, warn_only=True)
    model = TemporalConvQuantiles(
        int(FROZEN_CONFIG["tcn_channels"]), int(FROZEN_CONFIG["tcn_kernel_size"])
    ).cpu()
    optimizer = torch.optim.AdamW(
        model.parameters(),
        lr=float(FROZEN_CONFIG["tcn_learning_rate"]),
        weight_decay=0.01,
    )
    x = torch.tensor(sequences, dtype=torch.float32)
    y = torch.tensor(outcome, dtype=torch.float32)
    batch_size = int(FROZEN_CONFIG["tcn_batch_size"])
    model.train()
    for _ in range(epochs):
        for start in range(0, len(x), batch_size):
            end = start + batch_size
            optimizer.zero_grad(set_to_none=True)
            loss = _pinball_loss(model(x[start:end]), y[start:end])
            loss.backward()
            nn.utils.clip_grad_norm_(model.parameters(), max_norm=1.0)
            optimizer.step()
    return model.eval()


def _predict_tcn(
    model: TemporalConvQuantiles, sequence: NDArray[np.float64]
) -> NDArray[np.float64]:
    with torch.no_grad():
        return (
            model(torch.tensor(sequence, dtype=torch.float32))
            .cpu()
            .numpy()
            .astype(np.float64)
        )


def _ordered(values: NDArray[np.float64]) -> NDArray[np.float64]:
    return np.sort(values, axis=1)


def _branch_predictions(
    tabular_models: Sequence[HistGradientBoostingRegressor],
    temporal_model: TemporalConvQuantiles,
    tabular: NDArray[np.float64],
    sequence: NDArray[np.float64],
) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    tabular_pred = _ordered(
        np.column_stack([model.predict(tabular) for model in tabular_models])
    )
    return tabular_pred, _ordered(_predict_tcn(temporal_model, sequence))


def chronological_oof_predictions(
    examples: Sequence[FusionExample],
    *,
    seed: int,
) -> tuple[NDArray[np.float64], NDArray[np.float64], NDArray[np.float64]]:
    """OOF branch forecasts; each fold trains strictly before its validation dates."""
    dates = sorted({row.date for row in examples})
    if len(dates) < 20:
        raise ValueError(
            "insufficient independent sessions for chronological OOF fusion"
        )
    chunks = np.array_split(np.asarray(dates, dtype=object), 4)
    result_tab: list[NDArray[np.float64]] = []
    result_seq: list[NDArray[np.float64]] = []
    result_y: list[NDArray[np.float64]] = []
    for fold, validation_dates in enumerate(chunks[1:], start=1):
        valid_set = set(validation_dates.tolist())
        first_validation = validation_dates[0]
        embargo = (
            (datetime.fromisoformat(first_validation) - timedelta(days=1))
            .date()
            .isoformat()
        )
        fit_rows = [
            row for row in examples if row.date <= embargo and row.date not in valid_set
        ]
        valid_rows = [row for row in examples if row.date in valid_set]
        if len(fit_rows) < 20 or not valid_rows:
            continue
        x_fit, s_fit, y_fit = _arrays(fit_rows)
        x_valid, s_valid, y_valid = _arrays(valid_rows)
        scaler = SequenceScaler.fit(s_fit)
        tabular = fit_tabular_quantiles(x_fit, y_fit, seed + fold)
        temporal = train_temporal_quantiles(
            scaler.transform(s_fit),
            y_fit,
            seed=seed + fold,
            epochs=int(FROZEN_CONFIG["tcn_oof_epochs"]),
        )
        p_tab, p_seq = _branch_predictions(
            tabular, temporal, x_valid, scaler.transform(s_valid)
        )
        result_tab.append(p_tab)
        result_seq.append(p_seq)
        result_y.append(y_valid)
    if not result_y:
        raise ValueError("no valid chronological OOF folds")
    return np.vstack(result_tab), np.vstack(result_seq), np.concatenate(result_y)


def fit_fusion_quantiles(
    tabular_oof: NDArray[np.float64],
    temporal_oof: NDArray[np.float64],
    outcome: NDArray[np.float64],
) -> list[QuantileRegressor]:
    return [
        QuantileRegressor(
            quantile=quantile,
            alpha=float(FROZEN_CONFIG["fusion_alpha"]),
            solver="highs",
        ).fit(np.column_stack((tabular_oof[:, index], temporal_oof[:, index])), outcome)
        for index, quantile in enumerate(QUANTILES)
    ]


def fuse_quantiles(
    models: Sequence[QuantileRegressor],
    tabular: NDArray[np.float64],
    temporal: NDArray[np.float64],
) -> NDArray[np.float64]:
    return _ordered(
        np.column_stack(
            [
                model.predict(np.column_stack((tabular[:, index], temporal[:, index])))
                for index, model in enumerate(models)
            ]
        )
    )


def _cdf_from_quantiles(
    values: NDArray[np.float64], threshold: float
) -> NDArray[np.float64]:
    low, mid, high = values[:, 0], values[:, 1], values[:, 2]
    result = np.empty(len(values), dtype=np.float64)
    below = threshold <= low
    middle_low = (threshold > low) & (threshold <= mid)
    middle_high = (threshold > mid) & (threshold <= high)
    above = threshold > high
    result[below] = np.clip(
        0.10 * threshold / np.maximum(np.abs(low[below]), 1.0), 0.0, 0.10
    )
    result[middle_low] = 0.10 + 0.40 * (threshold - low[middle_low]) / np.maximum(
        mid[middle_low] - low[middle_low], 1e-9
    )
    result[middle_high] = 0.50 + 0.40 * (threshold - mid[middle_high]) / np.maximum(
        high[middle_high] - mid[middle_high], 1e-9
    )
    result[above] = np.clip(
        0.90 + 0.10 * (threshold - high[above]) / np.maximum(np.abs(high[above]), 1.0),
        0.90,
        1.0,
    )
    return np.clip(result, 0.0, 1.0)


def probability_above(
    quantiles: NDArray[np.float64], threshold_bps: float
) -> NDArray[np.float64]:
    return 1.0 - _cdf_from_quantiles(quantiles, threshold_bps)


def brier_score(outcome: NDArray[np.int_], probability: NDArray[np.float64]) -> float:
    return float(np.mean((outcome - probability) ** 2))


def _paise(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def reference_economics(
    selected: Iterable[tuple[FusionExample, float]],
) -> dict[str, Any]:
    """Reference-only economics; never labels historical close prices as fills."""
    rows: list[dict[str, Any]] = []
    for example, score in selected:
        entry = Decimal(str(example.entry_reference_inr))
        exit_ = Decimal(str(example.exit_reference_inr))
        shares = int(Decimal(str(FROZEN_CONFIG["reference_notional_inr"])) // entry)
        if shares < 1:
            continue
        buy, sell = entry * shares, exit_ * shares
        fees = published_intraday_fees(buy, sell)
        gross = _paise(sell - buy)
        residual = _paise(
            buy * Decimal(str(FROZEN_CONFIG["residual_friction_bps"])) / Decimal(10_000)
        )
        slippage = _paise(
            buy * Decimal(str(FROZEN_CONFIG["slippage_bps"])) / Decimal(10_000)
        )
        net = _paise(gross - Decimal(fees["total"]) - residual - slippage)
        rows.append(
            {
                "date": example.date,
                "symbol": example.symbol,
                "exit_date": example.exit_date,
                "score_lower_quantile_bps": round(score, 6),
                "shares": shares,
                "gross_reference_inr": str(gross),
                "fees_inr": fees,
                "residual_friction_inr": str(residual),
                "slippage_inr": str(slippage),
                "net_reference_inr": str(net),
                "actual_fill": False,
            }
        )
    nets = np.asarray(
        [float(row["net_reference_inr"]) for row in rows], dtype=np.float64
    )
    report = {
        "economic_status": "REFERENCE_ONLY_UNVERIFIED_INTRADAY_PRICE_BASIS",
        "selected_sessions": len(rows),
        "gross_reference_inr": str(
            sum((Decimal(row["gross_reference_inr"]) for row in rows), Decimal(0))
        ),
        "net_reference_inr": str(
            sum((Decimal(row["net_reference_inr"]) for row in rows), Decimal(0))
        ),
        "mean_session_net_inr": float(nets.mean()) if len(nets) else 0.0,
        "downside_session_fraction": float(np.mean(nets < 0.0)) if len(nets) else 0.0,
        "trades": rows,
    }
    report["session_bootstrap_95pct_mean_net_inr"] = bootstrap_session_mean(rows)
    return report


def choose_one_per_session(
    examples: Sequence[FusionExample],
    quantiles: NDArray[np.float64],
    *,
    conditional: bool,
) -> list[tuple[FusionExample, float]]:
    cost_and_margin = (
        sum(
            float(FROZEN_CONFIG[key])
            for key in (
                "residual_friction_bps",
                "slippage_bps",
                "minimum_net_lower_quantile_bps",
            )
        )
        + 3.0
    )
    grouped: dict[str, list[tuple[FusionExample, float]]] = {}
    for example, prediction in zip(examples, quantiles, strict=True):
        grouped.setdefault(example.date, []).append((example, float(prediction[0])))
    selected: list[tuple[FusionExample, float]] = []
    for date in sorted(grouped):
        choices = sorted(
            grouped[date], key=lambda item: (-item[1], item[0].security_id)
        )
        if conditional and choices[0][1] <= cost_and_margin:
            continue
        selected.append(choices[0])
    return selected


def bootstrap_session_mean(
    rows: Sequence[dict[str, Any]], *, seed: int = 20261112, repetitions: int = 1000
) -> tuple[float, float] | None:
    values = np.asarray(
        [float(row["net_reference_inr"]) for row in rows], dtype=np.float64
    )
    if len(values) < 2:
        return None
    rng = np.random.default_rng(seed)
    draws = np.asarray(
        [
            rng.choice(values, len(values), replace=True).mean()
            for _ in range(repetitions)
        ]
    )
    return float(np.quantile(draws, 0.025)), float(np.quantile(draws, 0.975))


@dataclass(slots=True)
class FusionM1:
    tabular_models: list[HistGradientBoostingRegressor]
    temporal_model: TemporalConvQuantiles
    sequence_scaler: SequenceScaler
    fusion_models: list[QuantileRegressor]
    metadata: dict[str, Any]

    def predict_quantiles(
        self, tabular: NDArray[np.float64], sequence: NDArray[np.float64]
    ) -> dict[str, NDArray[np.float64]]:
        tabular_pred, temporal_pred = _branch_predictions(
            self.tabular_models,
            self.temporal_model,
            tabular,
            self.sequence_scaler.transform(sequence),
        )
        return {
            "tabular": tabular_pred,
            "temporal": temporal_pred,
            "fusion": fuse_quantiles(self.fusion_models, tabular_pred, temporal_pred),
        }

    def save(self, output_dir: Path) -> tuple[Path, Path]:
        output_dir.mkdir(parents=True, exist_ok=False)
        weights = output_dir / "fusion-m1.pt"
        metadata = output_dir / "fusion-m1.meta.json"
        torch.save({"temporal_state": self.temporal_model.state_dict()}, weights)
        blob = pickle.dumps(
            {
                "tabular": self.tabular_models,
                "fusion": self.fusion_models,
                "scaler": self.sequence_scaler,
            },
            protocol=5,
        )
        (output_dir / "fusion-m1.sklearn.pkl").write_bytes(blob)
        model_hashes = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (weights, output_dir / "fusion-m1.sklearn.pkl")
        }
        metadata.write_text(
            json.dumps(
                {
                    **self.metadata,
                    "model_version": FUSION_MODEL_VERSION,
                    "schema_version": FUSION_SCHEMA_VERSION,
                    "model_hashes": model_hashes,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return weights, metadata

    @classmethod
    def load(cls, output_dir: Path) -> FusionM1:
        """Load only a complete artifact whose model bytes match its manifest."""
        metadata = json.loads((output_dir / "fusion-m1.meta.json").read_text())
        if metadata.get("model_version") != FUSION_MODEL_VERSION:
            raise ValueError("FUSION_MODEL_VERSION_MISMATCH")
        expected = metadata.get("model_hashes")
        if not isinstance(expected, dict):
            raise ValueError("FUSION_MODEL_HASHES_MISSING")
        filenames = ("fusion-m1.pt", "fusion-m1.sklearn.pkl")
        for filename in filenames:
            actual = hashlib.sha256((output_dir / filename).read_bytes()).hexdigest()
            if expected.get(filename) != actual:
                raise ValueError(f"FUSION_MODEL_HASH_MISMATCH:{filename}")
        payload = pickle.loads((output_dir / "fusion-m1.sklearn.pkl").read_bytes())
        temporal = TemporalConvQuantiles(
            channels=int(FROZEN_CONFIG["tcn_channels"]),
            kernel_size=int(FROZEN_CONFIG["tcn_kernel_size"]),
        ).cpu()
        state = torch.load(
            output_dir / "fusion-m1.pt", map_location="cpu", weights_only=True
        )
        temporal.load_state_dict(state["temporal_state"])
        return cls(
            payload["tabular"],
            temporal.eval(),
            payload["scaler"],
            payload["fusion"],
            metadata,
        )


def train_fusion(
    train: Sequence[FusionExample], dataset_snapshot_root: str
) -> FusionM1:
    x, sequence, y = _arrays(train)
    seed = int(FROZEN_CONFIG["seed"])
    tabular = fit_tabular_quantiles(x, y, seed)
    scaler = SequenceScaler.fit(sequence)
    temporal = train_temporal_quantiles(
        scaler.transform(sequence),
        y,
        seed=seed,
        epochs=int(FROZEN_CONFIG["tcn_epochs"]),
    )
    oof_tab, oof_seq, oof_y = chronological_oof_predictions(train, seed=seed)
    fusion = fit_fusion_quantiles(oof_tab, oof_seq, oof_y)
    return FusionM1(
        tabular,
        temporal,
        scaler,
        fusion,
        {
            "dataset_snapshot_root_sha256": dataset_snapshot_root,
            "config": FROZEN_CONFIG,
            "quantiles": QUANTILES,
            "sequence_feature_names": SEQUENCE_FEATURE_NAMES,
            "tabular_feature_names": TABULAR_FEATURE_NAMES,
            "oof_samples": len(oof_y),
        },
    )


def evaluation_report(
    model: FusionM1, calibration: Sequence[FusionExample], dataset_root: str
) -> dict[str, Any]:
    x, sequence, outcome = _arrays(calibration)
    predictions = model.predict_quantiles(x, sequence)
    cost = float(
        FROZEN_CONFIG["residual_friction_bps"] + FROZEN_CONFIG["slippage_bps"] + 3.0
    )
    favorable = (outcome > cost).astype(np.int_)
    adverse = (outcome < -cost).astype(np.int_)
    arms: dict[str, Any] = {"NO_TRADE": reference_economics([])}
    baseline = choose_one_per_session(
        calibration,
        np.zeros((len(calibration), len(QUANTILES)), dtype=np.float64),
        conditional=False,
    )
    arms["UNCONDITIONAL"] = reference_economics(baseline)
    metrics: dict[str, Any] = {}
    for name, quantiles in predictions.items():
        p_fav, p_adv = (
            probability_above(quantiles, cost),
            _cdf_from_quantiles(quantiles, -cost),
        )
        selected = choose_one_per_session(calibration, quantiles, conditional=True)
        economics = reference_economics(selected)
        arms[name.upper()] = economics
        metrics[name] = {
            "brier_favorable": brier_score(favorable, p_fav),
            "brier_adverse": brier_score(adverse, p_adv),
            "mean_predicted_q10_bps": float(np.mean(quantiles[:, 0])),
            "mean_model_disagreement_bps": float(
                np.mean(
                    np.abs(predictions["tabular"][:, 1] - predictions["temporal"][:, 1])
                )
            ),
            "coverage": len(selected) / len({row.date for row in calibration})
            if calibration
            else 0.0,
        }
    return {
        "model_version": FUSION_MODEL_VERSION,
        "dataset_snapshot_root_sha256": dataset_root,
        "target": {
            "decision_time_ist": "14:45",
            "entry_reference_label_ist": "14:44",
            "exit_reference_label_ist": "next_session_14:44",
            "horizon": "one observed trading session",
            "actual_fill": False,
        },
        "eligibility": "EXPLORATORY_REFERENCE_ONLY_UNVERIFIED_INTRADAY_PRICE_BASIS",
        "calibration_samples": len(calibration),
        "metrics": metrics,
        "arms": arms,
    }


def _development_manifest_row(row: dict[str, Any]) -> bool:
    """Decide from manifest metadata before opening any raw response bytes."""
    if row.get("is_reserved_stock") or row.get("is_temporal_holdout"):
        return False
    # A crossing acquisition response is holdout-contaminated even if it also
    # contains pre-holdout bars.  Its end is the final ISO date in the key.
    return str(row["key"])[-10:] <= TEST_HOLDOUT_START_DATE


def load_verified_hdd_bars(
    hdd_root: Path, *, include_holdout: bool = False
) -> tuple[dict[str, dict[str, dict[time, dict[str, float]]]], dict[str, str], str]:
    """Load hash-verified minute bars, development-only unless explicitly requested."""
    manifest_path = (
        hdd_root / "historical/manifests/research_snapshot_manifest_plain_v2.json"
    )
    if not manifest_path.is_file():
        raise ValueError("HDD_SNAPSHOT_MANIFEST_MISSING")
    manifest = json.loads(manifest_path.read_text())
    bars: dict[str, dict[str, dict[time, dict[str, float]]]] = {}
    universe: dict[str, str] = {}
    raw_dir = hdd_root / "historical/raw-dhan"
    for row in manifest["files"]:
        symbol, sid = row["symbol"], row["security_id"]
        if not include_holdout and (
            not _development_manifest_row(row) or symbol in RESERVED_HOLDOUT_STOCKS
        ):
            continue
        source = raw_dir / Path(row["path"]).name
        if not source.is_file():
            raise ValueError(f"HDD_RAW_RESPONSE_MISSING:{row['key']}")
        raw = source.read_bytes()
        if (
            len(raw) != row["byte_size"]
            or hashlib.sha256(raw).hexdigest() != row["sha256"]
        ):
            raise ValueError(f"HDD_RAW_RESPONSE_HASH_MISMATCH:{row['key']}")
        payload = json.loads(raw)
        universe[symbol] = sid
        dates = bars.setdefault(symbol, {})
        for stamp, open_, high, low, close, volume in zip(
            payload.get("timestamp", []),
            payload.get("open", []),
            payload.get("high", []),
            payload.get("low", []),
            payload.get("close", []),
            payload.get("volume", []),
            strict=True,
        ):
            moment = datetime.fromtimestamp(stamp, IST)
            if (
                (not include_holdout and moment.date().isoformat() >= TEST_HOLDOUT_START_DATE)
                or not time(9, 15) <= moment.time() <= time(15, 29)
            ):
                continue
            dates.setdefault(moment.date().isoformat(), {})[moment.time()] = {
                "o": float(open_),
                "h": float(high),
                "l": float(low),
                "c": float(close),
                "v": float(volume),
            }
    return bars, universe, manifest["provenance"]["merkle_root_sha256"]


def load_verified_hdd_examples(hdd_root: Path) -> tuple[list[FusionExample], str]:
    bars, universe, snapshot_root = load_verified_hdd_bars(hdd_root)
    return build_examples(bars, universe), snapshot_root
