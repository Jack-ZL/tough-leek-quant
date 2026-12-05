"""ML 模型工场 P3 API 测试: 监控路由 + 因子画像 + 主进程回调落盘/迁移/告警。

照 test_ml_predict_api 口径: 真 MiningRunStore + 假模型字节 (不加载 lightgbm);
发布/状态迁移走真实 factor_store; apply_monitor_result 直接驱动回调契约。
"""
from __future__ import annotations

import hashlib
import time
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.ml_train import router
from app.config import settings
from app.factors import registry
from app.factors import store as factor_store
from app.services.mining_jobs import MiningRunStore
from app.services.mining_manager import MiningJobManager
from app.services.ml_monitor import (
    THRESHOLDS,
    apply_monitor_result,
    load_series,
    save_series,
    series_path,
)

_FACTORS = ["change_pct", "momentum_20d"]
_MODEL_BYTES = b"fake-lightgbm-model"
_MODEL_SHA = hashlib.sha256(_MODEL_BYTES).hexdigest()
_TRAIN_END = date(2020, 10, 1)


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    yield
    from app.factors.registry import _active_registry, unregister_factor

    for fid in [k for k in _active_registry() if k.startswith("uf_ml_")]:
        unregister_factor(fid)


def _train_summary(run_id: str) -> dict:
    return {
        "status": "succeeded",
        "algorithm_version": "ml-train-v1",
        "request": {"asset_type": "stock", "factor_names": list(_FACTORS), "horizon": 5},
        "panel": {"n_symbols": 100, "n_days": 300, "train_end": _TRAIN_END.isoformat()},
        "cv": {"n_folds": 2, "ic_mean": 0.03, "folds": []},
        "holdout": {"ic_mean": 0.02, "ir": 0.5, "n_days": 58},
        "model": {"num_trees": 200, "path": f"research/ml_train/runs/{run_id}/model.txt"},
        "elapsed_ms": 10,
    }


def _seed_train(data_dir: Path, run_id: str = "trainrun1") -> MiningRunStore:
    store = MiningRunStore(data_dir, namespace="ml_train")
    store.create({"factor_names": list(_FACTORS)}, {"fp": run_id}, run_id=run_id)
    store.transition_status(run_id, "running")
    store.transition_status(run_id, "succeeded")
    store.write_summary(run_id, _train_summary(run_id))
    path = data_dir / f"research/ml_train/runs/{run_id}/model.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_MODEL_BYTES)
    return store


def _monitor_summary(factor_id: str = "uf_ml_x") -> dict:
    return {
        "status": "succeeded",
        "algorithm_version": "ml-monitor-v1",
        "items": [{
            "factor_id": factor_id,
            "label": "M",
            "status": "active",
            "suggested_status": "watch",
            "reason": "滚动 IC 均值 -0.0100 < 0.0",
            "model_sha256": _MODEL_SHA,
            "horizon": 5,
            "train_end": _TRAIN_END.isoformat(),
            "ic_latest": -0.01,
            "rolling_mean": -0.01,
            "neg_streak": 3,
            "n_new": 1,
            "series": [{"date": "2020-10-02", "ic": -0.01, "n": 24}],
        }],
        "thresholds": dict(THRESHOLDS),
        "elapsed_ms": 5,
    }


class _Manager:
    """假 manager: start 即成功并写预置 summary (照 test_ml_predict_api)。"""

    def __init__(self, data_dir: Path, namespace: str, summary: dict):
        self.store = MiningRunStore(data_dir, namespace=namespace)
        self._summary = summary

    def start(self, request, fingerprint, *, force=False, source="manual", run_id=None):
        manifest = self.store.create(request, fingerprint, run_id=run_id)
        rid = manifest["run_id"]
        self.store.transition_status(rid, "running")
        self.store.transition_status(rid, "succeeded")
        self.store.write_summary(rid, {**self._summary, "run_id": rid})
        return self.store.get(rid)

    def cancel(self, run_id):
        manifest = self.store.get(run_id)
        if manifest is None:
            raise KeyError(run_id)
        if manifest["status"] in {"succeeded", "failed", "cancelled"}:
            raise RuntimeError(f"run {run_id} is terminal: {manifest['status']}")
        return self.store.transition_status(run_id, "cancelled")


