"""ML 模型工场 P3 监控运行时合成测试: IC 回填口径 + 漂移状态机 + retired 短路。

照 test_ml_predict_runtime 的 _panel/_FakeEngine 口径; 训练闭环只跑一次
(module fixture), 发布为 uf_ml_* 因子后监控消费其 model.txt。
enriched 分区轴用 monkeypatch 提供 (合成面板无真实分区文件)。
"""
from __future__ import annotations

import json
import threading
from datetime import date, timedelta
from types import SimpleNamespace

import numpy as np
import polars as pl
import pytest

from app.backtest.ml_monitor_runtime import (
    MLMonitorRuntimeCancelledError,
    run_ml_monitor_runtime,
)
from app.backtest.ml_train_runtime import run_ml_train_runtime
from app.backtest.worker import make_worker_task
from app.config import settings
from app.factors import registry
from app.factors import store as factor_store
from app.services.mining_jobs import MiningRunStore
from app.services.ml_monitor import (
    MIN_IC_DAYS,
    NEG_STREAK_RETIRE,
    NEG_STREAK_WATCH,
    RECOVER_IC,
    decide_status,
    save_series,
)
from app.strategy.scoring import materialize_scoring_columns

FACTORS = ["change_pct", "momentum_20d"]
_START = date(2020, 1, 1)
_TRAIN_RUN_ID = "mltrainmon"
_FACTOR_ID = "uf_ml_monitor1"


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
def env(tmp_path_factory):
    """真实训练一次 + 发布 active ml 因子; settings.data_dir 指向合成数据目录。"""
    import hashlib

    data_dir = tmp_path_factory.mktemp("ml_monitor")
    old_data_dir = settings.data_dir
    settings.data_dir = data_dir
    panel = _panel()
    service = SimpleNamespace(engine=_FakeEngine(panel))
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
    model_path = summary["model"]["path"]
    model_sha = hashlib.sha256((data_dir / model_path).read_bytes()).hexdigest()
    reference = {
        "algorithm_version": "ml-train-v1",
        "asset_type": "stock",
        "feature_names": list(FACTORS),
        "horizon": 5,
        "model_path": model_path,
        "model_sha256": model_sha,
        "train_end": summary["panel"]["train_end"],
    }
    definition = {
        "id": _FACTOR_ID,
        "kind": "custom",
        "version": 1,
        "label": "监控测试模型",
        "group": "ML",
        "formula": json.dumps(reference, sort_keys=True, ensure_ascii=False, separators=(",", ":")),
        "description": "P3 监控运行时测试",
        "direction": "none",
        "lang": "ml",
        "status": "active",
        "created_at": factor_store._now(),
        "updated_at": factor_store._now(),
    }
    factor_store.register_definition(definition)
    factor_store.save_one(data_dir, definition)
    yield SimpleNamespace(
        data_dir=data_dir,
        panel=panel,
        summary=summary,
        model_sha256=model_sha,
        train_end=date.fromisoformat(summary["panel"]["train_end"]),
        axis=sorted(set(panel["date"].to_list())),
    )
    registry.unregister_factor(_FACTOR_ID)
    settings.data_dir = old_data_dir


def _set_status(env, status: str) -> None:
    definition = next(
        d for d in factor_store.load_all(env.data_dir) if d["id"] == _FACTOR_ID
    )
    definition["status"] = status
    definition["updated_at"] = factor_store._now()
    registry.unregister_factor(_FACTOR_ID)
    factor_store.register_definition(definition)
    factor_store.save_one(env.data_dir, definition)


def _run(env, monkeypatch, **kwargs):
    monkeypatch.setattr(
        "app.backtest.ml_monitor_runtime.enriched_partition_dates",
        lambda data_dir, asset_type: list(env.axis),
    )
    return run_ml_monitor_runtime(
        {"run_id": "mon1"},
        data_dir=env.data_dir,
        service=SimpleNamespace(engine=_FakeEngine(env.panel)),
        **kwargs,
    )


