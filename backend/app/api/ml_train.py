"""ML 模型工场 P1 HTTP API: 启动 / 列表 / 详情 / 取消。

复用 MiningJobManager (kind="ml_train") 与 MiningRunStore (namespace="ml_train"),
进程模型、取消、恢复与挖掘/守护/进化一致。训练在 spawned worker 子进程执行
(共用 mining heavy 槽), 结果与模型工件落 data_dir/research/ml_train/runs/{run_id}/。
P1 只做基线训练与评估, 不做预测/发布。
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.factors.registry import missing_factor_ids
from app.services.mining_jobs import (
    RUN_STATUSES,
    SUCCESS_RUN_STATUSES,
    MiningRunStoreError,
    MiningRunValidationError,
)
from app.services.mining_preflight import enriched_partition_dates

router = APIRouter(prefix="/api/ml", tags=["backtest"])

# 训练窗需容纳 purged CV (默认 train 120 + horizon + test 20) 与保留窗 ≥20,
# 按 0.75 训练占比折算并留余量。
MIN_WINDOW_PARTITIONS = 200
# 未显式给 start 时的默认回看跨度 (日历日, ~4 年)
DEFAULT_LOOKBACK_DAYS = 1460


def _manager(request: Request):
    manager = getattr(request.app.state, "ml_train_manager", None)
    if manager is None:
        raise HTTPException(status_code=500, detail="ml_train manager 不可用")
    return manager


def _data_dir(request: Request) -> Path:
    store = getattr(request.app.state, "repo", None)
    root = getattr(getattr(store, "store", None), "data_dir", None)
    if root is None:
        raise HTTPException(status_code=500, detail="数据目录不可用")
    return Path(root)


class MLTrainStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    symbols: list[str] | None = None
    asset_type: Literal["stock", "etf"] = "stock"
    start: date | None = None
    end: date | None = None
    factor_names: list[str] = Field(min_length=2, max_length=40)
    horizon: int = Field(default=5, ge=1, le=20)
    train_bars: int = Field(default=120, ge=60, le=500)
    test_bars: int = Field(default=20, ge=5, le=60)
    max_symbols: int = Field(default=600, ge=50, le=2000)
    seed: int | None = Field(default=None, ge=0, le=2**31 - 1)
    force: bool = False

    @field_validator("symbols")
    @classmethod
    def _check_symbols(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if not value:
            raise ValueError("symbols 不能为空列表")
        if len(value) > 10000:
            raise ValueError("symbols 数量不能超过 10000")
        unique = list(dict.fromkeys(value))
        if len(unique) != len(value):
            raise ValueError("symbols 存在重复")
        return unique

    @field_validator("factor_names")
    @classmethod
    def _check_factors(cls, value: list[str]) -> list[str]:
        if any(not str(item).strip() for item in value):
            raise ValueError("factor_names 不能包含空因子名")
        if len(set(value)) != len(value):
            raise ValueError("factor_names 存在重复")
        unknown = missing_factor_ids(value)
        if unknown:
            raise ValueError(f"未知因子: {unknown}")
        return value


def _project_run(store: Any, manifest: Mapping[str, Any], *, full: bool = False) -> dict[str, Any]:
    run_id = str(manifest["run_id"])
    status = str(manifest["status"])
    projected: dict[str, Any] = {
        "run_id": run_id,
        "status": status,
        "request": manifest.get("request") or {},
        "created_at": manifest.get("created_at"),
        "updated_at": manifest.get("updated_at"),
        "started_at": manifest.get("started_at"),
        "finished_at": manifest.get("finished_at"),
        "error": manifest.get("error"),
    }
    summary = store.read_summary(run_id)
    if status in SUCCESS_RUN_STATUSES and isinstance(summary, Mapping):
        if full:
            projected["result"] = dict(summary)
        else:
            cv = summary.get("cv") or {}
            projected["panel"] = summary.get("panel")
            projected["cv"] = {"n_folds": cv.get("n_folds"), "ic_mean": cv.get("ic_mean")}
            projected["holdout"] = summary.get("holdout")
            projected["elapsed_ms"] = summary.get("elapsed_ms")
    elif isinstance(summary.get("progress"), Mapping):
        projected["progress"] = summary["progress"]
    return projected


@router.post("/runs")
def start_run(payload: MLTrainStartRequest, request: Request) -> dict[str, Any]:
    manager = _manager(request)
    data_dir = _data_dir(request)
    partitions = enriched_partition_dates(data_dir, payload.asset_type)
    if not partitions:
        raise HTTPException(status_code=409, detail="无 enriched 行情数据, 请先完成盘后数据更新")
    end = payload.end or partitions[-1]
    start = payload.start or max(partitions[0], end - timedelta(days=DEFAULT_LOOKBACK_DAYS))
    if start >= end:
        raise HTTPException(status_code=400, detail="start 必须早于 end")
    in_range = [value for value in partitions if start <= value <= end]
    if len(in_range) < MIN_WINDOW_PARTITIONS:
        raise HTTPException(
            status_code=409,
            detail=f"数据不足: 区间内仅 {len(in_range)} 个交易日分区, 至少需要 {MIN_WINDOW_PARTITIONS} 个",
        )
    worker_request = payload.model_dump(mode="json", exclude={"force"})
    worker_request["start"] = start.isoformat()
    worker_request["end"] = end.isoformat()
    fingerprint = {
        "asset_type": payload.asset_type,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "partitions": len(in_range),
        "last_partition": in_range[-1].isoformat(),
    }
    try:
        manifest = manager.start(worker_request, fingerprint, force=payload.force, source="manual")
    except (MiningRunValidationError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except MiningRunStoreError as exc:
        raise HTTPException(status_code=500, detail="failed to create ml_train run") from exc
    return _project_run(manager.store, manifest)


@router.get("/runs")
def list_runs(
    request: Request,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    status: Annotated[list[str] | None, Query()] = None,
) -> dict[str, Any]:
    manager = _manager(request)
    statuses = None
    if status:
        unknown = sorted(set(status) - RUN_STATUSES)
        if unknown:
            raise HTTPException(status_code=400, detail=f"unsupported ml_train statuses: {unknown}")
        statuses = status
    try:
        manifests = manager.store.list_runs(limit=limit, statuses=statuses)
    except MiningRunValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except MiningRunStoreError as exc:
        raise HTTPException(status_code=500, detail="failed to read ml_train runs") from exc
    return {"items": [_project_run(manager.store, item) for item in manifests]}


@router.get("/runs/{run_id}")
def get_run(run_id: str, request: Request) -> dict[str, Any]:
    manager = _manager(request)
    manifest = manager.store.get(run_id)
    if manifest is None:
        raise HTTPException(status_code=404, detail=f"ml_train run not found: {run_id}")
    return _project_run(manager.store, manifest, full=True)


@router.post("/runs/{run_id}/cancel")
def cancel_run(run_id: str, request: Request) -> dict[str, Any]:
    manager = _manager(request)
    try:
        manifest = manager.cancel(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"ml_train run not found: {run_id}") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _project_run(manager.store, manifest)
