"""ML 模型工场 P3: 每日 IC 回填 + 漂移状态机运行时 (只在 worker 子进程执行)。

进程模型与 P1/P2 一致: MiningJobManager(kind="ml_monitor") 线程经 worker 子进程
调用 run_ml_monitor_runtime, 共用 "mining" heavy 槽 (全局串行)。worker 纯计算零写入,
序列落盘 / 状态迁移 / 告警由主进程回调 app.services.ml_monitor.apply_monitor_result 完成。

口径 (fail-closed, 防未来函数):
- 监控对象: lang="ml" 且 status ∈ {active, watch, retired} 的已发布因子 (draft 不监控)。
- 日度 RankIC = 当日截面 corr(rank(模型分), rank(已实现 horizon 日收益)), 与训练 holdout 同口径。
- 可判定日 = date + horizon 个交易日 ≤ 最新分区 (标签必须已实现)。
- 模型分用 compile_ml_model_cached 原始推理 (date≤train_end 已置 null → 天然样本外),
  不经 scoring 的 retired 短路, 保留 retired 因子的自动恢复评估通道。
- 首次全量回填 train_end 之后所有可判定日; 之后按序列末日增量, 重算同日幂等覆盖。
- model_sha256 与历史序列不一致 (模型重发布) → 序列重置。

持久化契约见 app.services.ml_monitor 模块 docstring。
"""
from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Callable, Mapping
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl

from app.backtest.evolution_runtime import _finite, _parse_date
from app.backtest.factor import FactorBacktestService, FactorBatchConfig
from app.backtest.ml_features import attach_forward_labels, build_feature_matrix
from app.factors import registry
from app.factors.dsl import FACTOR_COLUMN
from app.factors.ml_model import compile_ml_model_cached
from app.services.mining_preflight import enriched_partition_dates
from app.services.ml_monitor import (
    MONITORED_STATUSES,
    THRESHOLDS,
    decide_status,
    load_series,
    rolling_stats,
)

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[dict], None]
CancelCheck = Any

ML_MONITOR_ALGORITHM_VERSION = "ml-monitor-v1"
MIN_CROSS_SECTION = 3  # 与 evolution_runtime._ic_stats 同口径: 截面 <3 不算 IC


class MLMonitorRuntimeCancelledError(RuntimeError):
    pass


def _raise_if_cancelled(cancel_check: CancelCheck | None) -> None:
    if cancel_check is None:
        return
    triggered = cancel_check.is_set() if hasattr(cancel_check, "is_set") else bool(cancel_check())
    if triggered:
        raise MLMonitorRuntimeCancelledError("ml monitor run cancelled")


