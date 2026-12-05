"""ML 模型工场 P2 预测运行时合成测试: 真实训练工件 → 单日期 top-N 评分。

照 test_ml_train_runtime 的 _panel/_FakeEngine 口径; 训练闭环只跑一次
(module fixture), 预测测试消费其 model.txt + summary (真 MiningRunStore)。
"""
from __future__ import annotations

import hashlib
import json
import threading
from datetime import date, timedelta
from types import SimpleNamespace

import numpy as np
import polars as pl
import pytest

from app.backtest.ml_predict_runtime import (
    MLPredictRuntimeCancelledError,
    run_ml_predict_runtime,
)
from app.backtest.ml_train_runtime import run_ml_train_runtime
from app.backtest.worker import make_worker_task
from app.services.mining_jobs import MiningRunStore

FACTORS = ["change_pct", "momentum_20d"]
_START = date(2020, 1, 1)
_TRAIN_RUN_ID = "mltrain1"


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


@pytest.fixture(scope="module")
def trained(tmp_path_factory):
    """真实训练一次, 落 model.txt + succeeded run + summary。"""
    data_dir = tmp_path_factory.mktemp("ml_predict")
    panel = _panel()
    service = SimpleNamespace(engine=_FakeEngine(panel))
    # run 目录即模型工件目录: 必须先建 store run, 再训练写入 model.txt
    store = MiningRunStore(data_dir, namespace="ml_train")
    store.create({"factor_names": list(FACTORS)}, {"fp": 1}, run_id=_TRAIN_RUN_ID)
    store.transition_status(_TRAIN_RUN_ID, "running")
    summary = run_ml_train_runtime(
        {
            "asset_type": "stock",
            "start": _START.isoformat(),
            "end": (_START + timedelta(days=229)).isoformat(),
            "factor_names": list(FACTORS),
            "horizon": 5,
            "seed": 7,
            "run_id": _TRAIN_RUN_ID,
        },
        data_dir=data_dir,
        service=service,
    )
    store.transition_status(_TRAIN_RUN_ID, "succeeded")
    store.write_summary(_TRAIN_RUN_ID, summary)
    return SimpleNamespace(
        data_dir=data_dir,
        panel=panel,
        summary=summary,
        train_end=date.fromisoformat(summary["panel"]["train_end"]),
        predict_date=panel["date"].max(),
    )


def _predict(trained, payload_overrides: dict | None = None, panel: pl.DataFrame | None = None, **kwargs):
    payload = {
        "run_id": "pred1",
        "train_run_id": _TRAIN_RUN_ID,
        "date": trained.predict_date.isoformat(),
        "top_n": 10,
    }
    payload.update(payload_overrides or {})
    service = SimpleNamespace(engine=_FakeEngine(panel if panel is not None else trained.panel))
    return run_ml_predict_runtime(payload, data_dir=trained.data_dir, service=service, **kwargs)


class TestMLPredictRuntime:
    def test_success_topn_order_and_provenance(self, trained):
        messages: list[dict] = []
        result = _predict(trained, progress_cb=messages.append)
        assert result["status"] == "succeeded"
        assert result["algorithm_version"] == "ml-predict-v1"
        items = result["items"]
        assert len(items) == 10
        assert [item["rank"] for item in items] == list(range(1, 11))
        scores = [item["score"] for item in items]
        assert scores == sorted(scores, reverse=True)
        assert len({item["symbol"] for item in items}) == 10
        info = result["panel"]
        assert info["date"] == trained.predict_date.isoformat()
        assert 0 < info["n_scored"] <= info["n_symbols"]
        assert 0.0 <= info["coverage"] <= 1.0
        model_bytes = (trained.data_dir / trained.summary["model"]["path"]).read_bytes()
        assert result["train"]["model_sha256"] == hashlib.sha256(model_bytes).hexdigest()
        assert result["train"]["train_end"] == trained.train_end.isoformat()
        json.dumps(result)
        assert {"panel", "predict", "complete"} <= {m["phase"] for m in messages}

    def test_deterministic(self, trained):
        first = _predict(trained)
        second = _predict(trained)
        assert first["items"] == second["items"]
        assert first["panel"] == second["panel"]

    def test_in_sample_date_rejected(self, trained):
        with pytest.raises(ValueError, match="训练截止"):
            _predict(trained, {"date": trained.train_end.isoformat()})

    def test_missing_train_run(self, trained):
        with pytest.raises(ValueError, match="不存在"):
            _predict(trained, {"train_run_id": "nope"})

    def test_unsuccessful_train_run(self, trained):
        store = MiningRunStore(trained.data_dir, namespace="ml_train")
        store.create({}, {"fp": 2}, run_id="mlpending")
        with pytest.raises(ValueError, match="未成功"):
            _predict(trained, {"train_run_id": "mlpending"})

    def test_missing_model_file(self, trained):
        store = MiningRunStore(trained.data_dir, namespace="ml_train")
        store.create({}, {"fp": 3}, run_id="mlnomodel")
        store.transition_status("mlnomodel", "running")
        store.transition_status("mlnomodel", "succeeded")
        store.write_summary("mlnomodel", {
            **trained.summary,
            "model": {"num_trees": 1, "path": "research/ml_train/runs/mlnomodel/model.txt"},
        })
        with pytest.raises(ValueError, match="模型文件"):
            _predict(trained, {"train_run_id": "mlnomodel"})

    def test_no_model_artifact(self, trained):
        store = MiningRunStore(trained.data_dir, namespace="ml_train")
        store.create({}, {"fp": 4}, run_id="mlnoartifact")
        store.transition_status("mlnoartifact", "running")
        store.transition_status("mlnoartifact", "succeeded")
        store.write_summary("mlnoartifact", {
            **trained.summary, "model": {"num_trees": 1, "path": None},
        })
        with pytest.raises(ValueError, match="无模型工件"):
            _predict(trained, {"train_run_id": "mlnoartifact"})

    def test_date_without_data(self, trained):
        with pytest.raises(ValueError, match="无有效特征行"):
            _predict(trained, {"date": "2021-01-04"})

    def test_all_null_feature_rows_excluded(self, trained):
        last = trained.predict_date
        panel = trained.panel.with_columns(
            pl.when(
                (pl.col("symbol") == "S000") & (pl.col("date") == last)
            ).then(None).otherwise(pl.col("change_pct")).alias("change_pct"),
            pl.when(
                (pl.col("symbol") == "S000") & (pl.col("date") == last)
            ).then(None).otherwise(pl.col("momentum_20d")).alias("momentum_20d"),
        )
        result = _predict(trained, {"top_n": 500}, panel=panel)
        assert "S000" not in {item["symbol"] for item in result["items"]}
        info = result["panel"]
        assert info["n_scored"] == info["n_symbols"] - 1
        assert info["coverage"] < 1.0

    def test_top_n_out_of_range(self, trained):
        with pytest.raises(ValueError, match="top_n"):
            _predict(trained, {"top_n": 0})

    def test_cancel_before_start(self, trained):
        event = threading.Event()
        event.set()
        with pytest.raises(MLPredictRuntimeCancelledError):
            _predict(trained, cancel_check=event)


class TestMLPredictWorkerTask:
    def test_make_worker_task_accepts_dict(self, tmp_path):
        task = make_worker_task("ml_predict", tmp_path, {"run_id": "p1", "request": {}})
        assert task["kind"] == "ml_predict"
        assert task["config"]["run_id"] == "p1"

    def test_make_worker_task_rejects_non_dict(self, tmp_path):
        with pytest.raises(TypeError):
            make_worker_task("ml_predict", tmp_path, ["bad"])
