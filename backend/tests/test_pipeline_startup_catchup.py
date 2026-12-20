"""盘后管道启动补跑测试 — 离线错过 cron 后重启应补跑, 数据新鲜则跳过。

APScheduler 内存 jobstore 不保留离线错过的触发: 停机错过 15:35 后重启,
daily_pipeline cron 不会自动补跑。启动补跑 job 延迟触发一次陈旧检查,
enriched 落后期望交易日才复用 _scheduled_pipeline_task 补跑(单飞防并发)。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.jobs import daily_pipeline
from app.market_time import CN_TZ
from app.services import preferences


@pytest.fixture(autouse=True)
def _isolated_prefs(tmp_path, monkeypatch):
    path = tmp_path / "preferences.json"
    monkeypatch.setattr(preferences, "_path", lambda: path)
    preferences._invalidate_cache()
    yield
    preferences._invalidate_cache()


def _fake_repo(latest):
    return SimpleNamespace(latest_enriched_date=lambda: latest)


# ── 调度注册 ─────────────────────────────────────────────────────────


def test_start_scheduler_registers_startup_catchup(tmp_path, monkeypatch):
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    now = datetime(2026, 12, 18, 20, 0, tzinfo=CN_TZ)
    scheduler = Mock()
    monkeypatch.setattr(daily_pipeline, "cn_now", lambda: now)
    monkeypatch.setattr(daily_pipeline, "AsyncIOScheduler", lambda **kw: scheduler)

    daily_pipeline.start_scheduler(repo, None)

    calls = [c for c in scheduler.add_job.call_args_list
             if c.kwargs.get("id") == "daily_pipeline_catchup"]
    assert len(calls) == 1, "启动补跑 job 未注册"
    job = calls[0]
    # 延迟一次性触发, 不阻塞启动; 检查体在调度线程执行
    assert job.kwargs["trigger"].run_date == now + timedelta(seconds=60)
    assert job.args[0] is daily_pipeline._pipeline_startup_catchup
    # 原 15:35 cron 保持不变
    (cron,) = [c for c in scheduler.add_job.call_args_list
               if c.kwargs.get("id") == "daily_pipeline"]
    assert cron.kwargs["misfire_grace_time"] == 3600


# ── 陈旧判定与补跑 ───────────────────────────────────────────────────


def _patch_task(monkeypatch):
    task = Mock()
    monkeypatch.setattr(daily_pipeline, "_scheduled_pipeline_task", task)
    return task


def test_catchup_runs_pipeline_when_stale(monkeypatch):
    expected = date(2026, 12, 18)
    monkeypatch.setattr(daily_pipeline, "_expected_review_date", lambda: expected)
    task = _patch_task(monkeypatch)
    paused = Mock(return_value={"ok": True})
    monkeypatch.setattr(daily_pipeline, "_run_pipeline_paused", paused)
    repo = _fake_repo(date(2026, 12, 17))
    capset = object()

    daily_pipeline._pipeline_startup_catchup(repo, capset)

    task.assert_called_once()
    # 委托的执行体必须复用 _run_pipeline_paused(暂停行情+刷缓存), 与 cron 同语义
    fn = task.call_args.args[0]
    fn(on_progress=None)
    paused.assert_called_once_with(repo, capset, None)


def test_catchup_skips_when_fresh(monkeypatch):
    expected = date(2026, 12, 18)
    monkeypatch.setattr(daily_pipeline, "_expected_review_date", lambda: expected)
    task = _patch_task(monkeypatch)

    daily_pipeline._pipeline_startup_catchup(_fake_repo(expected), None)
    daily_pipeline._pipeline_startup_catchup(_fake_repo(expected + timedelta(days=1)), None)

    task.assert_not_called()


def test_catchup_runs_when_no_data(monkeypatch):
    """enriched 完全缺失视为陈旧(与复盘门控同口径), 首次启动自动补齐。"""
    monkeypatch.setattr(daily_pipeline, "_expected_review_date", lambda: date(2026, 12, 18))
    task = _patch_task(monkeypatch)

    daily_pipeline._pipeline_startup_catchup(_fake_repo(None), None)

    task.assert_called_once()


# ── 定版线/交易日历口径 (走真实 _expected_review_date, 日历回退周几近似) ──


def _patch_clock(monkeypatch, now):
    from app.services import ai_data_quality

    monkeypatch.setattr(ai_data_quality, "_trading_calendar", lambda: None)
    monkeypatch.setattr(daily_pipeline, "cn_now", lambda: now)


def test_before_cutoff_fresh_data_skips(monkeypatch):
    # 周五 10:00 未过 15:35 定版线 → 期望周四; 数据已到周四 → 不补跑
    _patch_clock(monkeypatch, datetime(2026, 12, 18, 10, 0, tzinfo=CN_TZ))
    task = _patch_task(monkeypatch)

    daily_pipeline._pipeline_startup_catchup(_fake_repo(date(2026, 12, 17)), None)

    task.assert_not_called()


def test_after_cutoff_missing_today_runs(monkeypatch):
    # 周五 16:00 已过定版线 → 期望周五; 数据停在周四(离线错过 cron) → 补跑
    _patch_clock(monkeypatch, datetime(2026, 12, 18, 16, 0, tzinfo=CN_TZ))
    task = _patch_task(monkeypatch)

    daily_pipeline._pipeline_startup_catchup(_fake_repo(date(2026, 12, 17)), None)

    task.assert_called_once()


def test_weekend_with_friday_data_skips(monkeypatch):
    # 周六启动 → 期望周五; 周五数据已齐 → 不补跑
    _patch_clock(monkeypatch, datetime(2026, 12, 19, 10, 0, tzinfo=CN_TZ))
    task = _patch_task(monkeypatch)

    daily_pipeline._pipeline_startup_catchup(_fake_repo(date(2026, 12, 18)), None)

    task.assert_not_called()


def test_multi_day_gap_runs_once(monkeypatch):
    # 停机多日: 周一 16:00 启动, 数据停在上周三 → 触发一次补跑(管道增量补齐缺口)
    _patch_clock(monkeypatch, datetime(2026, 12, 21, 16, 0, tzinfo=CN_TZ))
    task = _patch_task(monkeypatch)

    daily_pipeline._pipeline_startup_catchup(_fake_repo(date(2026, 12, 16)), None)

    task.assert_called_once()