def run_ml_monitor_runtime(
    payload: Mapping[str, Any],
    *,
    data_dir: Path,
    service: Any,
    progress_cb: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> dict[str, Any]:
    """对已发布 ml 因子增量回填真实日度 IC 并给出状态机建议 (worker 会 json.dumps)。"""
    t0 = time.perf_counter()
    request = dict(payload)
    run_id = str(request.get("run_id") or "")

    specs = [
        spec
        for spec in registry.all_factors()
        if spec.lang == "ml" and (spec.status or "") in MONITORED_STATUSES
    ]
    specs.sort(key=lambda spec: spec.id)

    def _emit(message: dict) -> None:
        if progress_cb is not None:
            progress_cb(message)

    factor_service = FactorBacktestService(service.engine)
    items: list[dict[str, Any]] = []
    total = len(specs)
    for index, spec in enumerate(specs):
        _raise_if_cancelled(cancel_check)
        _emit({
            "phase": "monitor",
            "label": f"监控 {spec.label} ({index + 1}/{total})",
            "done": index,
            "total": total,
        })
        try:
            item = _monitor_one(spec, data_dir=Path(data_dir), factor_service=factor_service)
        except Exception as exc:  # noqa: BLE001 - 单因子失败不阻断其余因子; 该因子不迁移 (fail-closed)
            logger.warning("ml_monitor: 因子 %s 评估失败: %s", spec.id, exc)
            item = {
                "factor_id": spec.id,
                "label": spec.label,
                "status": spec.status,
                "suggested_status": spec.status,
                "reason": None,
                "error": str(exc)[:500],
            }
        items.append(item)

    result = {
        "status": "succeeded",
        "algorithm_version": ML_MONITOR_ALGORITHM_VERSION,
        "run_id": run_id,
        "items": items,
        "thresholds": dict(THRESHOLDS),
        "elapsed_ms": int((time.perf_counter() - t0) * 1000),
    }
    _emit({
        "phase": "complete",
        "label": f"监控完成: {total} 个模型",
        "done": total,
        "total": total,
    })
    return result


def _monitor_one(
    spec: Any,
    *,
    data_dir: Path,
    factor_service: FactorBacktestService,
) -> dict[str, Any]:
    reference = json.loads(spec.formula_text)
    feature_names = tuple(str(name) for name in reference["feature_names"])
    if not feature_names:
        raise ValueError("模型缺少特征集")
    train_end = _parse_date(reference["train_end"], "train_end")
    horizon = int(reference["horizon"])
    if horizon < 1:
        raise ValueError("horizon 非法")
    model_sha256 = str(reference["model_sha256"])
    asset_type = str(reference.get("asset_type") or "stock")

    axis = enriched_partition_dates(data_dir, asset_type)
    if not axis:
        raise ValueError("无 enriched 行情分区, 无法回填 IC")
    # 可判定日: date + horizon 个交易日仍 ≤ 最新分区 (axis[:-horizon])。
    candidate_days = [day for day in axis[:-horizon] if day > train_end]

    existing = load_series(data_dir, spec.id)
    if existing is not None and existing.get("model_sha256") == model_sha256:
        series = list(existing.get("series") or [])
    else:
        series = []  # 模型重发布或无历史 → 重置全量回填

    new_entries: list[dict[str, Any]] = []
    if candidate_days:
        last_date = max((entry["date"] for entry in series), default=None)
        if last_date is None or last_date < candidate_days[-1].isoformat():
            window_start = (
                max(candidate_days[0], date.fromisoformat(last_date))
                if last_date
                else candidate_days[0]
            )
            new_entries = _compute_ic_entries(
                spec,
                feature_names=feature_names,
                asset_type=asset_type,
                horizon=horizon,
                axis=axis,
                candidate_days=candidate_days,
                window_start=window_start,
                factor_service=factor_service,
            )

    by_date = {entry["date"]: entry for entry in series}
    for entry in new_entries:
        by_date[entry["date"]] = entry  # 重算同日幂等覆盖
    merged = [by_date[key] for key in sorted(by_date)]

    stats = rolling_stats(merged)
    suggested, reason = decide_status(spec.status, merged)
    return {
        "factor_id": spec.id,
        "label": spec.label,
        "status": spec.status,
        "suggested_status": suggested,
        "reason": reason,
        "model_sha256": model_sha256,
        "horizon": horizon,
        "train_end": train_end.isoformat(),
        "ic_latest": _finite(stats["ic_latest"]),
        "rolling_mean": _finite(stats["rolling_mean"]),
        "neg_streak": stats["neg_streak"],
        "n_new": len(new_entries),
        "series": merged,
    }


def _compute_ic_entries(
    spec: Any,
    *,
    feature_names: tuple[str, ...],
    asset_type: str,
    horizon: int,
    axis: list[date],
    candidate_days: list[date],
    window_start: date,
    factor_service: FactorBacktestService,
) -> list[dict[str, Any]]:
    # 面板需覆盖到最后一个可判定日的标签目标日 (= 最新分区), 预热自动前扩。
    config = FactorBatchConfig(
        factor_names=list(feature_names),
        symbols=None,
        asset_type=asset_type,
        start=window_start,
        end=axis[-1],
    )
    panel = factor_service._load_factor_panel(config, feature_names)
    if panel is None or panel.is_empty():
        raise ValueError(f"{window_start.isoformat()} 起无行情数据")
    panel = panel.sort(["symbol", "date"])
    features = build_feature_matrix(panel, feature_names, start=window_start, end=axis[-1])
    del panel
    if features.is_empty():
        return []
    labeled = attach_forward_labels(features, trading_dates=axis, horizons=(horizon,))
    # 原始模型分 (不受 scoring retired 短路影响); date≤train_end 已置 null。
    scored = compile_ml_model_cached(spec.formula_text).frame_transform(labeled)
    fwd_col = f"_fwd_{horizon}d"
    frame = scored.select([
        "date",
        pl.col(FACTOR_COLUMN).alias("_score"),
        pl.col(fwd_col).alias("_fwd"),
    ]).filter(
        pl.col("_score").is_not_null()
        & pl.col("_score").is_finite()
        & pl.col("_fwd").is_not_null()
        & pl.col("_fwd").is_finite()
    )
    cand_set = {day for day in candidate_days if day >= window_start}
    if not cand_set:
        return []
    frame = frame.filter(pl.col("date").is_in(list(cand_set)))
    entries: list[dict[str, Any]] = []
    for day, sub in frame.group_by("date", maintain_order=True):
        day_value = day[0] if isinstance(day, tuple) else day
        if sub.height < MIN_CROSS_SECTION:
            continue
        ranks = sub.select(
            pl.col("_score").rank().alias("score_rank"),
            pl.col("_fwd").rank().alias("fwd_rank"),
        )
        ic = ranks.select(pl.corr("score_rank", "fwd_rank").alias("ic"))["ic"][0]
        if ic is None or not math.isfinite(float(ic)):
            continue
        entries.append({
            "date": day_value.isoformat(),
            "ic": float(ic),
            "n": sub.height,
        })
    return entries
