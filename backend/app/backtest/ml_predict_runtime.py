"""ML 模型工场 P2: 单日期截面预测运行时 (只在 worker 子进程执行)。

进程模型与 P1 训练一致: MiningJobManager(kind="ml_predict") 线程经 worker 子进程
调用 run_ml_predict_runtime, 共用 "mining" heavy 槽 (全局串行)。

纪律:
- 只消费 P1 训练工件 (research/ml_train/runs/{run_id}/model.txt + summary),
  预测日期必须晚于 train_end (fail-closed, 拒绝样本内评分)。
- 特征走与训练同一链路 (_load_factor_panel + build_feature_matrix), 全市场
  不做子采样 (选股场景); 全特征 null 行剔除, 非有限得分剔除。
- 确定性: 同模型 + 同输入 → 同输出; 排序按 (score 降序, symbol 升序) 破平局。
- top-N 截断输出 (默认 50, 上限 500), items 内联 summary, 无独立工件。
"""
from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import polars as pl

from app.backtest.evolution_runtime import _finite, _int_param, _parse_date
from app.backtest.factor import FactorBacktestService, FactorBatchConfig
from app.backtest.ml_features import build_feature_matrix
from app.services.mining_jobs import SUCCESS_RUN_STATUSES, MiningRunStore

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[dict], None]
CancelCheck = Any  # threading.Event / mp.Event 或返回 bool 的可调用

ML_PREDICT_ALGORITHM_VERSION = "ml-predict-v1"


class MLPredictRuntimeCancelledError(RuntimeError):
    pass


def _raise_if_cancelled(cancel_check: CancelCheck | None) -> None:
    if cancel_check is None:
        return
    triggered = cancel_check.is_set() if hasattr(cancel_check, "is_set") else bool(cancel_check())
    if triggered:
        raise MLPredictRuntimeCancelledError("ml predict run cancelled")


