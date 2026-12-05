"""ML 模型工场 P1: LightGBM 截面排序训练运行时 (只在 worker 子进程执行)。

进程模型与公式进化一致: MiningJobManager(kind="ml_train") 线程经 worker 子进程
调用 run_ml_train_runtime, 共用 "mining" heavy 槽 (串行, 避免多份全市场面板并发)。

纪律 (与 P0 ml_features / GP 进化同一口径):
- 特征只来自 point-in-time 因子矩阵 (build_feature_matrix); _fwd/_label 是标签,
  永不进入模型输入列。
- purged walk-forward 只在训练窗内进行; 每折训练帧剔除标签锚定日超过 train_end
  的行 (train_frame_for_fold), 最终模型同样只吃锚定日 ≤ train_end 的训练行。
- 保留窗 (holdout) 只在最终裁决时对最终模型碰一次; CV 与训练永不接触 holdout。
- 确定性: 固定 seed + num_threads=1 + deterministic/force_row_wise。
- 调参 (n_trials>0): Optuna TPE 只在训练窗 purged CV 上搜索 (嵌套 OOS),
  基线参数作为首 trial 入队; 全部完成 trial 计入账本, holdout 裁决附
  DSR (期望最大 Sharpe 按试验次数折减, 口径与 GP 进化一致)。
- 评估口径与进化一致: 日度截面 rank IC (预测 vs 前向收益) 的均值/IR,
  holdout 附 Newey-West t (lag=horizon)。这是初筛口径, 不是策略收益 Sharpe。
"""
from __future__ import annotations

import logging
import random
import re
import time
from collections.abc import Callable, Mapping
from datetime import date
from pathlib import Path
from typing import Any

import lightgbm as lgb
import numpy as np
import optuna
import polars as pl

from app.backtest.evolution_runtime import (
    DEFAULT_HOLDOUT_RATIO,
    MIN_HOLDOUT_DAYS,
    MIN_TRAIN_DAYS,
    _finite,
    _int_param,
    _parse_date,
)
from app.backtest.factor import FactorBacktestService, FactorBatchConfig
from app.backtest.ml_features import (
    attach_forward_labels,
    build_feature_matrix,
    purged_walk_forward,
    train_frame_for_fold,
    train_holdout_split,
)
from app.backtest.stats_v2 import (
    deflated_sharpe_psr,
    expected_max_sharpe,
    newey_west_t,
    normal_two_sided_p,
)
from app.factors.registry import missing_factor_ids

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[dict], None]
CancelCheck = Any  # threading.Event / mp.Event 或返回 bool 的可调用

ML_TRAIN_ALGORITHM_VERSION = "ml-train-v2"

# 调参预算: n_trials 上限 + 搜索时长上限 (超时截断搜索, 任务不废)。
MAX_TUNE_TRIALS = 64
TUNE_TIMEOUT_S = 900

N_ESTIMATORS = 200
MIN_CV_TRAIN_BARS = 40
MIN_TRAIN_ROWS = 200
MIN_IC_DAYS = 10
MAX_FACTORS = 40
_RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# 固定基线超参数 (P1 不调参): 对截面 rank 标签做回归, 浅树 + 强正则抑制过拟合。
_BASE_LGB_PARAMS: dict[str, Any] = {
    "objective": "regression",
    "num_leaves": 31,
    "learning_rate": 0.05,
    "min_data_in_leaf": 100,
    "feature_fraction": 0.9,
    "bagging_fraction": 0.8,
    "bagging_freq": 1,
    "lambda_l2": 1.0,
    "num_threads": 1,
    "verbose": -1,
    "deterministic": True,
    "force_row_wise": True,
}

# 搜索空间只覆盖 6 个浅树强正则邻域维度; num_boost_round 固定 N_ESTIMATORS
# 不进搜索 (控制预算、保持模型工件契约稳定)。
_TUNE_KEYS = (
    "num_leaves",
    "learning_rate",
    "min_data_in_leaf",
    "feature_fraction",
    "bagging_fraction",
    "lambda_l2",
)

