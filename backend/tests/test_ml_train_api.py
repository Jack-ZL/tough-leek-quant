"""ML 模型工场 P1 API 层测试: 假管理器 + 真实 MiningRunStore (仿进化 API 测试)。"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.ml_train import router
from app.services.mining_jobs import MiningRunStore


class _Repo:
    def __init__(self, data_dir: Path) -> None:
        self.store = SimpleNamespace(data_dir=data_dir)


class _Manager:
    """假管理器: start 直接落一个 succeeded run + summary。"""

    def __init__(self, data_dir: Path, summary: dict | None = None) -> None:
        self.store = MiningRunStore(data_dir, namespace="ml_train")
        self._summary = summary

    def start(self, request, fingerprint, force=False, source="manual", run_id=None):
        del force, source
        manifest = self.store.create(request, fingerprint, run_id=run_id)
        self.store.transition_status(manifest["run_id"], "running")
        self.store.transition_status(manifest["run_id"], "succeeded")
        if self._summary is not None:
            self.store.write_summary(manifest["run_id"], self._summary)
        return self.store.get(manifest["run_id"])

    def cancel(self, run_id):
        manifest = self.store.get(run_id)
        if manifest is None:
            raise KeyError(run_id)
        return self.store.transition_status(run_id, "cancelled")


def _write_enriched(data_dir: Path, count: int, first: date = date(2020, 1, 1)) -> None:
    root = data_dir / "kline_daily_enriched"
    for index in range(count):
        value = first + timedelta(days=index)
        partition = root / f"date={value.isoformat()}"
        partition.mkdir(parents=True, exist_ok=True)
        (partition / "part.parquet").touch()


def _summary() -> dict:
    return {
        "status": "succeeded",
        "algorithm_version": "ml-train-v2",
        "panel": {"n_symbols": 100, "n_days": 300},
        "cv": {"n_folds": 2, "ic_mean": 0.03, "folds": []},
        "holdout": {"ic_mean": 0.02, "ir": 0.5, "n_days": 58},
        "feature_importance": [],
        "model": {"num_trees": 200, "path": None},
        "elapsed_ms": 10,
    }


def _client(tmp_path: Path, summary: dict | None = None):
    _write_enriched(tmp_path, 400)
    app = FastAPI()
    app.include_router(router)
    app.state.repo = _Repo(tmp_path)
    app.state.ml_train_manager = _Manager(tmp_path, summary)
    return TestClient(app)


_BODY = {"factor_names": ["change_pct", "momentum_20d"]}


class TestMLTrainApi:
    def test_start_run(self, tmp_path):
        client = _client(tmp_path, _summary())
        resp = client.post("/api/ml/runs", json=_BODY)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "succeeded"
        assert "run_id" in body
        assert body["cv"]["n_folds"] == 2
        assert "folds" not in body["cv"]  # 列表投影不带明细

    def test_start_insufficient_data_409(self, tmp_path):
        _write_enriched(tmp_path, 50)
        app = FastAPI()
        app.include_router(router)
        app.state.repo = _Repo(tmp_path)
        app.state.ml_train_manager = _Manager(tmp_path)
        resp = TestClient(app).post("/api/ml/runs", json=_BODY)
        assert resp.status_code == 409

    def test_start_rejects_extra_field(self, tmp_path):
        client = _client(tmp_path)
        resp = client.post("/api/ml/runs", json={**_BODY, "bogus": 1})
        assert resp.status_code == 422

    def test_start_requires_factors(self, tmp_path):
        client = _client(tmp_path)
        assert client.post("/api/ml/runs", json={}).status_code == 422
        assert client.post(
            "/api/ml/runs", json={"factor_names": ["change_pct"]}
        ).status_code == 422

    def test_start_rejects_unknown_factor(self, tmp_path):
        client = _client(tmp_path)
        resp = client.post(
            "/api/ml/runs", json={"factor_names": ["change_pct", "no_such_factor"]}
        )
        assert resp.status_code == 422

    def test_start_rejects_duplicate_factor(self, tmp_path):
        client = _client(tmp_path)
        resp = client.post(
            "/api/ml/runs", json={"factor_names": ["change_pct", "change_pct"]}
        )
        assert resp.status_code == 422

    def test_horizon_bounds_422(self, tmp_path):
        client = _client(tmp_path)
        assert client.post(
            "/api/ml/runs", json={**_BODY, "horizon": 0}
        ).status_code == 422
        assert client.post(
            "/api/ml/runs", json={**_BODY, "horizon": 21}
        ).status_code == 422

    def test_n_trials_bounds_422(self, tmp_path):
        client = _client(tmp_path)
        assert client.post(
            "/api/ml/runs", json={**_BODY, "n_trials": -1}
        ).status_code == 422
        assert client.post(
            "/api/ml/runs", json={**_BODY, "n_trials": 65}
        ).status_code == 422

    def test_n_trials_changes_run_signature(self, tmp_path):
        client = _client(tmp_path, _summary())
        first = client.post("/api/ml/runs", json=_BODY).json()["run_id"]
        second = client.post(
            "/api/ml/runs", json={**_BODY, "n_trials": 4}
        ).json()["run_id"]
        store = client.app.state.ml_train_manager.store
        assert store.get(first)["run_signature"] != store.get(second)["run_signature"]

    def test_tuning_projection_summary_only(self, tmp_path):
        summary = {
            **_summary(),
            "tuning": {
                "n_trials_requested": 4,
                "trials_total": 5,
                "timed_out": False,
                "best_trial": 2,
                "best_params": {"num_leaves": 31},
                "best_cv_ic_mean": 0.04,
                "trials": [{"number": 0, "params": {}, "cv_ic_mean": 0.03}],
            },
        }
        client = _client(tmp_path, summary)
        body = client.post("/api/ml/runs", json={**_BODY, "n_trials": 4}).json()
        assert body["tuning"] == {
            "trials_total": 5, "best_cv_ic_mean": 0.04, "timed_out": False,
        }
        detail = client.get(f"/api/ml/runs/{body['run_id']}").json()
        assert len(detail["result"]["tuning"]["trials"]) == 1
        assert detail["result"]["tuning"]["best_params"] == {"num_leaves": 31}

    def test_list_and_get_run(self, tmp_path):
        client = _client(tmp_path, _summary())
        run_id = client.post("/api/ml/runs", json=_BODY).json()["run_id"]
        listing = client.get("/api/ml/runs")
        assert listing.status_code == 200
        assert any(item["run_id"] == run_id for item in listing.json()["items"])
        detail = client.get(f"/api/ml/runs/{run_id}")
        assert detail.status_code == 200
        result = detail.json()["result"]
        assert result["algorithm_version"] == "ml-train-v2"
        assert "feature_importance" in result

    def test_get_missing_404(self, tmp_path):
        client = _client(tmp_path)
        assert client.get("/api/ml/runs/nope").status_code == 404

    def test_cancel_run(self, tmp_path):
        client = _client(tmp_path, _summary())
        run_id = client.post("/api/ml/runs", json=_BODY).json()["run_id"]
        # succeeded 是终态, 取消应 409 (与挖掘/进化同口径)
        resp = client.post(f"/api/ml/runs/{run_id}/cancel")
        assert resp.status_code == 409
        assert client.post("/api/ml/runs/nope/cancel").status_code == 404