def _write_enriched(data_dir: Path, n_days: int) -> None:
    root = data_dir / "kline_daily_enriched"
    root.mkdir(parents=True, exist_ok=True)
    start = date(2020, 1, 1)
    for i in range(n_days):
        partition = root / f"date={(start + timedelta(days=i)).isoformat()}"
        partition.mkdir()
        (partition / "part.parquet").touch()


class _Repo:
    def __init__(self, data_dir: Path, *, has_data: bool = True):
        self.store = SimpleNamespace(data_dir=data_dir)
        self._has_data = has_data

    def latest_enriched_date(self, asset_type="stock"):
        return date(2021, 2, 4) if self._has_data else None


def _client(tmp_path: Path, *, has_data: bool = True) -> TestClient:
    if has_data:
        _write_enriched(tmp_path, 400)
    app = FastAPI()
    app.include_router(router)
    app.state.repo = _Repo(tmp_path, has_data=has_data)
    app.state.ml_train_manager = SimpleNamespace(
        store=MiningRunStore(tmp_path, namespace="ml_train")
    )
    app.state.ml_predict_manager = SimpleNamespace(
        store=MiningRunStore(tmp_path, namespace="ml_predict")
    )
    app.state.ml_monitor_manager = _Manager(tmp_path, "ml_monitor", _monitor_summary())
    return TestClient(app)


def _publish(client: TestClient) -> str:
    resp = client.post("/api/ml/runs/trainrun1/publish", json={})
    assert resp.status_code == 200, resp.text
    return resp.json()["id"]


def _set_status(data_dir: Path, factor_id: str, status: str) -> None:
    definition = next(d for d in factor_store.load_all(data_dir) if d["id"] == factor_id)
    definition["status"] = status
    definition["updated_at"] = factor_store._now()
    registry.unregister_factor(factor_id)
    factor_store.register_definition(definition)
    factor_store.save_one(data_dir, definition)


class TestMLMonitorApi:
    def test_start_monitor_run(self, tmp_path):
        client = _client(tmp_path)
        resp = client.post("/api/ml/monitor/runs", json={})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "succeeded"
        assert body["monitor"]["n_models"] == 1
        assert body["monitor"]["transitions"][0]["to"] == "watch"
        assert body["thresholds"]["rolling_window"] == 20
        assert "result" not in body  # 列表投影不带 items 明细

    def test_start_no_data_409(self, tmp_path):
        client = _client(tmp_path, has_data=False)
        resp = client.post("/api/ml/monitor/runs", json={})
        assert resp.status_code == 409

    def test_start_validation_422(self, tmp_path):
        client = _client(tmp_path)
        assert client.post("/api/ml/monitor/runs", json={"unknown": 1}).status_code == 422

    def test_list_get_cancel(self, tmp_path):
        client = _client(tmp_path)
        run_id = client.post("/api/ml/monitor/runs", json={}).json()["run_id"]
        listing = client.get("/api/ml/monitor/runs")
        assert listing.status_code == 200
        assert any(item["run_id"] == run_id for item in listing.json()["items"])
        detail = client.get(f"/api/ml/monitor/runs/{run_id}")
        assert detail.status_code == 200
        assert detail.json()["result"]["items"][0]["factor_id"] == "uf_ml_x"
        assert client.post(f"/api/ml/monitor/runs/{run_id}/cancel").status_code == 409
        assert client.post("/api/ml/monitor/runs/nope/cancel").status_code == 404
        assert client.get("/api/ml/monitor/runs/nope").status_code == 404
        assert client.get("/api/ml/monitor/runs", params={"status": ["bogus"]}).status_code == 400


