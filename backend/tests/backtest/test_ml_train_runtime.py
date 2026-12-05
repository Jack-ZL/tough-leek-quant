"""ML 模型工场 P1 合成测试: 训练闭环 / 防泄漏 / 确定性 / fail-closed。

面板内嵌可学习信号 (AR(1) 潜变量驱动日收益, momentum_20d 部分可观测),
不依赖真实行情; 与 test_factor_evolution 同一 stub 口径。
"""
from __future__ import annotations

import json
import threading
from datetime import date, timedelta
from types import SimpleNamespace

import numpy as np
import polars as pl
import pytest

from app.backtest import ml_train_runtime as ml_train_module
from app.backtest.ml_train_runtime import (
    N_ESTIMATORS,
    MLTrainRuntimeCancelledError,
    run_ml_train_runtime,
)
from app.backtest.stats_v2 import deflated_sharpe_psr
from app.backtest.worker import make_worker_task

FACTORS = ["change_pct", "momentum_20d"]
_START = date(2020, 1, 1)


def _panel(n_symbols: int = 24, n_days: int = 230, seed: int = 11) -> pl.DataFrame:
    rng = np.random.default_rng(seed)
    frames = []
    for i in range(n_symbols):
        latent = np.zeros(n_days)
        for t in range(1, n_days):
            latent[t] = 0.9 * latent[t - 1] + rng.normal()
        daily = 0.0003 + 0.005 * latent + 0.012 * rng.normal(size=n_days)
        close = 20.0 * np.exp(np.cumsum(daily))
        frames.append(pl.DataFrame({
            "symbol": [f"S{i:03d}"] * n_days,
            "date": [_START + timedelta(days=k) for k in range(n_days)],
            "close": close,
            "volume": np.full(n_days, 1e6),
        }))
    panel = pl.concat(frames).sort(["symbol", "date"])
    return panel.with_columns(
        pl.col("close").alias("open"),
        pl.col("close").alias("high"),
        pl.col("close").alias("low"),
        (pl.col("close") * 1e6).alias("amount"),
        pl.lit(1.0).alias("turnover_rate"),
        pl.col("close").alias("raw_close"),
        (pl.col("close").pct_change().over("symbol") * 100.0).alias("change_pct"),
        (pl.col("close") / pl.col("close").shift(20).over("symbol") - 1.0).alias("momentum_20d"),
    )


class _FakeEngine:
    def __init__(self, panel: pl.DataFrame) -> None:
        self.panel = panel

    def load_panel(self, symbols, start, end, columns=None, asset_type="stock"):
        del start, end, columns, asset_type
        if symbols:
            return self.panel.filter(pl.col("symbol").is_in(list(symbols)))
        return self.panel


def _request(n_days: int = 230, **overrides) -> dict:
    payload = {
        "asset_type": "stock",
        "start": _START.isoformat(),
        "end": (_START + timedelta(days=n_days - 1)).isoformat(),
        "factor_names": list(FACTORS),
        "horizon": 5,
        "seed": 7,
        "run_id": "mltest",
    }
    payload.update(overrides)
    return payload


def _run(tmp_path, panel: pl.DataFrame, payload: dict, **kwargs):
    service = SimpleNamespace(engine=_FakeEngine(panel))
    return run_ml_train_runtime(payload, data_dir=tmp_path, service=service, **kwargs)


class TestMLTrainRuntime:
    def test_success_metrics_and_artifact(self, tmp_path):
        messages: list[dict] = []
        result = _run(
            tmp_path, _panel(), _request(), progress_cb=messages.append
        )
        assert result["status"] == "succeeded"
        assert result["algorithm_version"] == "ml-train-v2"
        assert result["cv"]["n_folds"] >= 1
        assert result["holdout"]["n_days"] >= 20
        assert 0.0 <= result["holdout"]["coverage"] <= 1.0
        assert result["model"]["num_trees"] == N_ESTIMATORS
        shares = [item["gain_share"] for item in result["feature_importance"]]
        assert sum(shares) == pytest.approx(1.0, abs=1e-6)
        # JSON 安全 (worker 会 json.dumps)
        json.dumps(result)
        # 模型工件落 run 目录
        model_path = tmp_path / result["model"]["path"]
        assert model_path.is_file()
        phases = {message["phase"] for message in messages}
        assert {"panel", "cv", "final", "holdout", "complete"} <= phases

    def test_cv_and_final_never_touch_holdout(self, tmp_path):
        result = _run(tmp_path, _panel(), _request())
        panel_info = result["panel"]
        assert panel_info["train_end"] < panel_info["holdout_start"]
        for fold in result["cv"]["folds"]:
            assert fold["train_end"] <= panel_info["train_end"]
            assert fold["test_end"] <= panel_info["train_end"]

    def test_deterministic_same_seed(self, tmp_path):
        panel = _panel()
        first = _run(tmp_path, panel, _request())
        second = _run(tmp_path, panel, _request())
        assert first["cv"]["folds"] == second["cv"]["folds"]
        assert first["holdout"] == second["holdout"]
        assert first["feature_importance"] == second["feature_importance"]

    def test_cancel_before_start(self, tmp_path):
        event = threading.Event()
        event.set()
        with pytest.raises(MLTrainRuntimeCancelledError):
            _run(tmp_path, _panel(), _request(), cancel_check=event)

    def test_insufficient_days_fail_closed(self, tmp_path):
        with pytest.raises(ValueError, match="数据不足"):
            _run(tmp_path, _panel(n_days=100), _request(n_days=100))

    def test_unknown_factor_fail_closed(self, tmp_path):
        with pytest.raises(ValueError, match="未知因子"):
            _run(tmp_path, _panel(), _request(factor_names=["change_pct", "no_such"]))

    def test_duplicate_factor_fail_closed(self, tmp_path):
        with pytest.raises(ValueError, match="重复"):
            _run(tmp_path, _panel(), _request(factor_names=["change_pct", "change_pct"]))

    def test_single_factor_fail_closed(self, tmp_path):
        with pytest.raises(ValueError, match="数量"):
            _run(tmp_path, _panel(), _request(factor_names=["change_pct"]))

    def test_invalid_run_id_fail_closed(self, tmp_path):
        with pytest.raises(ValueError, match="非法 run_id"):
            _run(tmp_path, _panel(), _request(run_id="../evil"))

    def test_no_artifact_without_run_id(self, tmp_path):
        result = _run(tmp_path, _panel(), _request(run_id=""))
        assert result["model"]["path"] is None
        assert not (tmp_path / "research").exists()


