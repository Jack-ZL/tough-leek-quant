"""ML 模型工场 HTTP API: 训练 (P1) + 预测/发布 (P2)。

复用 MiningJobManager (kind="ml_train"/"ml_predict") 与 MiningRunStore
(namespace 同名), 进程模型、取消、恢复与挖掘/守护/进化一致。任务在 spawned
worker 子进程执行 (共用 mining heavy 槽), 训练结果与模型工件落
data_dir/research/ml_train/runs/{run_id}/。发布把模型注册为 lang="ml" 的
uf_ml_* 自定义因子草稿 (fail-closed: 仅对训练截止之后的日期有效)。
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.factors import store as factor_store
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


def _manager(request: Request, attr: str = "ml_train_manager"):
    manager = getattr(request.app.state, attr, None)
    if manager is None:
        raise HTTPException(status_code=500, detail=f"{attr} 不可用")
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
            # 训练/预测 summary 共用投影: panel/elapsed 恒有; cv/holdout 仅训练有;
            # train (模型溯源) 仅预测有。items 明细只在 full 详情返回。
            projected["panel"] = summary.get("panel")
            projected["elapsed_ms"] = summary.get("elapsed_ms")
            cv = summary.get("cv")
            if isinstance(cv, Mapping):
                projected["cv"] = {"n_folds": cv.get("n_folds"), "ic_mean": cv.get("ic_mean")}
                projected["holdout"] = summary.get("holdout")
            if isinstance(summary.get("train"), Mapping):
                projected["train"] = summary.get("train")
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


# ============================================================ P2: 预测
class MLPredictStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    train_run_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    # strict 模式下 date 类型拒收 JSON 字符串, 故收 ISO 字符串再解析
    date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    top_n: int = Field(default=50, ge=1, le=500)
    force: bool = False


def _train_model_context(
    request: Request, train_run_id: str
) -> tuple[Mapping[str, Any], str, str]:
    """预测/发布共用前置: succeeded 训练 run + 模型工件; 返回 (summary, path, sha256)。"""
    manager = _manager(request)
    manifest = manager.store.get(train_run_id)
    if manifest is None:
        raise HTTPException(status_code=404, detail=f"ml_train run not found: {train_run_id}")
    if manifest["status"] not in SUCCESS_RUN_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=f"训练 run 未成功 (status={manifest['status']}), 无法使用模型",
        )
    summary = manager.store.read_summary(train_run_id)
    if not isinstance(summary, Mapping):
        raise HTTPException(status_code=409, detail="训练 run 缺少结果摘要")
    model_path = str((summary.get("model") or {}).get("path") or "")
    if not model_path:
        raise HTTPException(status_code=409, detail="训练 run 无模型工件")
    try:
        model_bytes = (_data_dir(request) / model_path).read_bytes()
    except OSError as exc:
        raise HTTPException(
            status_code=409, detail=f"模型文件不存在或不可读: {model_path}"
        ) from exc
    return summary, model_path, hashlib.sha256(model_bytes).hexdigest()


@router.post("/predictions")
def start_prediction(payload: MLPredictStartRequest, request: Request) -> dict[str, Any]:
    manager = _manager(request, "ml_predict_manager")
    summary, _model_path, model_sha256 = _train_model_context(request, payload.train_run_id)
    asset_type = str((summary.get("request") or {}).get("asset_type") or "stock")
    try:
        train_end = date.fromisoformat(str((summary.get("panel") or {}).get("train_end")))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="训练摘要缺少合法 train_end") from exc
    partitions = enriched_partition_dates(_data_dir(request), asset_type)
    if not partitions:
        raise HTTPException(status_code=409, detail="无 enriched 行情数据, 请先完成盘后数据更新")
    try:
        predict_date = date.fromisoformat(payload.date) if payload.date else partitions[-1]
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"非法预测日期: {payload.date}") from exc
    if predict_date not in partitions:
        raise HTTPException(
            status_code=400, detail=f"预测日期无行情分区: {predict_date.isoformat()}"
        )
    if predict_date <= train_end:
        raise HTTPException(
            status_code=409,
            detail=f"预测日期必须晚于训练截止 {train_end.isoformat()} (拒绝样本内评分)",
        )
    # 指纹只统计 ≤date 的分区: 之后新增的数据不影响本次预测的幂等判定。
    upto = [value for value in partitions if value <= predict_date]
    worker_request = {
        "train_run_id": payload.train_run_id,
        "date": predict_date.isoformat(),
        "top_n": payload.top_n,
    }
    fingerprint = {
        "train_run_id": payload.train_run_id,
        "model_sha256": model_sha256,
        "date": predict_date.isoformat(),
        "top_n": payload.top_n,
        "partitions": len(upto),
        "last_partition": upto[-1].isoformat(),
    }
    try:
        manifest = manager.start(worker_request, fingerprint, force=payload.force, source="manual")
    except (MiningRunValidationError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except MiningRunStoreError as exc:
        raise HTTPException(status_code=500, detail="failed to create ml_predict run") from exc
    return _project_run(manager.store, manifest)


@router.get("/predictions")
def list_predictions(
    request: Request,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    status: Annotated[list[str] | None, Query()] = None,
) -> dict[str, Any]:
    manager = _manager(request, "ml_predict_manager")
    statuses = None
    if status:
        unknown = sorted(set(status) - RUN_STATUSES)
        if unknown:
            raise HTTPException(status_code=400, detail=f"unsupported ml_predict statuses: {unknown}")
        statuses = status
    try:
        manifests = manager.store.list_runs(limit=limit, statuses=statuses)
    except MiningRunValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except MiningRunStoreError as exc:
        raise HTTPException(status_code=500, detail="failed to read ml_predict runs") from exc
    return {"items": [_project_run(manager.store, item) for item in manifests]}


@router.get("/predictions/{run_id}")
def get_prediction(run_id: str, request: Request) -> dict[str, Any]:
    manager = _manager(request, "ml_predict_manager")
    manifest = manager.store.get(run_id)
    if manifest is None:
        raise HTTPException(status_code=404, detail=f"ml_predict run not found: {run_id}")
    return _project_run(manager.store, manifest, full=True)


@router.post("/predictions/{run_id}/cancel")
def cancel_prediction(run_id: str, request: Request) -> dict[str, Any]:
    manager = _manager(request, "ml_predict_manager")
    try:
        manifest = manager.cancel(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"ml_predict run not found: {run_id}") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _project_run(manager.store, manifest)


# ============================================================ P2: 发布为因子
class MLPublishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    label: str | None = Field(default=None, max_length=32)
    description: str | None = Field(default=None, max_length=500)


@router.post("/runs/{run_id}/publish")
def publish_model(run_id: str, payload: MLPublishRequest, request: Request) -> dict[str, Any]:
    """把训练好的模型发布为 uf_ml_* 自定义因子草稿 (幂等: 同模型只发布一次)。"""
    summary, model_path, model_sha256 = _train_model_context(request, run_id)
    data_dir = _data_dir(request)
    digest = hashlib.sha1(f"{run_id}:{model_sha256}".encode()).hexdigest()[:12]
    factor_id = f"uf_ml_{digest}"
    for definition in factor_store.load_all(data_dir):
        if str(definition.get("id")) == factor_id:
            raise HTTPException(
                status_code=409,
                detail=f"该模型已发布过: {factor_id} (version {definition.get('version')})",
            )
    train_request = summary.get("request") or {}
    reference = {
        "algorithm_version": str(summary.get("algorithm_version") or "ml-train-v1"),
        "asset_type": str(train_request.get("asset_type") or "stock"),
        "feature_names": list(train_request.get("factor_names") or []),
        "horizon": int(train_request.get("horizon") or 5),
        "model_path": model_path,
        "model_sha256": model_sha256,
        "train_end": str((summary.get("panel") or {}).get("train_end")),
    }
    # 规范化 JSON: 模型身份 (sha256/train_end/特征) 编入 formula → 缓存键/快照零改动覆盖
    formula = json.dumps(reference, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    cv = summary.get("cv") or {}
    holdout = summary.get("holdout") or {}
    label = (payload.label or "").strip() or f"ML-{run_id[-6:]}"
    description = (payload.description or "").strip() or (
        f"ML 模型工场产物 | run {run_id[:8]} | 树数 {(summary.get('model') or {}).get('num_trees')} | "
        f"horizon {reference['horizon']} | 训练截止 {reference['train_end']} | "
        f"CV IC {cv.get('ic_mean')} | holdout IR {holdout.get('ir')}"
    )[:500]
    definition = {
        "id": factor_id,
        "kind": "custom",
        "version": 1,
        "label": label[:32],
        "group": "ML",
        "formula": formula,
        "description": description,
        "direction": "none",
        "lang": "ml",
        "status": "draft",
        "created_at": factor_store._now(),
        "updated_at": factor_store._now(),
    }
    try:
        factor_store.to_spec(definition)  # schema/id/编译校验 (fail-closed)
        factor_store.register_definition(definition)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    factor_store.save_one(data_dir, definition)
    return {"ok": True, "id": factor_id, "version": 1, "label": definition["label"]}