class TestMLFactorProfile:
    def test_profile_unknown_404(self, tmp_path):
        client = _client(tmp_path)
        assert client.get("/api/ml/factors/nope/profile").status_code == 404

    def test_profile_fresh_published(self, tmp_path):
        _seed_train(tmp_path)
        client = _client(tmp_path)
        factor_id = _publish(client)
        resp = client.get(f"/api/ml/factors/{factor_id}/profile")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "draft"
        assert body["reference"]["feature_names"] == _FACTORS
        assert body["reference"]["model_sha256"] == _MODEL_SHA
        assert body["train"]["train_run_id"] == "trainrun1"
        assert body["train"]["cv"]["ic_mean"] == 0.03
        assert body["monitor"]["series"] == []
        assert body["monitor"]["thresholds"]["recover_ic"] == 0.02
        assert body["attributions"] is None  # 无匹配预测 run

    def test_profile_with_series_and_attributions(self, tmp_path):
        _seed_train(tmp_path)
        client = _client(tmp_path)
        factor_id = _publish(client)
        _set_status(tmp_path, factor_id, "active")
        save_series(tmp_path, {
            "factor_id": factor_id,
            "model_sha256": _MODEL_SHA,
            "horizon": 5,
            "train_end": _TRAIN_END.isoformat(),
            "series": [{"date": "2020-10-02", "ic": 0.03, "n": 24}],
            "updated_at": factor_store._now(),
        })
        predict_store = MiningRunStore(tmp_path, namespace="ml_predict")
        predict_store.create({}, {"fp": "p"}, run_id="predrun1")
        predict_store.transition_status("predrun1", "running")
        predict_store.transition_status("predrun1", "succeeded")
        predict_store.write_summary("predrun1", {
            "status": "succeeded",
            "request": {"date": "2021-02-04"},
            "train": {"model_sha256": _MODEL_SHA},
            "attributions": [
                {"feature": "momentum_20d", "mean_abs_shap": 0.2, "mean_shap": 0.1},
            ],
        })
        body = client.get(f"/api/ml/factors/{factor_id}/profile").json()
        assert body["status"] == "active"
        assert body["monitor"]["model_sha256_match"] is True
        assert body["monitor"]["stats"]["n_days"] == 1
        assert body["monitor"]["stats"]["ic_latest"] == 0.03
        assert body["attributions"]["run_id"] == "predrun1"
        assert body["attributions"]["items"][0]["feature"] == "momentum_20d"

    def test_profile_attributions_sha_mismatch_ignored(self, tmp_path):
        _seed_train(tmp_path)
        client = _client(tmp_path)
        factor_id = _publish(client)
        predict_store = MiningRunStore(tmp_path, namespace="ml_predict")
        predict_store.create({}, {"fp": "p"}, run_id="predrun2")
        predict_store.transition_status("predrun2", "running")
        predict_store.transition_status("predrun2", "succeeded")
        predict_store.write_summary("predrun2", {
            "status": "succeeded",
            "train": {"model_sha256": "0" * 64},
            "attributions": [{"feature": "x", "mean_abs_shap": 1.0, "mean_shap": 1.0}],
        })
        body = client.get(f"/api/ml/factors/{factor_id}/profile").json()
        assert body["attributions"] is None