optuna.logging.set_verbosity(optuna.logging.WARNING)


class MLTrainRuntimeCancelledError(RuntimeError):
    pass


def _raise_if_cancelled(cancel_check: CancelCheck | None) -> None:
    if cancel_check is None:
        return
    triggered = cancel_check.is_set() if hasattr(cancel_check, "is_set") else bool(cancel_check())
    if triggered:
        raise MLTrainRuntimeCancelledError("ml train run cancelled")


def _train_booster(
    frame: pl.DataFrame,
    factor_names: tuple[str, ...],
    label_col: str,
    params: Mapping[str, Any],
) -> lgb.Booster:
    dataset = lgb.Dataset(
        frame.select(factor_names).to_numpy(),
        label=frame[label_col].to_numpy(),
        feature_name=list(factor_names),
        free_raw_data=False,
    )
    return lgb.train(dict(params), dataset, num_boost_round=N_ESTIMATORS)


def _predict_daily_ic(
    booster: lgb.Booster,
    frame: pl.DataFrame,
    factor_names: tuple[str, ...],
    fwd_col: str,
) -> list[float]:
    """日度截面 rank IC 序列 (预测 vs 前向收益); 空帧返回空序列。"""
    if frame.is_empty():
        return []
    preds = booster.predict(frame.select(factor_names).to_numpy())
    scored = frame.with_columns(pl.Series("_pred", preds, dtype=pl.Float64))
    daily = (
        scored.group_by("date")
        .agg(
            pl.corr(
                pl.col("_pred").rank(method="average"),
                pl.col(fwd_col).rank(method="average"),
            ).alias("ic")
        )
        .filter(pl.col("ic").is_not_null() & pl.col("ic").is_finite())
        .sort("date")
    )
    return [float(value) for value in daily["ic"].to_list()]


def _ic_summary(ics: list[float]) -> dict[str, Any]:
    if not ics:
        return {"ic_mean": 0.0, "ic_std": 0.0, "ir": 0.0, "n_days": 0}
    arr = np.asarray(ics)
    ic_mean = float(arr.mean())
    ic_std = float(arr.std())
    return {
        "ic_mean": _finite(ic_mean),
        "ic_std": _finite(ic_std),
        "ir": _finite(ic_mean / ic_std if ic_std > 1e-12 else 0.0),
        "n_days": len(ics),
    }