class TestMLMonitorRuntime:
    def test_full_backfill_out_of_sample_only(self, env, monkeypatch):
        messages: list[dict] = []
        result = _run(env, monkeypatch, progress_cb=messages.append)
        assert result["status"] == "succeeded"
        assert result["algorithm_version"] == "ml-monitor-v1"
        assert len(result["items"]) == 1
        item = result["items"][0]
        assert item["factor_id"] == _FACTOR_ID
        assert item["status"] == "active"
        assert item["model_sha256"] == env.model_sha256
        assert item["n_new"] == len(item["series"]) > MIN_IC_DAYS
        dates = [entry["date"] for entry in item["series"]]
        assert dates == sorted(dates)
        # 全部样本外: date > train_end; 标签已实现: date ≤ axis[:-horizon] 末日
        assert all(d > env.train_end.isoformat() for d in dates)
        assert dates[-1] == env.axis[:-5][-1].isoformat()
        assert all(-1.0 <= entry["ic"] <= 1.0 and entry["n"] >= 3 for entry in item["series"])
        json.dumps(result)
        assert {"monitor", "complete"} <= {m["phase"] for m in messages}

    def test_incremental_idempotent(self, env, monkeypatch):
        first = _run(env, monkeypatch)["items"][0]
        save_series(env.data_dir, {
            "factor_id": _FACTOR_ID,
            "model_sha256": env.model_sha256,
            "horizon": 5,
            "train_end": env.train_end.isoformat(),
            "series": first["series"],
            "updated_at": factor_store._now(),
        })
        second = _run(env, monkeypatch)["items"][0]
        assert second["n_new"] == 0
        assert second["series"] == first["series"]

    def test_model_sha_change_resets_series(self, env, monkeypatch):
        save_series(env.data_dir, {
            "factor_id": _FACTOR_ID,
            "model_sha256": "0" * 64,
            "horizon": 5,
            "train_end": env.train_end.isoformat(),
            "series": [{"date": "2019-01-01", "ic": 0.9, "n": 24}],
            "updated_at": factor_store._now(),
        })
        item = _run(env, monkeypatch)["items"][0]
        assert item["n_new"] == len(item["series"])
        assert "2019-01-01" not in {entry["date"] for entry in item["series"]}

    def test_draft_not_monitored(self, env, monkeypatch):
        _set_status(env, "draft")
        try:
            result = _run(env, monkeypatch)
            assert result["items"] == []
        finally:
            _set_status(env, "active")

    def test_retired_still_evaluated(self, env, monkeypatch):
        _set_status(env, "retired")
        try:
            item = _run(env, monkeypatch)["items"][0]
            assert item["status"] == "retired"
            assert item["series"]  # 原始模型分继续评估, 保留自动恢复通道
        finally:
            _set_status(env, "active")

    def test_retired_scoring_short_circuit(self, env):
        last = env.axis[-1]
        frame = env.panel.filter(pl.col("date") == last).select(
            ["symbol", "date", *FACTORS]
        )
        _set_status(env, "retired")
        try:
            retired = materialize_scoring_columns(frame, [_FACTOR_ID])
            assert retired[_FACTOR_ID].null_count() == retired.height
        finally:
            _set_status(env, "active")
        active = materialize_scoring_columns(frame, [_FACTOR_ID])
        assert active[_FACTOR_ID].null_count() < active.height

    def test_cancel_before_start(self, env, monkeypatch):
        event = threading.Event()
        event.set()
        with pytest.raises(MLMonitorRuntimeCancelledError):
            _run(env, monkeypatch, cancel_check=event)


class TestMLMonitorWorkerTask:
    def test_make_worker_task_accepts_dict(self, tmp_path):
        task = make_worker_task("ml_monitor", tmp_path, {"run_id": "m1", "request": {}})
        assert task["kind"] == "ml_monitor"
        assert task["config"]["run_id"] == "m1"

    def test_make_worker_task_rejects_non_dict(self, tmp_path):
        with pytest.raises(TypeError):
            make_worker_task("ml_monitor", tmp_path, ["bad"])


def _series(values: list[float]) -> list[dict]:
    return [
        {"date": (date(2021, 1, 1) + timedelta(days=i)).isoformat(), "ic": v, "n": 24}
        for i, v in enumerate(values)
    ]


class TestDecideStatus:
    def test_insufficient_samples_no_change(self):
        assert decide_status("active", _series([-0.5] * (MIN_IC_DAYS - 1))) == ("active", None)

    def test_active_to_watch_negative_mean(self):
        status, reason = decide_status("active", _series([-0.01] * 12))
        assert status == "watch"
        assert "均值" in reason

    def test_active_to_watch_neg_streak(self):
        # 均值 ≥ 0 但连续 NEG_STREAK_WATCH 日 IC<0
        values = [0.1] * 12 + [-0.001] * NEG_STREAK_WATCH
        status, reason = decide_status("active", _series(values))
        assert status == "watch"
        assert "连续" in reason

    def test_active_healthy_no_change(self):
        assert decide_status("active", _series([0.03] * 15)) == ("active", None)

    def test_watch_to_retired_deep_negative(self):
        status, reason = decide_status("watch", _series([-0.05] * 12))
        assert status == "retired"
        assert "均值" in reason

    def test_watch_to_retired_neg_streak(self):
        values = [0.0] * 12 + [-0.001] * NEG_STREAK_RETIRE
        status, reason = decide_status("watch", _series(values))
        assert status == "retired"
        assert "连续" in reason

    def test_watch_mild_negative_stays(self):
        # -0.02 ≤ mean < 0 且连续负日 < 10: 不足以停用
        values = [0.0] * 11 + [-0.01] * 9
        assert decide_status("watch", _series(values)) == ("watch", None)

    def test_watch_recovers_with_hysteresis(self):
        status, reason = decide_status("watch", _series([RECOVER_IC] * 12))
        assert status == "active"
        assert "恢复" in reason
        # 迟滞: mean 高于降级阈值 0 但低于恢复阈值 → 不恢复
        assert decide_status("watch", _series([0.01] * 12)) == ("watch", None)

    def test_retired_recovers(self):
        status, reason = decide_status("retired", _series([0.05] * 12))
        assert status == "active"
        assert reason

    def test_recovery_blocked_by_neg_streak(self):
        values = [0.1] * 19 + [-0.001]
        assert decide_status("watch", _series(values)) == ("watch", None)