def run_ml_predict_runtime(
    payload: Mapping[str, Any],
    *,
    data_dir: Path,
    service: Any,
    progress_cb: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> dict[str, Any]:
    """对单日期做全市场截面评分, 返回 top-N 选股结果 (worker 会 json.dumps)。"""
    t0 = time.perf_counter()
    request = dict(payload)
    run_id = str(request.get("run_id") or "")
    train_run_id = str(request.get("train_run_id") or "")
    if not train_run_id:
        raise ValueError("train_run_id 不能为空")

    # ------------------------------------------------------ 训练工件 (fail-closed)
    train_store = MiningRunStore(Path(data_dir), namespace="ml_train")
    manifest = train_store.get(train_run_id)
    if manifest is None:
        raise ValueError(f"训练 run 不存在: {train_run_id}")
    if manifest["status"] not in SUCCESS_RUN_STATUSES:
        raise ValueError(
            f"训练 run 未成功 (status={manifest['status']}), 无法预测"
        )
    summary = train_store.read_summary(train_run_id)
    if not isinstance(summary, Mapping):
        raise ValueError(f"训练 run 缺少结果摘要: {train_run_id}")
    model_path = str((summary.get("model") or {}).get("path") or "")
    if not model_path:
        raise ValueError("训练 run 无模型工件, 无法预测")
    path = Path(data_dir) / model_path
    try:
        model_bytes = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"模型文件不存在或不可读: {model_path}") from exc
    model_sha256 = hashlib.sha256(model_bytes).hexdigest()
    train_request = summary.get("request") or {}
    train_end = _parse_date((summary.get("panel") or {}).get("train_end"), "panel.train_end")
    factor_names = tuple(str(name) for name in (train_request.get("factor_names") or ()))
    if not factor_names:
        raise ValueError("训练摘要缺少 factor_names")
    asset_type = str(train_request.get("asset_type") or "stock")
    horizon = int(train_request.get("horizon") or 5)

    predict_date = _parse_date(request.get("date"), "date")
    if predict_date <= train_end:
        raise ValueError(
            f"预测日期必须晚于训练截止 {train_end.isoformat()} (拒绝样本内评分)"
        )
    top_n = _int_param(request, "top_n", 50, 1, 500)

    def _emit(message: dict) -> None:
        if progress_cb is not None:
            progress_cb(message)

    _raise_if_cancelled(cancel_check)
    _emit({"phase": "panel", "label": "加载行情面板", "done": 0, "total": 1})

    factor_service = FactorBacktestService(service.engine)
    config = FactorBatchConfig(
        factor_names=list(factor_names),
        symbols=None,
        asset_type=asset_type,
        start=predict_date,
        end=predict_date,
    )
    # 与训练同一加载链路: 按因子预热需求自动向前多载历史。
    panel = factor_service._load_factor_panel(config, factor_names)
    if panel is None or panel.is_empty():
        raise ValueError(f"预测日期 {predict_date.isoformat()} 无行情数据")
    panel = panel.sort(["symbol", "date"])
    features = build_feature_matrix(
        panel, factor_names, start=predict_date, end=predict_date
    )
    del panel
    if features.is_empty():
        raise ValueError("预测日期无有效特征行")
    n_symbols = features["symbol"].n_unique()
    all_null = pl.sum_horizontal(
        [pl.col(name).is_null() for name in factor_names]
    ) == len(factor_names)
    eligible = features.filter(~all_null)
    _emit({
        "phase": "panel",
        "label": f"面板就绪: {n_symbols} 只 (可评分 {eligible.height})",
        "done": 1,
        "total": 1,
    })

    # ------------------------------------------------------ 评分 + top-N
    _raise_if_cancelled(cancel_check)
    _emit({"phase": "predict", "label": "模型截面评分", "done": 0, "total": 1})
    attributions: list[dict[str, Any]] = []
    if eligible.is_empty():
        scored = eligible.with_columns(pl.lit(None).cast(pl.Float64).alias("_score"))
    else:
        import lightgbm as lgb  # 懒加载: ML 栈只在预测 worker 里加载
        import numpy as np

        booster = lgb.Booster(model_file=str(path))
        # P3: SHAP 全局归因 — pred_contrib 返回 (n, n_features+1), 末列 base value;
        # score = 行内贡献之和 (与旧 predict 数值等价, 含 base value)。
        contrib = booster.predict(
            eligible.select(factor_names).to_numpy(), pred_contrib=True
        )
        preds = contrib.sum(axis=1)
        scored = eligible.with_columns(
            pl.Series("_score", preds, dtype=pl.Float64)
        )
        # 归因只统计有效得分行 (与 scored 过滤同口径); top-10 按 mean(|SHAP|) 降序。
        valid = contrib[np.isfinite(preds), : len(factor_names)]
        if valid.shape[0]:
            mean_abs = np.abs(valid).mean(axis=0)
            mean_signed = valid.mean(axis=0)
            order = np.argsort(-mean_abs)[:10]
            attributions = [
                {
                    "feature": factor_names[int(i)],
                    "mean_abs_shap": _finite(float(mean_abs[i])),
                    "mean_shap": _finite(float(mean_signed[i])),
                }
                for i in order
            ]
    scored = scored.filter(
        pl.col("_score").is_not_null() & pl.col("_score").is_finite()
    )
    n_scored = scored.height
    top = scored.sort(["_score", "symbol"], descending=[True, False]).head(top_n)
    items = [
        {"rank": index + 1, "symbol": row["symbol"], "score": _finite(row["_score"])}
        for index, row in enumerate(top.iter_rows(named=True))
    ]

    result = {
        "status": "succeeded",
        "algorithm_version": ML_PREDICT_ALGORITHM_VERSION,
        "run_id": run_id,
        "request": {
            "train_run_id": train_run_id,
            "date": predict_date.isoformat(),
            "top_n": top_n,
        },
        "train": {
            "train_run_id": train_run_id,
            "train_end": train_end.isoformat(),
            "horizon": horizon,
            "asset_type": asset_type,
            "model_sha256": model_sha256,
        },
        "panel": {
            "date": predict_date.isoformat(),
            "n_symbols": n_symbols,
            "n_scored": n_scored,
            "coverage": _finite(n_scored / n_symbols if n_symbols else 0.0),
        },
        "items": items,
        "attributions": attributions,
        "elapsed_ms": int((time.perf_counter() - t0) * 1000),
    }
    _emit({
        "phase": "complete",
        "label": f"预测完成: top {len(items)} / {n_scored} 只 ({predict_date.isoformat()})",
        "done": 1,
        "total": 1,
    })
    return result