def run_ml_train_runtime(
    payload: Mapping[str, Any],
    *,
    data_dir: Path,
    service: Any,
    progress_cb: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> dict[str, Any]:
    """执行一轮 ML 基线训练; 返回紧凑 JSON 结果 (worker 会 json.dumps)。"""
    t0 = time.perf_counter()
    request = dict(payload)
    run_id = str(request.get("run_id") or "")

    asset_type = str(request.get("asset_type") or "stock")
    if asset_type not in ("stock", "etf"):
        raise ValueError(f"asset_type 必须是 stock/etf: {asset_type}")
    start = _parse_date(request.get("start"), "start")
    end = _parse_date(request.get("end"), "end")
    if start >= end:
        raise ValueError("start 必须早于 end")
    raw_factors = request.get("factor_names")
    if not raw_factors:
        raise ValueError("factor_names 不能为空")
    factor_names = tuple(str(name) for name in raw_factors)
    if not 2 <= len(factor_names) <= MAX_FACTORS:
        raise ValueError(f"factor_names 数量必须在 [2,{MAX_FACTORS}] 内")
    if len(set(factor_names)) != len(factor_names):
        raise ValueError("factor_names 不能包含重复因子")
    unknown = missing_factor_ids(factor_names)
    if unknown:
        raise ValueError(f"未知因子: {unknown}")
    raw_symbols = request.get("symbols")
    symbols = tuple(dict.fromkeys(str(s) for s in raw_symbols)) if raw_symbols else None

    horizon = _int_param(request, "horizon", 5, 1, 20)
    train_bars = _int_param(request, "train_bars", 120, 60, 500)
    test_bars = _int_param(request, "test_bars", 20, 5, 60)
    max_symbols = _int_param(request, "max_symbols", 600, 50, 2000)
    seed = _int_param(request, "seed", 20261205, 0, 2**31 - 1)
    n_trials = _int_param(request, "n_trials", 0, 0, MAX_TUNE_TRIALS)
    params = {**_BASE_LGB_PARAMS, "seed": seed}
    rng = random.Random(seed)
    fwd_col = f"_fwd_{horizon}d"
    label_col = f"_label_{horizon}d"
    target_col = f"_target_date_{horizon}d"

    def _emit(message: dict) -> None:
        if progress_cb is not None:
            progress_cb(message)

    _raise_if_cancelled(cancel_check)
    _emit({"phase": "panel", "label": "加载行情面板", "done": 0, "total": 1})

    factor_service = FactorBacktestService(service.engine)
    config = FactorBatchConfig(
        factor_names=list(factor_names),
        symbols=list(symbols) if symbols else None,
        asset_type=asset_type,
        start=start,
        end=end,
    )
    # 与因子批回测同一加载链路: 按因子预热需求多载历史 + enriched 世代守卫 +
    # 缺失因子补算 (含基本面 PIT join)。
    panel = factor_service._load_factor_panel(config, factor_names)
    if panel is None or panel.is_empty():
        raise ValueError("区间内无行情数据, 无法训练")
    panel = panel.sort(["symbol", "date"])
    universe_total = panel["symbol"].n_unique()
    # 确定性符号子采样 (与进化同口径; rng 由 seed 决定, 可复现)
    if universe_total > max_symbols:
        all_symbols = panel["symbol"].unique().sort().to_list()
        keep = set(rng.sample(all_symbols, max_symbols))
        panel = panel.filter(pl.col("symbol").is_in(list(keep))).sort(["symbol", "date"])
    n_symbols = panel["symbol"].n_unique()

    features = build_feature_matrix(panel, factor_names, start=start, end=end)
    del panel
    if features.is_empty():
        raise ValueError("窗口内无有效特征行, 无法训练")
    window_dates = features["date"].unique().sort().to_list()
    axis = factor_service._global_trading_dates(config)
    trading_dates = (
        [day for day in axis if start <= day <= end] if axis else window_dates
    )
    if len(trading_dates) < MIN_TRAIN_DAYS + MIN_HOLDOUT_DAYS:
        raise ValueError(
            f"数据不足: 区间内仅 {len(trading_dates)} 个交易日, "
            f"至少需要 {MIN_TRAIN_DAYS + MIN_HOLDOUT_DAYS} 个"
        )
    labeled = attach_forward_labels(
        features, trading_dates=trading_dates, horizons=(horizon,)
    )
    train_dates, holdout_dates = train_holdout_split(
        trading_dates,
        holdout_ratio=DEFAULT_HOLDOUT_RATIO,
        min_holdout_days=MIN_HOLDOUT_DAYS,
        min_train_days=MIN_TRAIN_DAYS,
    )
    train_frame_all = labeled.filter(pl.col("date").is_in(train_dates))
    holdout_frame = labeled.filter(pl.col("date").is_in(holdout_dates))
    _emit({
        "phase": "panel",
        "label": (
            f"面板就绪: {n_symbols} 只 × {len(trading_dates)} 交易日 "
            f"(训练 {len(train_dates)} / 保留 {len(holdout_dates)})"
        ),
        "done": 0,
        "total": 1,
    })

    # ------------------------------------------------------ purged CV (只碰训练窗)
    cv_train_bars = min(train_bars, len(train_dates) - horizon - test_bars)
    if cv_train_bars < MIN_CV_TRAIN_BARS:
        raise ValueError(
            f"训练窗不足以做 purged CV: 可用训练 {len(train_dates)} 天, "
            f"需要至少 {MIN_CV_TRAIN_BARS + horizon + test_bars} 天"
        )
    folds = purged_walk_forward(
        train_dates,
        horizon=horizon,
        train_bars=cv_train_bars,
        test_bars=test_bars,
    )
    def _run_cv(
        lgb_params: Mapping[str, Any], *, emit_progress: bool
    ) -> tuple[list[dict], float]:
        """在既有 purged CV 全部折上评估一组参数; 只碰训练窗。"""
        records: list[dict] = []
        for index, fold in enumerate(folds):
            _raise_if_cancelled(cancel_check)
            train_frame = train_frame_for_fold(
                train_frame_all, fold, horizon=horizon
            ).filter(pl.col(label_col).is_not_null())
            if train_frame.height < MIN_TRAIN_ROWS:
                raise ValueError(
                    f"折 {index + 1} 训练样本不足 ({train_frame.height} < {MIN_TRAIN_ROWS})"
                )
            booster = _train_booster(train_frame, factor_names, label_col, lgb_params)
            test_dates = [date.fromisoformat(value) for value in fold.test_labels]
            test_frame = train_frame_all.filter(
                pl.col("date").is_in(test_dates) & pl.col(fwd_col).is_not_null()
            )
            ics = _predict_daily_ic(booster, test_frame, factor_names, fwd_col)
            summary = (
                _ic_summary(ics)
                if len(ics) >= MIN_IC_DAYS
                else {**_ic_summary([]), "degenerate": True}
            )
            records.append({
                "fold": index,
                "train_start": fold.train_start,
                "train_end": fold.train_end,
                "test_start": fold.test_start,
                "test_end": fold.test_end,
                "n_train_rows": train_frame.height,
                "n_test_rows": test_frame.height,
                **summary,
            })
            if emit_progress:
                _emit({
                    "phase": "cv",
                    "label": f"purged CV 折 {index + 1}/{len(folds)}",
                    "done": index + 1,
                    "total": len(folds),
                })
        ic_mean = _finite(
            sum(record["ic_mean"] for record in records) / len(records)
        )
        return records, ic_mean

    tuning: dict[str, Any] | None = None
    trial_irs: list[float] = []
    if n_trials > 0:
        # 嵌套 OOS: 选择循环 (Optuna) 完整嵌套在训练窗 purged CV 内, holdout 零接触。
        study = optuna.create_study(
            direction="maximize", sampler=optuna.samplers.TPESampler(seed=seed)
        )
        # 基线作为首 trial 入队: 搜索结果在 CV 口径下不劣于固定基线, 且计入账本。
        study.enqueue_trial({key: _BASE_LGB_PARAMS[key] for key in _TUNE_KEYS})

        def _objective(trial: optuna.Trial) -> float:
            _raise_if_cancelled(cancel_check)
            suggested = {
                "num_leaves": trial.suggest_int("num_leaves", 15, 63),
                "learning_rate": trial.suggest_float("learning_rate", 0.01, 0.2, log=True),
                "min_data_in_leaf": trial.suggest_int("min_data_in_leaf", 50, 300),
                "feature_fraction": trial.suggest_float("feature_fraction", 0.6, 1.0),
                "bagging_fraction": trial.suggest_float("bagging_fraction", 0.6, 1.0),
                "lambda_l2": trial.suggest_float("lambda_l2", 0.1, 10.0, log=True),
            }
            records, ic_mean = _run_cv({**params, **suggested}, emit_progress=False)
            trial.set_user_attr("cv_records", records)
            trial.set_user_attr(
                "cv_ir_mean",
                _finite(sum(record["ir"] for record in records) / len(records)),
            )
            _emit({
                "phase": "tune",
                "label": f"调参 trial {trial.number + 1}/{n_trials + 1}: CV IC {ic_mean}",
                "done": trial.number + 1,
                "total": n_trials + 1,
            })
            return ic_mean

        _emit({
            "phase": "tune",
            "label": f"Optuna 调参 (预算 {n_trials + 1} trials, 含基线)",
            "done": 0,
            "total": n_trials + 1,
        })
        study.optimize(_objective, n_trials=n_trials + 1, timeout=TUNE_TIMEOUT_S)
        completed = [
            trial for trial in study.trials
            if trial.state == optuna.trial.TrialState.COMPLETE
        ]
        if completed:
            best = study.best_trial
            best_params = dict(best.params)
            best_number = best.number
            cv_records = best.user_attrs["cv_records"]
            cv_ic_mean = _finite(best.value)
            ledger = [
                {
                    "number": trial.number,
                    "params": dict(trial.params),
                    "cv_ic_mean": _finite(trial.value),
                    "cv_ir_mean": trial.user_attrs["cv_ir_mean"],
                }
                for trial in completed
            ]
        else:
            # 超时截断发生在首个 trial 之前: 兜底完成基线评估, 任务不废 (仍计 1 次试验)。
            best_params = {key: _BASE_LGB_PARAMS[key] for key in _TUNE_KEYS}
            best_number = 0
            cv_records, cv_ic_mean = _run_cv(params, emit_progress=True)
            ledger = [{
                "number": 0,
                "params": dict(best_params),
                "cv_ic_mean": cv_ic_mean,
                "cv_ir_mean": _finite(
                    sum(record["ir"] for record in cv_records) / len(cv_records)
                ),
            }]
        params = {**params, **best_params}
        tuning = {
            "n_trials_requested": n_trials,
            "trials_total": len(ledger),
            "timed_out": len(ledger) < n_trials + 1,
            "best_trial": best_number,
            "best_params": best_params,
            "best_cv_ic_mean": cv_ic_mean,
            "trials": ledger,
        }
        trial_irs = [entry["cv_ir_mean"] or 0.0 for entry in ledger]
    else:
        cv_records, cv_ic_mean = _run_cv(params, emit_progress=True)

    # ------------------------------------------------------ 最终模型 (锚定日 ≤ train_end)
    _raise_if_cancelled(cancel_check)
    _emit({"phase": "final", "label": "训练最终模型", "done": 0, "total": 1})
    train_end = train_dates[-1]
    final_frame = train_frame_all.filter(
        pl.col(label_col).is_not_null() & (pl.col(target_col) <= train_end)
    )
    if final_frame.height < MIN_TRAIN_ROWS:
        raise ValueError(
            f"最终训练样本不足 ({final_frame.height} < {MIN_TRAIN_ROWS})"
        )
    booster = _train_booster(final_frame, factor_names, label_col, params)

    # ------------------------------------------------------ holdout 只碰一次
    _raise_if_cancelled(cancel_check)
    _emit({"phase": "holdout", "label": "保留窗一次性裁决", "done": 0, "total": 1})
    eligible_holdout = holdout_frame.filter(pl.col(fwd_col).is_not_null())
    holdout_ics = _predict_daily_ic(booster, eligible_holdout, factor_names, fwd_col)
    holdout = {
        **_ic_summary(holdout_ics),
        "n_rows": holdout_frame.height,
        "coverage": _finite(
            eligible_holdout.height / holdout_frame.height
            if holdout_frame.height else 0.0
        ),
    }
    nw = (
        newey_west_t(holdout_ics, lag=horizon)
        if len(holdout_ics) >= max(20, 2 * (horizon + 1))
        else None
    )
    nw_t = nw[0] if nw is not None else None
    holdout["newey_west_t"] = _finite(nw_t)
    holdout["newey_west_p"] = _finite(
        normal_two_sided_p(nw_t) if nw_t is not None else None
    )

    # DSR: 期望最大 Sharpe 按全部试验次数折减 (含基线); 方差用训练窗 CV IR 的
    # 全体试验方差, skew/kurt 从 holdout IC 序列计算 —— 与 GP 进化同一口径。
    arr = np.asarray(holdout_ics)
    skew = kurt = None
    if arr.size >= 5 and float(arr.std()) > 1e-12:
        standardized = (arr - arr.mean()) / arr.std()
        skew = float((standardized**3).mean())
        kurt = float((standardized**4).mean())
    trials_total = tuning["trials_total"] if tuning else 1
    var_ir = 0.0
    if len(trial_irs) > 1:
        mean_ir = sum(trial_irs) / len(trial_irs)
        var_ir = max(
            0.0, sum(value * value for value in trial_irs) / len(trial_irs) - mean_ir**2
        )
    em_sharpe = expected_max_sharpe(trials_total, var_ir)
    holdout["skew"] = _finite(skew)
    holdout["kurt"] = _finite(kurt)
    holdout["trials_total"] = trials_total
    holdout["expected_max_sharpe"] = _finite(em_sharpe)
    holdout["dsr"] = _finite(deflated_sharpe_psr(
        holdout["ir"],
        holdout["n_days"],
        skewness=skew,
        kurtosis=kurt,
        expected_max_sharpe=em_sharpe,
    ))

    gains = booster.feature_importance(importance_type="gain")
    gain_total = float(gains.sum())
    importance = sorted(
        (
            {
                "factor": name,
                "gain_share": _finite(float(gain) / gain_total if gain_total > 0 else 0.0),
            }
            for name, gain in zip(factor_names, gains, strict=True)
        ),
        key=lambda item: item["gain_share"] or 0.0,
        reverse=True,
    )

    # ------------------------------------------------------ 模型工件 (供 P2 预测/发布)
    model_info: dict[str, Any] = {
        "num_trees": booster.num_trees(),
        "feature_names": list(factor_names),
        "path": None,
    }
    if run_id:
        if not _RUN_ID_PATTERN.fullmatch(run_id):
            raise ValueError(f"非法 run_id: {run_id!r}")
        run_dir = Path(data_dir) / "research" / "ml_train" / "runs" / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        booster.save_model(str(run_dir / "model.txt"))
        model_info["path"] = f"research/ml_train/runs/{run_id}/model.txt"

    result = {
        "status": "succeeded",
        "algorithm_version": ML_TRAIN_ALGORITHM_VERSION,
        "run_id": run_id,
        "request": {
            "asset_type": asset_type,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "symbols": list(symbols) if symbols else None,
            "factor_names": list(factor_names),
            "horizon": horizon,
            "train_bars": train_bars,
            "test_bars": test_bars,
            "max_symbols": max_symbols,
            "seed": seed,
            "n_trials": n_trials,
        },
        "panel": {
            "n_symbols": n_symbols,
            "universe_total": universe_total,
            "n_days": len(trading_dates),
            "n_train_days": len(train_dates),
            "n_holdout_days": len(holdout_dates),
            "train_start": train_dates[0].isoformat(),
            "train_end": train_end.isoformat(),
            "holdout_start": holdout_dates[0].isoformat(),
            "holdout_end": holdout_dates[-1].isoformat(),
        },
        "cv": {
            "n_folds": len(folds),
            "train_bars": cv_train_bars,
            "test_bars": test_bars,
            "ic_mean": cv_ic_mean,
            "folds": cv_records,
        },
        "holdout": holdout,
        "feature_importance": importance,
        "model": model_info,
        "elapsed_ms": int((time.perf_counter() - t0) * 1000),
    }
    if tuning is not None:
        result["tuning"] = tuning
    _emit({
        "phase": "complete",
        "label": (
            f"训练完成: CV IC {cv_ic_mean} · holdout IR {holdout['ir']} "
            f"({len(folds)} 折)"
        ),
        "done": 1,
        "total": 1,
    })
    return result
