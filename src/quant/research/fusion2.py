"""Fusion 2.0: deterministic, offline-only multi-stock return distribution model.

This module has no market-data client, broker client, simulator fill logic, or
strategy approval.  It consumes only the already hash-verified development
snapshot and returns research forecasts which remain disabled in the existing
fail-closed opportunity authority.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import sys
import time as clock
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import torch
from numpy.typing import NDArray
from torch import Tensor, nn
from torch.nn import functional as F
from torch.utils.data import DataLoader, TensorDataset

from quant.acquisition.calendar import IST
from quant.apps.execution_safety import OpportunityRecord, evaluate_opportunity_record
from quant.research.ml_diagnostics import MlDiagnosticLogger
from quant.research.fusion_m1 import (
    REFERENCE_TIME,
    SEQUENCE_MINUTES,
    _causal_sequence,
)
from quant.research.m1_pipeline import (
    CALIBRATION_END_DATE,
    CALIBRATION_START_DATE,
    CORPORATE_ACTION_EX_DATES,
    FEATURE_NAMES,
    RESERVED_HOLDOUT_STOCKS,
    SPECIAL_DR_DATES,
    TEST_HOLDOUT_START_DATE,
    TRAIN_END_DATE,
    TRAIN_START_DATE,
    calculate_features_single,
)

FUSION2_MODEL_VERSION = "alpha-grid-fusion2-v2"
FUSION2_SCHEMA_VERSION = "alpha-grid-fusion2-artifact-v2"
FUSION2_TARGET = "14:44_IST_reference_to_next_observed_session_14:44_IST_reference"
FUSION2_ADVERSE_THRESHOLD_BPS = -25.0
FUSION2_SEQUENCE_FEATURES: tuple[str, ...] = (
    "one_minute_return_bps",
    "high_low_range_bps",
    "close_open_bps",
    "relative_minute_volume_log",
    "rolling_return_5m_bps",
    "rolling_return_15m_bps",
    "rolling_return_30m_bps",
    "rolling_return_60m_bps",
    "rolling_realized_volatility_15m_bps",
)
FUSION2_CONFIG: dict[str, int | float] = {
    "seed": 20261112,
    "channels": 32,
    "kernel_size": 3,
    "dilations": (1, 2, 4),
    "embedding_dim": 48,
    "dropout": 0.15,
    "batch_size": 256,
    "max_epochs": 30,
    "patience": 6,
    "learning_rate": 0.001,
    "weight_decay": 0.01,
    "gradient_clip_norm": 1.0,
    "internal_validation_fraction": 0.20,
}


def _serializable_config() -> dict[str, Any]:
    """Keep tuple-valued runtime configuration stable across JSON round-trips."""
    return {
        **FUSION2_CONFIG,
        "dilations": [int(value) for value in FUSION2_CONFIG["dilations"]],
    }


@dataclass(frozen=True, slots=True)
class Fusion2Example:
    symbol: str
    security_id: str
    date: str
    exit_date: str
    temporal: NDArray[np.float64]
    tabular: tuple[float, float, float, float, float]
    cross_section: NDArray[np.float64]
    cross_mask: NDArray[np.bool_]
    target_index: int
    forward_return_bps: float
    entry_reference_inr: float
    exit_reference_inr: float


@dataclass(frozen=True, slots=True)
class _CurrentObservation:
    symbol: str
    security_id: str
    date: str
    temporal: NDArray[np.float64]
    tabular: tuple[float, float, float, float, float]
    entry_reference_inr: float


@dataclass(frozen=True, slots=True)
class Standardizer:
    mean: NDArray[np.float64]
    scale: NDArray[np.float64]

    @classmethod
    def fit(cls, values: NDArray[np.float64]) -> Standardizer:
        if values.ndim != 2 or not len(values) or not np.all(np.isfinite(values)):
            raise ValueError("FUSION2_STANDARDIZER_INVALID_TRAINING_VALUES")
        mean = values.mean(axis=0)
        scale = values.std(axis=0)
        return cls(mean.astype(np.float64), np.where(scale == 0.0, 1.0, scale))

    def transform(self, values: NDArray[np.float64]) -> NDArray[np.float64]:
        if values.shape[-1] != len(self.mean) or not np.all(np.isfinite(values)):
            raise ValueError("FUSION2_STANDARDIZER_INVALID_VALUES")
        return ((values - self.mean) / self.scale).astype(np.float64)

    def to_dict(self) -> dict[str, list[float]]:
        return {"mean": self.mean.tolist(), "scale": self.scale.tolist()}

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> Standardizer:
        mean = np.asarray(value["mean"], dtype=np.float64)
        scale = np.asarray(value["scale"], dtype=np.float64)
        if mean.ndim != 1 or scale.shape != mean.shape or np.any(scale <= 0):
            raise ValueError("FUSION2_STANDARDIZER_ARTIFACT_INVALID")
        return cls(mean, scale)


@dataclass(frozen=True, slots=True)
class Fusion2Normalizers:
    temporal: Standardizer
    tabular: Standardizer
    cross: Standardizer
    target: Standardizer

    @classmethod
    def fit(cls, rows: Sequence[Fusion2Example]) -> Fusion2Normalizers:
        temporal = np.vstack([row.temporal for row in rows])
        tabular = np.asarray([row.tabular for row in rows], dtype=np.float64)
        present_cross = np.concatenate(
            [row.cross_section[row.cross_mask] for row in rows], axis=0
        )
        target = np.asarray(
            [[row.forward_return_bps] for row in rows], dtype=np.float64
        )
        return cls(
            Standardizer.fit(temporal),
            Standardizer.fit(tabular),
            Standardizer.fit(present_cross),
            Standardizer.fit(target),
        )

    def to_dict(self) -> dict[str, dict[str, list[float]]]:
        return {
            "temporal": self.temporal.to_dict(),
            "tabular": self.tabular.to_dict(),
            "cross": self.cross.to_dict(),
            "target": self.target.to_dict(),
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> Fusion2Normalizers:
        return cls(
            Standardizer.from_dict(value["temporal"]),
            Standardizer.from_dict(value["tabular"]),
            Standardizer.from_dict(value["cross"]),
            Standardizer.from_dict(value["target"]),
        )


def _rolling_sum(values: NDArray[np.float64], width: int) -> NDArray[np.float64]:
    result = np.empty_like(values)
    cumulative = np.concatenate(([0.0], np.cumsum(values)))
    for index in range(len(values)):
        left = max(0, index + 1 - width)
        result[index] = cumulative[index + 1] - cumulative[left]
    return result


def _rolling_std(values: NDArray[np.float64], width: int) -> NDArray[np.float64]:
    result = np.empty_like(values)
    for index in range(len(values)):
        result[index] = np.std(values[max(0, index + 1 - width) : index + 1])
    return result


def multiscale_temporal_features(
    base_sequence: NDArray[np.float64],
) -> NDArray[np.float64]:
    """Add strictly past-or-current rolling features to a 60 completed-bar sequence."""
    if base_sequence.shape != (SEQUENCE_MINUTES, 5):
        raise ValueError("FUSION2_BAD_BASE_SEQUENCE_SHAPE")
    one_minute = base_sequence[:, 0]
    output = np.column_stack(
        (
            one_minute,
            base_sequence[:, 1],
            base_sequence[:, 2],
            base_sequence[:, 3],
            _rolling_sum(one_minute, 5),
            _rolling_sum(one_minute, 15),
            _rolling_sum(one_minute, 30),
            _rolling_sum(one_minute, 60),
            _rolling_std(one_minute, 15),
        )
    )
    if not np.all(np.isfinite(output)):
        raise ValueError("FUSION2_NONFINITE_TEMPORAL_FEATURE")
    return output.astype(np.float64)


def _development_date(symbol: str, date: str) -> bool:
    return (
        symbol not in RESERVED_HOLDOUT_STOCKS
        and date < TEST_HOLDOUT_START_DATE
        and date not in CORPORATE_ACTION_EX_DATES.get(symbol, set())
        and date not in SPECIAL_DR_DATES
    )


def build_multistock_examples(
    bars: dict[str, dict[str, dict[time, dict[str, float]]]],
    universe: dict[str, str],
) -> tuple[list[Fusion2Example], tuple[str, ...]]:
    """Build synchronized contexts without target-availability leakage."""
    symbols = tuple(
        sorted(symbol for symbol in universe if symbol not in RESERVED_HOLDOUT_STOCKS)
    )
    positions = {symbol: index for index, symbol in enumerate(symbols)}
    current: dict[tuple[str, str], _CurrentObservation] = {}
    for symbol in symbols:
        for date, day in sorted(bars.get(symbol, {}).items()):
            if not _development_date(symbol, date):
                continue
            base = _causal_sequence(day)
            tabular, reason = calculate_features_single(
                symbol,
                datetime.combine(
                    datetime.fromisoformat(date), time(14, 45), tzinfo=IST
                ),
                day,
            )
            entry = day.get(REFERENCE_TIME)
            if base is None or tabular is None or reason is not None or entry is None:
                continue
            entry_close = float(entry["c"])
            if entry_close <= 0.0:
                continue
            current[(date, symbol)] = _CurrentObservation(
                symbol,
                universe[symbol],
                date,
                multiscale_temporal_features(base),
                tabular,
                entry_close,
            )

    contexts: dict[str, tuple[NDArray[np.float64], NDArray[np.bool_]]] = {}
    for date in sorted({date for date, _ in current}):
        values = np.zeros((len(symbols), len(FEATURE_NAMES)), dtype=np.float64)
        mask = np.zeros(len(symbols), dtype=np.bool_)
        for symbol in symbols:
            observation = current.get((date, symbol))
            if observation is not None:
                values[positions[symbol]] = observation.tabular
                mask[positions[symbol]] = True
        contexts[date] = values, mask

    examples: list[Fusion2Example] = []
    for symbol in symbols:
        dates = sorted(bars.get(symbol, {}))
        for date, next_date in zip(dates, dates[1:], strict=False):
            observation = current.get((date, symbol))
            exit_bar = bars[symbol][next_date].get(REFERENCE_TIME)
            if (
                observation is None
                or exit_bar is None
                or not _development_date(symbol, next_date)
            ):
                continue
            if (
                datetime.fromisoformat(next_date) - datetime.fromisoformat(date)
            ).days > 5:
                continue
            exit_close = float(exit_bar["c"])
            if exit_close <= 0.0:
                continue
            cross, mask = contexts[date]
            examples.append(
                Fusion2Example(
                    symbol=symbol,
                    security_id=universe[symbol],
                    date=date,
                    exit_date=next_date,
                    temporal=observation.temporal,
                    tabular=observation.tabular,
                    cross_section=cross.copy(),
                    cross_mask=mask.copy(),
                    target_index=positions[symbol],
                    forward_return_bps=(
                        exit_close / observation.entry_reference_inr - 1.0
                    )
                    * 10_000.0,
                    entry_reference_inr=observation.entry_reference_inr,
                    exit_reference_inr=exit_close,
                )
            )
    return examples, symbols


def split_development_examples(
    examples: Sequence[Fusion2Example],
) -> tuple[list[Fusion2Example], list[Fusion2Example]]:
    train = [row for row in examples if TRAIN_START_DATE <= row.date <= TRAIN_END_DATE]
    calibration = [
        row
        for row in examples
        if CALIBRATION_START_DATE <= row.date <= CALIBRATION_END_DATE
    ]
    if not train or not calibration:
        raise ValueError("FUSION2_DEVELOPMENT_PARTITION_EMPTY")
    return train, calibration


class _CausalResidualBlock(nn.Module):
    def __init__(
        self, channels: int, kernel_size: int, dilation: int, dropout: float
    ) -> None:
        super().__init__()
        self.left_padding = (kernel_size - 1) * dilation
        self.conv_a = nn.Conv1d(channels, channels, kernel_size, dilation=dilation)
        self.conv_b = nn.Conv1d(channels, channels, kernel_size, dilation=dilation)
        self.norm_a = nn.GroupNorm(1, channels)
        self.norm_b = nn.GroupNorm(1, channels)
        self.dropout = nn.Dropout(dropout)

    def forward(self, value: Tensor) -> Tensor:
        x = F.pad(value, (self.left_padding, 0))
        x = self.dropout(F.gelu(self.norm_a(self.conv_a(x))))
        x = F.pad(x, (self.left_padding, 0))
        x = self.dropout(F.gelu(self.norm_b(self.conv_b(x))))
        return F.gelu(value + x)


class Fusion2Network(nn.Module):
    """Shared residual TCN + masked cross-sectional encoder + gated fusion."""

    def __init__(
        self,
        *,
        temporal_features: int,
        tabular_features: int,
        cross_features: int,
        channels: int,
        embedding_dim: int,
        kernel_size: int,
        dilations: Sequence[int],
        dropout: float,
    ) -> None:
        super().__init__()
        self.temporal_input = nn.Conv1d(temporal_features, channels, 1)
        self.temporal_blocks = nn.ModuleList(
            [
                _CausalResidualBlock(channels, kernel_size, dilation, dropout)
                for dilation in dilations
            ]
        )
        self.temporal_projection = nn.Sequential(
            nn.Linear(channels, embedding_dim), nn.LayerNorm(embedding_dim), nn.GELU()
        )
        self.tabular_encoder = nn.Sequential(
            nn.LayerNorm(tabular_features),
            nn.Linear(tabular_features, embedding_dim),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(embedding_dim, embedding_dim),
            nn.LayerNorm(embedding_dim),
            nn.GELU(),
        )
        self.cross_encoder = nn.Sequential(
            nn.LayerNorm(cross_features),
            nn.Linear(cross_features, embedding_dim),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(embedding_dim, embedding_dim),
            nn.LayerNorm(embedding_dim),
            nn.GELU(),
        )
        self.cross_projection = nn.Sequential(
            nn.Linear(embedding_dim * 3 + 1, embedding_dim),
            nn.LayerNorm(embedding_dim),
            nn.GELU(),
        )
        self.gates = nn.Sequential(
            nn.Linear(embedding_dim * 3, embedding_dim),
            nn.GELU(),
            nn.Linear(embedding_dim, 3),
        )
        self.expected_head = nn.Linear(embedding_dim, 1)
        self.quantile_center = nn.Linear(embedding_dim, 1)
        self.quantile_lower = nn.Linear(embedding_dim, 1)
        self.quantile_upper = nn.Linear(embedding_dim, 1)
        self.adverse_head = nn.Linear(embedding_dim, 1)

    def forward(
        self,
        temporal: Tensor,
        tabular: Tensor,
        cross: Tensor,
        cross_mask: Tensor,
        target_index: Tensor,
    ) -> dict[str, Tensor]:
        temporal_value = temporal.transpose(1, 2)
        temporal_value = self.temporal_input(temporal_value)
        for block in self.temporal_blocks:
            temporal_value = block(temporal_value)
        temporal_embedding = self.temporal_projection(temporal_value[:, :, -1])
        tabular_embedding = self.tabular_encoder(tabular)
        encoded_cross = self.cross_encoder(cross)
        mask = cross_mask.to(encoded_cross.dtype).unsqueeze(-1)
        count = mask.sum(dim=1).clamp_min(1.0)
        mean = (encoded_cross * mask).sum(dim=1) / count
        centered = (encoded_cross - mean.unsqueeze(1)) * mask
        spread = torch.sqrt((centered.square().sum(dim=1) / count).clamp_min(0.0))
        target = encoded_cross[
            torch.arange(len(encoded_cross), device=cross.device), target_index
        ]
        coverage = count / cross_mask.shape[1]
        cross_embedding = self.cross_projection(
            torch.cat((target, mean, spread, coverage), dim=1)
        )
        stacked = torch.stack(
            (temporal_embedding, tabular_embedding, cross_embedding), dim=1
        )
        gate = torch.softmax(
            self.gates(
                torch.cat(
                    (temporal_embedding, tabular_embedding, cross_embedding), dim=1
                )
            ),
            dim=1,
        )
        fused = (stacked * gate.unsqueeze(-1)).sum(dim=1)
        center = self.quantile_center(fused).squeeze(1)
        q10 = center - F.softplus(self.quantile_lower(fused).squeeze(1))
        q90 = center + F.softplus(self.quantile_upper(fused).squeeze(1))
        return {
            "expected": self.expected_head(fused).squeeze(1),
            "q10": q10,
            "q50": center,
            "q90": q90,
            "adverse_probability": torch.sigmoid(self.adverse_head(fused).squeeze(1)),
            "gates": gate,
        }


def _quantile_loss(prediction: Tensor, outcome: Tensor, quantile: float) -> Tensor:
    error = outcome - prediction
    return torch.maximum(quantile * error, (quantile - 1.0) * error).mean()


def _loss(
    prediction: dict[str, Tensor], outcome: Tensor, adverse: Tensor
) -> tuple[Tensor, dict[str, float]]:
    expected = F.smooth_l1_loss(prediction["expected"], outcome)
    q10 = _quantile_loss(prediction["q10"], outcome, 0.10)
    q50 = _quantile_loss(prediction["q50"], outcome, 0.50)
    q90 = _quantile_loss(prediction["q90"], outcome, 0.90)
    adverse_loss = F.binary_cross_entropy(prediction["adverse_probability"], adverse)
    total = expected + q10 + q50 + q90 + 0.5 * adverse_loss
    return total, {
        "expected": float(expected.detach()),
        "q10": float(q10.detach()),
        "q50": float(q50.detach()),
        "q90": float(q90.detach()),
        "adverse": float(adverse_loss.detach()),
        "total": float(total.detach()),
    }


def _arrays(
    rows: Sequence[Fusion2Example], normalizers: Fusion2Normalizers
) -> tuple[Tensor, Tensor, Tensor, Tensor, Tensor, Tensor, Tensor]:
    temporal = np.stack([row.temporal for row in rows]).astype(np.float64)
    tabular = np.asarray([row.tabular for row in rows], dtype=np.float64)
    cross = np.stack([row.cross_section for row in rows]).astype(np.float64)
    mask = np.stack([row.cross_mask for row in rows])
    cross = normalizers.cross.transform(cross)
    cross[~mask] = 0.0
    outcome = np.asarray([[row.forward_return_bps] for row in rows], dtype=np.float64)
    return (
        torch.tensor(normalizers.temporal.transform(temporal), dtype=torch.float32),
        torch.tensor(normalizers.tabular.transform(tabular), dtype=torch.float32),
        torch.tensor(cross, dtype=torch.float32),
        torch.tensor(mask, dtype=torch.bool),
        torch.tensor([row.target_index for row in rows], dtype=torch.long),
        torch.tensor(
            normalizers.target.transform(outcome).reshape(-1), dtype=torch.float32
        ),
        torch.tensor(
            [row.forward_return_bps < FUSION2_ADVERSE_THRESHOLD_BPS for row in rows],
            dtype=torch.float32,
        ),
    )


def _loader(
    rows: Sequence[Fusion2Example],
    normalizers: Fusion2Normalizers,
    *,
    seed: int,
    shuffle: bool,
) -> DataLoader[tuple[Tensor, ...]]:
    generator = torch.Generator(device="cpu").manual_seed(seed)
    return DataLoader(
        TensorDataset(*_arrays(rows, normalizers)),
        batch_size=int(FUSION2_CONFIG["batch_size"]),
        shuffle=shuffle,
        generator=generator,
        num_workers=0,
    )


def _network() -> Fusion2Network:
    return Fusion2Network(
        temporal_features=len(FUSION2_SEQUENCE_FEATURES),
        tabular_features=len(FEATURE_NAMES),
        cross_features=len(FEATURE_NAMES),
        channels=int(FUSION2_CONFIG["channels"]),
        embedding_dim=int(FUSION2_CONFIG["embedding_dim"]),
        kernel_size=int(FUSION2_CONFIG["kernel_size"]),
        dilations=tuple(int(value) for value in FUSION2_CONFIG["dilations"]),
        dropout=float(FUSION2_CONFIG["dropout"]),
    ).cpu()


def _run_epoch(
    model: Fusion2Network,
    loader: Iterable[tuple[Tensor, ...]],
    optimizer: torch.optim.Optimizer | None,
) -> dict[str, float]:
    training = optimizer is not None
    model.train(training)
    totals: dict[str, float] = {
        key: 0.0 for key in ("expected", "q10", "q50", "q90", "adverse", "total")
    }
    count = 0
    for temporal, tabular, cross, mask, target, outcome, adverse in loader:
        with torch.set_grad_enabled(training):
            prediction = model(temporal, tabular, cross, mask, target)
            loss, values = _loss(prediction, outcome, adverse)
            if not torch.isfinite(loss):
                raise ValueError("FUSION2_NONFINITE_TRAINING_LOSS")
            if optimizer is not None:
                optimizer.zero_grad(set_to_none=True)
                loss.backward()
                nn.utils.clip_grad_norm_(
                    model.parameters(), float(FUSION2_CONFIG["gradient_clip_norm"])
                )
                optimizer.step()
        batch = len(outcome)
        count += batch
        for key, value in values.items():
            totals[key] += value * batch
    if not count:
        raise ValueError("FUSION2_EMPTY_EPOCH")
    return {key: value / count for key, value in totals.items()}


def _checkpoint_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_checkpoint(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    torch.save(payload, temporary)
    os.replace(temporary, path)
    path.with_suffix(".sha256").write_text(_checkpoint_hash(path))


def _load_checkpoint(path: Path, snapshot_root: str) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    sidecar = path.with_suffix(".sha256")
    if not sidecar.is_file() or sidecar.read_text().strip() != _checkpoint_hash(path):
        raise ValueError("FUSION2_CHECKPOINT_HASH_MISMATCH")
    payload = torch.load(path, map_location="cpu", weights_only=False)
    if (
        payload.get("schema") != FUSION2_SCHEMA_VERSION
        or payload.get("snapshot_root") != snapshot_root
        or payload.get("config") != FUSION2_CONFIG
    ):
        raise ValueError("FUSION2_CHECKPOINT_MISMATCH")
    return payload


def _internal_split(
    rows: Sequence[Fusion2Example],
) -> tuple[list[Fusion2Example], list[Fusion2Example]]:
    dates = sorted({row.date for row in rows})
    if len(dates) < 30:
        raise ValueError("FUSION2_INSUFFICIENT_INDEPENDENT_SESSIONS")
    split = int(
        len(dates) * (1.0 - float(FUSION2_CONFIG["internal_validation_fraction"]))
    )
    first_validation = dates[split]
    fit = [
        row
        for row in rows
        if row.date < first_validation and row.exit_date < first_validation
    ]
    validation = [row for row in rows if row.date >= first_validation]
    if not fit or not validation:
        raise ValueError("FUSION2_INTERNAL_SPLIT_EMPTY")
    return fit, validation


@dataclass(slots=True)
class Fusion2Model:
    network: Fusion2Network
    normalizers: Fusion2Normalizers
    symbols: tuple[str, ...]
    security_ids: dict[str, str]
    snapshot_root: str
    metadata: dict[str, Any]

    @property
    def model_version(self) -> str:
        return FUSION2_MODEL_VERSION

    def parameter_count(self) -> int:
        return sum(parameter.numel() for parameter in self.network.parameters())

    def save(self, output_dir: Path, evaluation: dict[str, Any]) -> Path:
        output_dir.mkdir(parents=True, exist_ok=False)
        weights = output_dir / "fusion2.pt"
        evaluation_path = output_dir / "evaluation.json"
        torch.save({"state_dict": self.network.state_dict()}, weights)
        evaluation_path.write_text(json.dumps(evaluation, indent=2, sort_keys=True))
        hashes = {
            item.name: hashlib.sha256(item.read_bytes()).hexdigest()
            for item in (weights, evaluation_path)
        }
        manifest = {
            "model_version": FUSION2_MODEL_VERSION,
            "schema_version": FUSION2_SCHEMA_VERSION,
            "snapshot_root_sha256": self.snapshot_root,
            "symbols": list(self.symbols),
            "security_ids": self.security_ids,
            "feature_schema": {
                "temporal": list(FUSION2_SEQUENCE_FEATURES),
                "tabular": list(FEATURE_NAMES),
                "cross_section": list(FEATURE_NAMES),
                "target": FUSION2_TARGET,
                "decision_time_ist": "14:45",
                "reference_label_ist": "14:44",
            },
            "normalizers": self.normalizers.to_dict(),
            "architecture": {
                "name": "residual_tcn_masked_cross_sectional_gated_fusion",
                "config": _serializable_config(),
                "parameter_count": self.parameter_count(),
                "parameter_bytes_fp32": self.parameter_count() * 4,
            },
            "training": self.metadata,
            "runtime": {
                "python": sys.version.split()[0],
                "torch": torch.__version__,
                "platform": platform.platform(),
                "device": "cpu",
            },
            "files": hashes,
        }
        manifest_path = output_dir / "fusion2.manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True))
        return manifest_path

    @classmethod
    def load(cls, output_dir: Path) -> Fusion2Model:
        manifest = json.loads((output_dir / "fusion2.manifest.json").read_text())
        if (
            manifest.get("model_version") != FUSION2_MODEL_VERSION
            or manifest.get("schema_version") != FUSION2_SCHEMA_VERSION
        ):
            raise ValueError("FUSION2_MODEL_VERSION_MISMATCH")
        for filename, expected in manifest.get("files", {}).items():
            if (
                hashlib.sha256((output_dir / filename).read_bytes()).hexdigest()
                != expected
            ):
                raise ValueError(f"FUSION2_ARTIFACT_HASH_MISMATCH:{filename}")
        architecture = manifest["architecture"]["config"]
        if architecture != _serializable_config():
            raise ValueError("FUSION2_ARCHITECTURE_CONFIG_MISMATCH")
        model = _network()
        payload = torch.load(
            output_dir / "fusion2.pt", map_location="cpu", weights_only=True
        )
        model.load_state_dict(payload["state_dict"])
        model.eval()
        return cls(
            model,
            Fusion2Normalizers.from_dict(manifest["normalizers"]),
            tuple(manifest["symbols"]),
            {str(key): str(value) for key, value in manifest["security_ids"].items()},
            manifest["snapshot_root_sha256"],
            manifest["training"],
        )


def train_fusion2(
    rows: Sequence[Fusion2Example],
    symbols: Sequence[str],
    security_ids: Mapping[str, str],
    snapshot_root: str,
    *,
    checkpoint_path: Path | None = None,
) -> Fusion2Model:
    """Train with a chronological internal validation partition then fixed refit."""
    torch.use_deterministic_algorithms(True, warn_only=True)
    torch.set_num_threads(max(1, min(8, os.cpu_count() or 1)))
    fit_rows, validation_rows = _internal_split(rows)
    normalizers = Fusion2Normalizers.fit(fit_rows)
    torch.manual_seed(int(FUSION2_CONFIG["seed"]))
    selected = _network()
    optimizer = torch.optim.AdamW(
        selected.parameters(),
        lr=float(FUSION2_CONFIG["learning_rate"]),
        weight_decay=float(FUSION2_CONFIG["weight_decay"]),
    )
    start_epoch, best_epoch, best_loss, patience, best_state, resumed = (
        0,
        0,
        float("inf"),
        0,
        None,
        False,
    )
    if checkpoint_path is not None:
        checkpoint = _load_checkpoint(checkpoint_path, snapshot_root)
        if checkpoint is not None:
            selected.load_state_dict(checkpoint["model_state"])
            optimizer.load_state_dict(checkpoint["optimizer_state"])
            start_epoch = int(checkpoint["epoch"]) + 1
            best_epoch = int(checkpoint["best_epoch"])
            best_loss = float(checkpoint["best_loss"])
            patience = int(checkpoint["patience"])
            best_state = checkpoint["best_state"]
            resumed = True
    validation_loader = _loader(
        validation_rows, normalizers, seed=int(FUSION2_CONFIG["seed"]), shuffle=False
    )
    history: list[dict[str, float | int]] = []
    for epoch in range(start_epoch, int(FUSION2_CONFIG["max_epochs"])):
        train_stats = _run_epoch(
            selected,
            _loader(
                fit_rows,
                normalizers,
                seed=int(FUSION2_CONFIG["seed"]) + epoch,
                shuffle=True,
            ),
            optimizer,
        )
        validation_stats = _run_epoch(selected, validation_loader, None)
        history.append(
            {
                "epoch": epoch + 1,
                "train_total": train_stats["total"],
                "validation_total": validation_stats["total"],
            }
        )
        if validation_stats["total"] < best_loss - 1e-8:
            best_loss = validation_stats["total"]
            best_epoch = epoch + 1
            best_state = {
                key: value.detach().clone()
                for key, value in selected.state_dict().items()
            }
            patience = 0
        else:
            patience += 1
        if checkpoint_path is not None:
            _write_checkpoint(
                checkpoint_path,
                {
                    "schema": FUSION2_SCHEMA_VERSION,
                    "snapshot_root": snapshot_root,
                    "config": FUSION2_CONFIG,
                    "epoch": epoch,
                    "best_epoch": best_epoch,
                    "best_loss": best_loss,
                    "patience": patience,
                    "model_state": selected.state_dict(),
                    "optimizer_state": optimizer.state_dict(),
                    "best_state": best_state,
                },
            )
        if patience >= int(FUSION2_CONFIG["patience"]):
            break
    if best_state is None or best_epoch < 1:
        raise ValueError("FUSION2_EARLY_STOPPING_FAILED")

    final_normalizers = Fusion2Normalizers.fit(rows)
    torch.manual_seed(int(FUSION2_CONFIG["seed"]))
    final = _network()
    final_optimizer = torch.optim.AdamW(
        final.parameters(),
        lr=float(FUSION2_CONFIG["learning_rate"]),
        weight_decay=float(FUSION2_CONFIG["weight_decay"]),
    )
    for epoch in range(best_epoch):
        _run_epoch(
            final,
            _loader(
                rows,
                final_normalizers,
                seed=int(FUSION2_CONFIG["seed"]) + epoch,
                shuffle=True,
            ),
            final_optimizer,
        )
    final.eval()
    return Fusion2Model(
        final,
        final_normalizers,
        tuple(symbols),
        {symbol: str(security_ids[symbol]) for symbol in symbols},
        snapshot_root,
        {
            "config": FUSION2_CONFIG,
            "target": FUSION2_TARGET,
            "train_rows": len(rows),
            "train_sessions": len({row.date for row in rows}),
            "internal_fit_rows": len(fit_rows),
            "internal_validation_rows": len(validation_rows),
            "best_epoch": best_epoch,
            "best_internal_validation_loss": best_loss,
            "early_stopping_history": history,
            "checkpoint_resumed": resumed,
        },
    )


@dataclass(frozen=True, slots=True)
class Fusion2InferenceRequest:
    symbol: str
    security_id: str
    decision_timestamp: datetime
    temporal: NDArray[np.float64]
    tabular: tuple[float, float, float, float, float]
    cross_section: NDArray[np.float64]
    cross_mask: NDArray[np.bool_]
    source_snapshot_root: str | None
    source_provenance: str
    data_quality_status: str


@dataclass(frozen=True, slots=True)
class Fusion2Forecast:
    symbol: str
    security_id: str
    decision_timestamp_ist: str
    model_version: str
    snapshot_root_sha256: str
    expected_reference_return_bps: float | None
    q10_bps: float | None
    q50_bps: float | None
    q90_bps: float | None
    adverse_probability: float | None
    uncertainty_bps: float | None
    uncertainty_status: str
    horizon: str
    valid: bool
    abstention_reason: str | None
    source_provenance: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _abstention(request: Fusion2InferenceRequest, reason: str) -> Fusion2Forecast:
    return Fusion2Forecast(
        request.symbol,
        request.security_id,
        request.decision_timestamp.astimezone(IST).isoformat(),
        FUSION2_MODEL_VERSION,
        request.source_snapshot_root or "UNKNOWN",
        None,
        None,
        None,
        None,
        None,
        None,
        "UNKNOWN",
        FUSION2_TARGET,
        False,
        reason,
        request.source_provenance,
    )


def _validate_request(
    model: Fusion2Model, request: Fusion2InferenceRequest
) -> str | None:
    if request.symbol not in model.symbols:
        return "INSTRUMENT_NOT_IN_MODEL_UNIVERSE"
    if model.security_ids.get(request.symbol) != request.security_id:
        return "INSTRUMENT_IDENTITY_MISMATCH"
    if request.source_snapshot_root != model.snapshot_root:
        return "SNAPSHOT_PROVENANCE_MISMATCH"
    if request.data_quality_status != "VERIFIED":
        return f"DATA_QUALITY_{request.data_quality_status or 'UNKNOWN'}"
    if not request.source_provenance:
        return "SOURCE_PROVENANCE_MISSING"
    if request.decision_timestamp.tzinfo is None:
        return "DECISION_TIMESTAMP_TIMEZONE_MISSING"
    if request.decision_timestamp.astimezone(IST).time() != time(14, 45):
        return "DECISION_TIMESTAMP_OUTSIDE_FROZEN_CONVENTION"
    if request.temporal.shape != (SEQUENCE_MINUTES, len(FUSION2_SEQUENCE_FEATURES)):
        return "TEMPORAL_SEQUENCE_SCHEMA_MISMATCH"
    if request.cross_section.shape != (len(model.symbols), len(FEATURE_NAMES)):
        return "CROSS_SECTION_SCHEMA_MISMATCH"
    if request.cross_mask.shape != (len(model.symbols),):
        return "CROSS_MASK_SCHEMA_MISMATCH"
    target = model.symbols.index(request.symbol)
    if not request.cross_mask[target]:
        return "TARGET_MISSING_FROM_CROSS_SECTION"
    numerical = (request.temporal, np.asarray(request.tabular), request.cross_section)
    if not all(np.all(np.isfinite(value)) for value in numerical):
        return "NONFINITE_INPUT"
    return None


def predict_batch(
    model: Fusion2Model, requests: Sequence[Fusion2InferenceRequest]
) -> list[Fusion2Forecast]:
    """Batch deterministic research inference; invalid inputs abstain individually."""
    outputs: list[Fusion2Forecast | None] = [None] * len(requests)
    valid: list[tuple[int, Fusion2InferenceRequest]] = []
    for index, request in enumerate(requests):
        reason = _validate_request(model, request)
        if reason is None:
            valid.append((index, request))
        else:
            outputs[index] = _abstention(request, reason)
    if valid:
        pseudo_rows = [
            Fusion2Example(
                item.symbol,
                item.security_id,
                item.decision_timestamp.date().isoformat(),
                item.decision_timestamp.date().isoformat(),
                item.temporal,
                item.tabular,
                item.cross_section,
                item.cross_mask,
                model.symbols.index(item.symbol),
                0.0,
                0.0,
                0.0,
            )
            for _, item in valid
        ]
        temporal, tabular, cross, mask, target, _, _ = _arrays(
            pseudo_rows, model.normalizers
        )
        with torch.no_grad():
            prediction = model.network(temporal, tabular, cross, mask, target)
        target_scale = float(model.normalizers.target.scale[0])
        target_mean = float(model.normalizers.target.mean[0])
        for position, (index, request) in enumerate(valid):
            expected = (
                float(prediction["expected"][position]) * target_scale + target_mean
            )
            q10 = float(prediction["q10"][position]) * target_scale + target_mean
            q50 = float(prediction["q50"][position]) * target_scale + target_mean
            q90 = float(prediction["q90"][position]) * target_scale + target_mean
            outputs[index] = Fusion2Forecast(
                request.symbol,
                request.security_id,
                request.decision_timestamp.astimezone(IST).isoformat(),
                FUSION2_MODEL_VERSION,
                model.snapshot_root,
                expected,
                q10,
                q50,
                q90,
                float(prediction["adverse_probability"][position]),
                max(0.0, (q90 - q10) / 2.0),
                "MODEL_QUANTILE_SPREAD_NOT_CONFIDENCE_INTERVAL",
                FUSION2_TARGET,
                True,
                "MODEL_UNAPPROVED_RESEARCH_ONLY",
                request.source_provenance,
            )
    return [value for value in outputs if value is not None]


def forecast_to_opportunity_record(
    forecast: Fusion2Forecast,
    *,
    decision_timestamp_utc: datetime,
    bid_price: Decimal | None,
    ask_price: Decimal | None,
    quote_timestamp_utc: datetime | None,
    source_frame_sha256: str | None,
    diagnostic_logger: MlDiagnosticLogger | None = None,
) -> OpportunityRecord:
    """Use the existing authority; Fusion 2.0 is always unapproved and NO_TRADE."""
    (diagnostic_logger or MlDiagnosticLogger()).log_fusion2(forecast)
    return evaluate_opportunity_record(
        symbol=forecast.symbol,
        security_id=forecast.security_id,
        decision_timestamp_utc=decision_timestamp_utc,
        market_data_provenance="LIVE_WS",
        snapshot_id="alpha-grid-snapshot-2026-11-10-plain-v1",
        snapshot_merkle_root=forecast.snapshot_root_sha256,
        strategy_name="FUSION2_RESEARCH",
        strategy_version=forecast.model_version,
        stage3_approved=False,
        bid_price=bid_price,
        ask_price=ask_price,
        quote_timestamp_utc=quote_timestamp_utc,
        source_frame_sha256=source_frame_sha256,
        model_prob_favorable=None,
        model_prob_adverse=None,
        expected_gross_bps=(
            Decimal(str(forecast.expected_reference_return_bps))
            if forecast.expected_reference_return_bps is not None
            else None
        ),
        uncertainty_ci_lower_bps=None,
    )


def evaluate_fusion2(
    model: Fusion2Model, rows: Sequence[Fusion2Example]
) -> dict[str, Any]:
    requests = [
        Fusion2InferenceRequest(
            row.symbol,
            row.security_id,
            datetime.combine(
                datetime.fromisoformat(row.date), time(14, 45), tzinfo=IST
            ),
            row.temporal,
            row.tabular,
            row.cross_section,
            row.cross_mask,
            model.snapshot_root,
            "HASH_VERIFIED_HISTORICAL_DEVELOPMENT",
            "VERIFIED",
        )
        for row in rows
    ]
    forecasts = predict_batch(model, requests)
    actual = np.asarray([row.forward_return_bps for row in rows], dtype=np.float64)
    expected = np.asarray(
        [row.expected_reference_return_bps for row in forecasts], dtype=np.float64
    )
    q10 = np.asarray([row.q10_bps for row in forecasts], dtype=np.float64)
    q50 = np.asarray([row.q50_bps for row in forecasts], dtype=np.float64)
    q90 = np.asarray([row.q90_bps for row in forecasts], dtype=np.float64)
    adverse = (actual < FUSION2_ADVERSE_THRESHOLD_BPS).astype(np.float64)
    adverse_probability = np.asarray(
        [row.adverse_probability for row in forecasts], dtype=np.float64
    )
    return {
        "model_version": FUSION2_MODEL_VERSION,
        "samples": len(rows),
        "sessions": len({row.date for row in rows}),
        "expected_mae_bps": float(np.mean(np.abs(expected - actual))),
        "quantile_pinball": {
            "q10": float(
                np.mean(np.maximum(0.10 * (actual - q10), -0.90 * (actual - q10)))
            ),
            "q50": float(
                np.mean(np.maximum(0.50 * (actual - q50), -0.50 * (actual - q50)))
            ),
            "q90": float(
                np.mean(np.maximum(0.90 * (actual - q90), -0.10 * (actual - q90)))
            ),
        },
        "quantile_empirical_coverage": {
            "below_q10": float(np.mean(actual <= q10)),
            "below_q50": float(np.mean(actual <= q50)),
            "below_q90": float(np.mean(actual <= q90)),
        },
        "adverse_brier": float(np.mean((adverse - adverse_probability) ** 2)),
        "economic_status": (
            "RESEARCH_FORECAST_ONLY_NO_EXECUTABLE_FILLS_OR_VALIDATED_COSTS"
        ),
        "model_approval": "UNAPPROVED_NO_TRADE",
    }


def benchmark_inference(
    model: Fusion2Model,
    requests: Sequence[Fusion2InferenceRequest],
    *,
    repetitions: int = 20,
) -> dict[str, Any]:
    if repetitions < 1:
        raise ValueError("FUSION2_BENCHMARK_REPETITIONS_INVALID")
    started = clock.perf_counter()
    result: list[Fusion2Forecast] = []
    for _ in range(repetitions):
        result = predict_batch(model, requests)
    elapsed = clock.perf_counter() - started
    return {
        "requests_per_batch": len(requests),
        "valid_forecasts": sum(row.valid for row in result),
        "abstentions": sum(not row.valid for row in result),
        "repetitions": repetitions,
        "mean_batch_latency_ms": elapsed * 1000.0 / repetitions,
        "mean_per_request_latency_ms": elapsed
        * 1000.0
        / repetitions
        / max(1, len(requests)),
        "device": "cpu",
    }
