"""ML 模型工场 P2 API 测试: 预测四路由 + 发布为因子 (照 test_ml_train_api 口径)。

训练侧用真 MiningRunStore 预置 succeeded run + 假模型字节 (API 只读字节算
sha256, 不加载 lightgbm); 发布走真实 factor_store 编译/注册/落盘。
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.ml_train import router
from app.config import settings
from app.factors import store as factor_store
from app.factors.registry import missing_factor_ids
from app.services.mining_jobs import MiningRunStore

_FACTORS = ["change_pct", "momentum_20d"]
_MODEL_BYTES = b"fake-lightgbm-model"
_MODEL_SHA = hashlib.sha256(_MODEL_BYTES).hexdigest()
_TRAIN_END = date(2020, 10, 1)
_LAST_PARTITION = date(2020, 1, 1) + timedelta(days=399)  # 2021-02-04


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch):
    """发布编译按 settings.data_dir 找模型文件; 收尾注销 uf_ml_* 防跨用例污染。"""
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    yield
    from app.factors.registry import _active_registry, unregister_factor

    for fid in [k for k in _active_registry() if k.startswith("uf_ml_")]:
        unregister_factor(fid)


def _train_summary(run_id: str, *, with_model: bool, train_end: date) -> dict:
    return {
        "status": "succeeded",
        "algorithm_version": "ml-train-v1",
        "request": {"asset_type": "stock", "factor_names": list(_FACTORS), "horizon": 5},
        "panel": {"n_symbols": 100, "n_days": 300, "train_end": train_end.isoformat()},
        "cv": {"n_folds": 2, "ic_mean": 0.03, "folds": []},
        "holdout": {"ic_mean": 0.02, "ir": 0.5, "n_days": 58},
        "model": {
            "num_trees": 200,
            "path": f"research/ml_train/runs/{run_id}/model.txt" if with_model else None,
        },
        "elapsed_ms": 10,
    }


def _seed_train(
    data_dir: Path,
    run_id: str = "trainrun1",
    *,
    status: str = "succeeded",
    with_model: bool = True,
    train_end: date = _TRAIN_END,
) -> MiningRunStore:
    store = MiningRunStore(data_dir, namespace="ml_train")
    store.create({"factor_names": list(_FACTORS)}, {"fp": run_id}, run_id=run_id)
    if status in ("running", "succeeded"):
        store.transition_status(run_id, "running")
    if status == "succeeded":
        store.transition_status(run_id, "succeeded")
        store.write_summary(run_id, _train_summary(run_id, with_model=with_model, train_end=train_end))
    if with_model:
        path = data_dir / f"research/ml_train/runs/{run_id}/model.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_MODEL_BYTES)
    return store


def _predict_summary() -> dict:
    return {
        "status": "succeeded",
        "algorithm_version": "ml-predict-v1",
        "request": {"train_run_id": "trainrun1", "date": _LAST_PARTITION.isoformat(), "top_n": 50},
        "train": {
            "train_run_id": "trainrun1",
            "train_end": _TRAIN_END.isoformat(),
            "horizon": 5,
            "asset_type": "stock",
            "model_sha256": _MODEL_SHA,
        },
        "panel": {"date": _LAST_PARTITION.isoformat(), "n_symbols": 100, "n_scored": 90, "coverage": 0.9},
        "items": [{"rank": 1, "symbol": "600000.SH", "score": 0.5}],
        "elapsed_ms": 10,
    }


class _Manager:
    def __init__(self, data_dir: Path, summary: dict):
        self.store = MiningRunStore(data_dir, namespace="ml_predict")
        self._summary = summary

    def start(self, request, fingerprint, *, force=False, source="manual", run_id=None):
        manifest = self.store.create(request, fingerprint, run_id=run_id)
        rid = manifest["run_id"]
        self.store.transition_status(rid, "running")
        self.store.transition_status(rid, "succeeded")
        self.store.write_summary(rid, {**self._summary, "run_id": rid, "request": request})
        return self.store.get(rid)

    def cancel(self, run_id):
        manifest = self.store.get(run_id)
        if manifest is None:
            raise KeyError(run_id)
        if manifest["status"] in {"succeeded", "failed", "cancelled"}:
            raise RuntimeError(f"run {run_id} is terminal: {manifest['status']}")
        return self.store.transition_status(run_id, "cancelled")


def _write_enriched(data_dir: Path, n_days: int) -> None:
    root = data_dir / "kline_daily_enriched"  # enriched_dirname("stock")
    root.mkdir(parents=True, exist_ok=True)
    start = date(2020, 1, 1)
    for i in range(n_days):
        partition = root / f"date={(start + timedelta(days=i)).isoformat()}"
        partition.mkdir()
        (partition / "part.parquet").touch()


class _Repo:
    def __init__(self, data_dir: Path):
        self.store = SimpleNamespace(data_dir=data_dir)


def _client(tmp_path: Path) -> TestClient:
    _write_enriched(tmp_path, 400)
    app = FastAPI()
    app.include_router(router)
    app.state.repo = _Repo(tmp_path)
    app.state.ml_train_manager = SimpleNamespace(
        store=MiningRunStore(tmp_path, namespace="ml_train")
    )
    app.state.ml_predict_manager = _Manager(tmp_path, _predict_summary())
    return TestClient(app)


class TestMLPredictApi:
    def test_start_prediction(self, tmp_path):
        _seed_train(tmp_path)
        client = _client(tmp_path)
        resp = client.post("/api/ml/predictions", json={"train_run_id": "trainrun1"})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "succeeded"
        assert body["panel"]["date"] == _LAST_PARTITION.isoformat()
        assert body["train"]["model_sha256"] == _MODEL_SHA
        assert "items" not in body  # 列表投影不带明细
        assert "cv" not in body  # 训练专属字段不出现在预测投影

    def test_start_bad_train_run_id_422(self, tmp_path):
        client = _client(tmp_path)
        resp = client.post("/api/ml/predictions", json={"train_run_id": "../evil"})
        assert resp.status_code == 422

    def test_start_unknown_train_404(self, tmp_path):
        client = _client(tmp_path)
        resp = client.post("/api/ml/predictions", json={"train_run_id": "nope"})
        assert resp.status_code == 404

    def test_start_unsuccessful_train_409(self, tmp_path):
        _seed_train(tmp_path, "mlpending", status="queued")
        client = _client(tmp_path)
        resp = client.post("/api/ml/predictions", json={"train_run_id": "mlpending"})
        assert resp.status_code == 409

    def test_start_no_model_artifact_409(self, tmp_path):
        _seed_train(tmp_path, with_model=False)
        client = _client(tmp_path)
        resp = client.post("/api/ml/predictions", json={"train_run_id": "trainrun1"})
        assert resp.status_code == 409
        assert "模型工件" in resp.json()["detail"]

    def test_start_model_file_missing_409(self, tmp_path):
        _seed_train(tmp_path)
        (tmp_path / "research/ml_train/runs/trainrun1/model.txt").unlink()
        client = _client(tmp_path)
        resp = client.post("/api/ml/predictions", json={"train_run_id": "trainrun1"})
        assert resp.status_code == 409
        assert "模型文件" in resp.json()["detail"]

    def test_start_in_sample_date_409(self, tmp_path):
        _seed_train(tmp_path)
        client = _client(tmp_path)
        resp = client.post(
            "/api/ml/predictions",
            json={"train_run_id": "trainrun1", "date": "2020-09-01"},
        )
        assert resp.status_code == 409
        assert "训练截止" in resp.json()["detail"]

    def test_start_default_date_in_sample_409(self, tmp_path):
        _seed_train(tmp_path, train_end=_LAST_PARTITION)
        client = _client(tmp_path)
        resp = client.post("/api/ml/predictions", json={"train_run_id": "trainrun1"})
        assert resp.status_code == 409

    def test_start_date_not_partition_400(self, tmp_path):
        _seed_train(tmp_path)
        client = _client(tmp_path)
        resp = client.post(
            "/api/ml/predictions",
            json={"train_run_id": "trainrun1", "date": "2021-03-01"},
        )
        assert resp.status_code == 400

    def test_start_validation_422(self, tmp_path):
        client = _client(tmp_path)
        for payload in (
            {"train_run_id": "trainrun1", "unknown_field": 1},
            {"train_run_id": "trainrun1", "top_n": 0},
            {"train_run_id": "trainrun1", "top_n": 501},
        ):
            resp = client.post("/api/ml/predictions", json=payload)
            assert resp.status_code == 422, payload

    def test_list_get_cancel(self, tmp_path):
        _seed_train(tmp_path)
        client = _client(tmp_path)
        run_id = client.post(
            "/api/ml/predictions", json={"train_run_id": "trainrun1"}
        ).json()["run_id"]
        listing = client.get("/api/ml/predictions")
        assert listing.status_code == 200
        assert any(item["run_id"] == run_id for item in listing.json()["items"])
        detail = client.get(f"/api/ml/predictions/{run_id}")
        assert detail.status_code == 200
        assert detail.json()["result"]["items"][0]["symbol"] == "600000.SH"
        conflict = client.post(f"/api/ml/predictions/{run_id}/cancel")
        assert conflict.status_code == 409
        missing = client.post("/api/ml/predictions/nope/cancel")
        assert missing.status_code == 404
        assert client.get("/api/ml/predictions/nope").status_code == 404


class TestMLPublishApi:
    def test_publish_success(self, tmp_path):
        _seed_train(tmp_path)
        client = _client(tmp_path)
        resp = client.post("/api/ml/runs/trainrun1/publish", json={})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["ok"] is True
        assert body["id"].startswith("uf_ml_")
        assert body["version"] == 1
        assert body["label"].startswith("ML-")
        definitions = factor_store.load_all(tmp_path)
        definition = next(d for d in definitions if d["id"] == body["id"])
        assert definition["lang"] == "ml"
        assert definition["status"] == "draft"
        assert definition["group"] == "ML"
        reference = json.loads(definition["formula"])
        assert reference["model_sha256"] == _MODEL_SHA
        assert reference["train_end"] == _TRAIN_END.isoformat()
        assert reference["feature_names"] == _FACTORS
        assert missing_factor_ids([body["id"]]) == []  # 已注册进运行时注册表

    def test_publish_duplicate_409(self, tmp_path):
        _seed_train(tmp_path)
        client = _client(tmp_path)
        assert client.post("/api/ml/runs/trainrun1/publish", json={}).status_code == 200
        resp = client.post("/api/ml/runs/trainrun1/publish", json={})
        assert resp.status_code == 409
        assert "已发布" in resp.json()["detail"]

    def test_publish_custom_label(self, tmp_path):
        _seed_train(tmp_path)
        client = _client(tmp_path)
        resp = client.post(
            "/api/ml/runs/trainrun1/publish", json={"label": "我的模型", "description": "测试"}
        )
        assert resp.status_code == 200
        assert resp.json()["label"] == "我的模型"

    def test_publish_unsuccessful_409(self, tmp_path):
        _seed_train(tmp_path, "mlpending", status="queued")
        client = _client(tmp_path)
        resp = client.post("/api/ml/runs/mlpending/publish", json={})
        assert resp.status_code == 409

    def test_publish_unknown_404(self, tmp_path):
        client = _client(tmp_path)
        resp = client.post("/api/ml/runs/nope/publish", json={})
        assert resp.status_code == 404

    def test_publish_validation_422(self, tmp_path):
        client = _client(tmp_path)
        for payload in ({"unknown_field": 1}, {"label": "长" * 33}):
            resp = client.post("/api/ml/runs/trainrun1/publish", json=payload)
            assert resp.status_code == 422, payload