class TestMLTrainTuning:
    """Optuna 调参 + 全 trials DSR + 嵌套 OOS (合成面板)。"""

    def test_tuning_happy_path(self, tmp_path):
        result = _run(tmp_path, _panel(), _request(n_trials=4))
        assert result["status"] == "succeeded"
        tuning = result["tuning"]
        assert tuning["n_trials_requested"] == 4
        assert tuning["trials_total"] == 5  # 含基线首 trial
        assert tuning["timed_out"] is False
        assert len(tuning["trials"]) == 5
        baseline = tuning["trials"][0]
        assert baseline["number"] == 0
        assert tuning["best_cv_ic_mean"] >= baseline["cv_ic_mean"]
        assert set(tuning["best_params"]) == {
            "num_leaves", "learning_rate", "min_data_in_leaf",
            "feature_fraction", "bagging_fraction", "lambda_l2",
        }
        assert result["cv"]["ic_mean"] == tuning["best_cv_ic_mean"]
        holdout = result["holdout"]
        assert holdout["trials_total"] == 5
        assert holdout["dsr"] is not None and 0.0 <= holdout["dsr"] <= 1.0
        json.dumps(result)
        assert (tmp_path / result["model"]["path"]).is_file()
        assert result["request"]["n_trials"] == 4

    def test_tuning_nested_oos_no_holdout_leak(self, tmp_path):
        result = _run(tmp_path, _panel(), _request(n_trials=3))
        panel_info = result["panel"]
        assert panel_info["train_end"] < panel_info["holdout_start"]
        for fold in result["cv"]["folds"]:
            assert fold["train_end"] <= panel_info["train_end"]
            assert fold["test_end"] <= panel_info["train_end"]

    def test_tuning_deterministic_same_seed(self, tmp_path):
        panel = _panel()
        first = _run(tmp_path, panel, _request(n_trials=3))
        second = _run(tmp_path, panel, _request(n_trials=3))
        assert first["tuning"] == second["tuning"]
        assert first["holdout"] == second["holdout"]

    def test_tuning_cancel_before_start(self, tmp_path):
        event = threading.Event()
        event.set()
        with pytest.raises(MLTrainRuntimeCancelledError):
            _run(tmp_path, _panel(), _request(n_trials=3), cancel_check=event)

    def test_tuning_timeout_truncates_not_fails(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ml_train_module, "TUNE_TIMEOUT_S", 0.001)
        result = _run(tmp_path, _panel(), _request(n_trials=4))
        assert result["status"] == "succeeded"
        tuning = result["tuning"]
        assert tuning["timed_out"] is True
        assert 1 <= tuning["trials_total"] < 5  # 至少完成基线 trial
        assert result["holdout"]["trials_total"] == tuning["trials_total"]

    def test_baseline_path_unchanged(self, tmp_path):
        result = _run(tmp_path, _panel(), _request())
        assert "tuning" not in result
        assert result["request"]["n_trials"] == 0
        holdout = result["holdout"]
        assert holdout["trials_total"] == 1
        assert holdout["expected_max_sharpe"] == 0.0
        assert holdout["dsr"] is not None  # 单次试验 DSR 退化为 PSR

    def test_dsr_deflation_direction(self, tmp_path):
        result = _run(tmp_path, _panel(), _request(n_trials=3))
        holdout = result["holdout"]
        assert holdout["expected_max_sharpe"] > 0.0
        psr = deflated_sharpe_psr(
            holdout["ir"], holdout["n_days"],
            skewness=holdout["skew"], kurtosis=holdout["kurt"],
            expected_max_sharpe=0.0,
        )
        assert holdout["dsr"] <= psr + 1e-9

    def test_n_trials_out_of_bounds_fail_closed(self, tmp_path):
        with pytest.raises(ValueError, match="n_trials"):
            _run(tmp_path, _panel(), _request(n_trials=65))


class TestMLTrainWorkerTask:
    def test_make_worker_task_accepts_dict(self, tmp_path):
        task = make_worker_task("ml_train", tmp_path, {"run_id": "r1", "request": {}})
        assert task["kind"] == "ml_train"
        assert task["config"]["run_id"] == "r1"

    def test_make_worker_task_rejects_non_dict(self, tmp_path):
        with pytest.raises(TypeError):
            make_worker_task("ml_train", tmp_path, ["bad"])