class TestApplyMonitorResult:
    def test_transition_persists_series_status_alert(self, tmp_path):
        _seed_train(tmp_path)
        client = _client(tmp_path)
        factor_id = _publish(client)
        _set_status(tmp_path, factor_id, "active")
        result = _monitor_summary(factor_id)
        applied = apply_monitor_result(tmp_path, result)
        assert applied["n_applied"] == 1
        assert applied["applied"][0]["to"] == "watch"
        definition = next(d for d in factor_store.load_all(tmp_path) if d["id"] == factor_id)
        assert definition["status"] == "watch"
        assert registry.get_factor(factor_id).status == "watch"
        persisted = load_series(tmp_path, factor_id)
        assert persisted["series"] == result["items"][0]["series"]
        alerts = (tmp_path / "user_data" / "alerts.jsonl").read_text(encoding="utf-8")
        assert "ml_monitor" in alerts
        assert "观察" in alerts

    def test_status_mismatch_fail_closed(self, tmp_path):
        _seed_train(tmp_path)
        client = _client(tmp_path)
        factor_id = _publish(client)
        _set_status(tmp_path, factor_id, "active")
        result = _monitor_summary(factor_id)
        result["items"][0]["status"] = "watch"  # worker 观测过期 (并发人工流转)
        applied = apply_monitor_result(tmp_path, result)
        assert applied["n_applied"] == 0
        definition = next(d for d in factor_store.load_all(tmp_path) if d["id"] == factor_id)
        assert definition["status"] == "active"
        assert load_series(tmp_path, factor_id) is not None  # 序列仍落盘

    def test_error_item_skipped(self, tmp_path):
        _seed_train(tmp_path)
        client = _client(tmp_path)
        factor_id = _publish(client)
        result = _monitor_summary(factor_id)
        result["items"][0]["error"] = "boom"
        applied = apply_monitor_result(tmp_path, result)
        assert applied["n_applied"] == 0
        assert not series_path(tmp_path, factor_id).exists()

    def test_no_transition_no_alert(self, tmp_path):
        _seed_train(tmp_path)
        client = _client(tmp_path)
        factor_id = _publish(client)
        _set_status(tmp_path, factor_id, "active")
        result = _monitor_summary(factor_id)
        result["items"][0]["suggested_status"] = "active"
        result["items"][0]["reason"] = None
        applied = apply_monitor_result(tmp_path, result)
        assert applied["n_applied"] == 0
        assert load_series(tmp_path, factor_id) is not None
        assert not (tmp_path / "user_data" / "alerts.jsonl").exists()


class TestManagerOnResult:
    def _wait_succeeded(self, manager, run_id):
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            current = manager.store.get(run_id)
            if current and current["status"] in {"succeeded", "failed"}:
                return current
            time.sleep(0.01)
        return manager.store.get(run_id)

    def test_on_result_applies_after_success(self, tmp_path):
        _seed_train(tmp_path)
        client = _client(tmp_path)
        factor_id = _publish(client)
        _set_status(tmp_path, factor_id, "active")
        summary = _monitor_summary(factor_id)

        def fake_runner(task, progress_cb, cancel_event):
            assert task["kind"] == "ml_monitor"
            return summary

        manager = MiningJobManager(
            tmp_path,
            worker_runner=fake_runner,
            kind="ml_monitor",
            store=MiningRunStore(tmp_path, namespace="ml_monitor"),
            on_result=lambda result: apply_monitor_result(tmp_path, result),
        )
        manifest = manager.start({}, {"fp": 1}, force=True)
        current = self._wait_succeeded(manager, manifest["run_id"])
        assert current["status"] == "succeeded"
        definition = next(d for d in factor_store.load_all(tmp_path) if d["id"] == factor_id)
        assert definition["status"] == "watch"
        assert load_series(tmp_path, factor_id) is not None
        manager.shutdown()

    def test_on_result_failure_does_not_break_run(self, tmp_path):
        def fake_runner(task, progress_cb, cancel_event):
            return {"status": "succeeded", "items": []}

        def boom(result):
            raise RuntimeError("callback boom")

        manager = MiningJobManager(
            tmp_path,
            worker_runner=fake_runner,
            kind="ml_monitor",
            store=MiningRunStore(tmp_path, namespace="ml_monitor"),
            on_result=boom,
        )
        manifest = manager.start({}, {"fp": 2}, force=True)
        current = self._wait_succeeded(manager, manifest["run_id"])
        assert current["status"] == "succeeded"
        manager.shutdown()

    def test_default_manager_no_callback(self, tmp_path):
        def fake_runner(task, progress_cb, cancel_event):
            return {"status": "succeeded", "items": []}

        manager = MiningJobManager(
            tmp_path,
            worker_runner=fake_runner,
            kind="ml_monitor",
            store=MiningRunStore(tmp_path, namespace="ml_monitor"),
        )
        manifest = manager.start({}, {"fp": 3}, force=True)
        assert self._wait_succeeded(manager, manifest["run_id"])["status"] == "succeeded"
        manager.shutdown()
