"""P3: 每日 ML 模型监控调度测试 (镜像 guardian_schedule 口径)。"""
from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace

import pytest

from app.services import preferences
from app.services.ml_monitor_schedule import (
    build_ml_monitor_fingerprint,
    run_daily_ml_monitor,
)

WEEKDAY = date(2026, 8, 12)  # 周三
WEEKEND = date(2026, 8, 15)  # 周六


class _RecordingManager:
    def __init__(self):
        self.calls: list[dict] = []
        self._runs: dict[str, dict] = {}
        self.store = SimpleNamespace(
            namespace="ml_monitor",
            get=lambda run_id: self._runs.get(run_id),
        )

    def start(self, request, fingerprint, *, force=False, source="manual", run_id=None):
        self.calls.append({
            "request": request,
            "fingerprint": fingerprint,
            "force": force,
            "source": source,
            "run_id": run_id,
        })
        manifest = {"run_id": run_id}
        self._runs[run_id] = manifest
        return manifest


class _Repo:
    def __init__(self, data_dir, latest=date(2026, 8, 12)):
        self.store = SimpleNamespace(data_dir=data_dir)
        self._latest = latest

    def latest_enriched_date(self, asset_type="stock"):
        return self._latest


def _app_state(tmp_path, manager=None, latest=date(2026, 8, 12)):
    return SimpleNamespace(
        ml_monitor_manager=manager,
        repo=_Repo(tmp_path, latest),
    )


def _enable(monkeypatch, enabled=True, day=WEEKDAY):
    monkeypatch.setattr(
        preferences,
        "get_ml_monitor_schedule",
        lambda: {"ml_monitor_schedule_enabled": enabled},
    )
    monkeypatch.setattr(
        "app.services.ml_monitor_schedule.beijing_date", lambda now=None: day
    )


def test_disabled_by_config(monkeypatch, tmp_path):
    _enable(monkeypatch, False)
    manager = _RecordingManager()
    result = run_daily_ml_monitor(_app_state(tmp_path, manager))
    assert result["status"] == "disabled"
    assert manager.calls == []


def test_weekend_skipped(monkeypatch, tmp_path):
    _enable(monkeypatch, day=WEEKEND)
    manager = _RecordingManager()
    result = run_daily_ml_monitor(_app_state(tmp_path, manager))
    assert result["status"] == "weekday_mismatch"
    assert manager.calls == []


def test_weekday_enqueues_once_per_day(monkeypatch, tmp_path):
    _enable(monkeypatch)
    manager = _RecordingManager()
    state = _app_state(tmp_path, manager)
    result = run_daily_ml_monitor(state)
    assert result["status"] == "enqueued"
    assert result["run_id"] == "ml-monitor-daily-2026-08-12"
    assert manager.calls[0]["source"] == "scheduled"
    assert manager.calls[0]["force"] is False
    assert manager.calls[0]["fingerprint"]["source_claim"] == result["run_id"]
    # 同日重复触发: 日 claim 已存在 → already_claimed, 不再入队
    again = run_daily_ml_monitor(state)
    assert again["status"] == "already_claimed"
    assert len(manager.calls) == 1


def test_no_data_skipped(monkeypatch, tmp_path):
    _enable(monkeypatch)
    manager = _RecordingManager()
    result = run_daily_ml_monitor(_app_state(tmp_path, manager, latest=None))
    assert result["status"] == "no_data"
    assert manager.calls == []


def test_missing_manager_raises(monkeypatch, tmp_path):
    _enable(monkeypatch)
    with pytest.raises(RuntimeError):
        run_daily_ml_monitor(_app_state(tmp_path, None))


def test_fingerprint_stable_and_model_sensitive(tmp_path):
    repo = _Repo(tmp_path)
    first = build_ml_monitor_fingerprint(repo)
    assert first == build_ml_monitor_fingerprint(repo)
    assert first["models"]["count"] == 0
    # 发布一个 ml 因子定义 → 模型集合摘要变化 (draft 不计入)
    definitions_dir = tmp_path / "user_data" / "custom_factors"
    definitions_dir.mkdir(parents=True, exist_ok=True)
    definition = {
        "id": "uf_ml_x", "kind": "custom", "version": 1, "label": "M",
        "lang": "ml", "status": "draft", "updated_at": "2026-08-12T00:00:00",
    }
    path = definitions_dir / "uf_ml_x.json"
    path.write_text(json.dumps(definition), encoding="utf-8")
    assert build_ml_monitor_fingerprint(repo)["models"]["count"] == 0
    definition["status"] = "active"
    path.write_text(json.dumps(definition), encoding="utf-8")
    second = build_ml_monitor_fingerprint(repo)
    assert second["models"]["count"] == 1
    assert second["models"]["digest"] != first["models"]["digest"]


def test_fingerprint_changes_with_new_partition(tmp_path):
    before = build_ml_monitor_fingerprint(_Repo(tmp_path, date(2026, 8, 12)))
    after = build_ml_monitor_fingerprint(_Repo(tmp_path, date(2026, 8, 13)))
    assert before["latest_enriched_date"] == "2026-08-12"
    assert after["latest_enriched_date"] == "2026-08-13"
