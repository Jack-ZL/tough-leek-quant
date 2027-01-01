"""复盘推送触发方式 review_push_mode 测试 — auto/manual 白名单与默认值 + 推送门控。"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services import preferences


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    path = tmp_path / "preferences.json"
    monkeypatch.setattr(preferences, "_path", lambda: path)
    preferences._invalidate_cache()
    yield path
    preferences._invalidate_cache()


def test_review_push_mode_defaults_to_manual():
    assert preferences.get_review_push_mode() == "manual"


def test_set_and_get_review_push_mode():
    assert preferences.set_review_push_mode("auto") == "auto"
    assert preferences.get_review_push_mode() == "auto"

    assert preferences.set_review_push_mode("manual") == "manual"
    assert preferences.get_review_push_mode() == "manual"


def test_set_review_push_mode_rejects_invalid_value():
    assert preferences.set_review_push_mode("bogus") == "manual"
    assert preferences.get_review_push_mode() == "manual"


# ── 推送门控 ────────────────────────────────────────────────────────
# 门控语义:
#   manual: 定时复盘只归档不推送; 手动保存需显式 push=True 才推
#   auto:   归档即推(与旧逻辑一致)

def test_save_report_manual_requires_explicit_push(monkeypatch):
    from app.api import market_recap
    from app.jobs import daily_pipeline

    pushed: list[dict] = []
    monkeypatch.setattr(
        "app.services.market_recap_reports.save_report",
        lambda d: {"id": "r1"},
    )
    monkeypatch.setattr(
        daily_pipeline,
        "_maybe_push_review",
        lambda content, meta: pushed.append(meta),
    )
    preferences.set_review_push_mode("manual")

    # 默认 push=False: manual 模式下只归档, 不外发
    market_recap.save_report(None, market_recap.SaveReportRequest(as_of="2026-07-18", content="正文"))
    assert pushed == []

    # 显式 push=True: manual 模式下外发
    market_recap.save_report(None, market_recap.SaveReportRequest(as_of="2026-07-18", content="正文", push=True))
    assert pushed == [{"as_of": "2026-07-18", "emotion_label": ""}]


def test_save_report_auto_pushes_without_flag(monkeypatch):
    from app.api import market_recap
    from app.jobs import daily_pipeline

    pushed: list[dict] = []
    monkeypatch.setattr(
        "app.services.market_recap_reports.save_report",
        lambda d: {"id": "r1"},
    )
    monkeypatch.setattr(
        daily_pipeline,
        "_maybe_push_review",
        lambda content, meta: pushed.append(meta),
    )
    preferences.set_review_push_mode("auto")

    # auto 模式: 无需 push 标志即外发
    market_recap.save_report(None, market_recap.SaveReportRequest(as_of="2026-07-18", content="正文"))
    assert pushed == [{"as_of": "2026-07-18", "emotion_label": ""}]


def _patch_scheduled_review(monkeypatch, pushed: list, archived: list):
    """装配定时复盘的依赖: 有 AI key、流式产出固定内容、捕获归档与推送调用。"""
    from app.jobs import daily_pipeline

    async def _fake_stream(*a, **k):
        return "正文", {"as_of": "2026-07-18", "emotion_label": "中性"}

    monkeypatch.setattr("app.secrets_store.get_ai_key", lambda: "sk-test")
    # 节假日门控默认放行: 避免测试触真实交易日探针 (网络); 休市/未知语义另有专测
    monkeypatch.setattr("app.services.trading_day.is_trading_day", lambda *a, **k: True)
    monkeypatch.setattr(daily_pipeline, "_stream_review_with_retry", _fake_stream)
    monkeypatch.setattr(
        "app.services.market_recap_reports.save_report",
        lambda d: archived.append(d) or {"id": "r1"},
    )
    monkeypatch.setattr(
        daily_pipeline,
        "_maybe_push_review",
        lambda content, meta: pushed.append(meta),
    )


def test_scheduled_review_manual_archives_without_push(monkeypatch):
    from app.jobs import daily_pipeline

    pushed: list = []
    archived: list = []
    _patch_scheduled_review(monkeypatch, pushed, archived)
    preferences.set_review_push_mode("manual")

    asyncio.run(daily_pipeline._run_scheduled_review(None))

    # manual 模式: 归档发生, 但不外发
    assert len(archived) == 1
    assert pushed == []


def test_scheduled_review_auto_pushes(monkeypatch):
    from app.jobs import daily_pipeline

    pushed: list = []
    archived: list = []
    _patch_scheduled_review(monkeypatch, pushed, archived)
    preferences.set_review_push_mode("auto")

    asyncio.run(daily_pipeline._run_scheduled_review(None))

    # auto 模式: 归档并外发
    assert len(archived) == 1
    assert pushed == [{"as_of": "2026-07-18", "emotion_label": "中性"}]


# ── 节假日门控 ────────────────────────────────────────────────────────
# cron mon-fri 只排周末; 法定节假日由交易日探针在 job 内拦截。

def test_scheduled_review_skipped_on_holiday(monkeypatch):
    """探针确定休市 (如元旦): 不生成/不归档/不推送。"""
    from app.jobs import daily_pipeline

    pushed: list = []
    archived: list = []
    _patch_scheduled_review(monkeypatch, pushed, archived)
    preferences.set_review_push_mode("auto")
    monkeypatch.setattr("app.services.trading_day.is_trading_day", lambda *a, **k: False)

    async def _no_stream(*a, **k):
        raise AssertionError("休市日不应生成复盘")

    monkeypatch.setattr(daily_pipeline, "_stream_review_with_retry", _no_stream)
    asyncio.run(daily_pipeline._run_scheduled_review(None))
    assert archived == [] and pushed == []


def test_scheduled_review_unknown_trading_day_still_runs(monkeypatch):
    """探针未知 (None): 维持周几近似照常运行 (fail-open, 与行情轮询门控同契约)。"""
    from app.jobs import daily_pipeline

    pushed: list = []
    archived: list = []
    _patch_scheduled_review(monkeypatch, pushed, archived)
    preferences.set_review_push_mode("auto")
    monkeypatch.setattr("app.services.trading_day.is_trading_day", lambda *a, **k: None)

    asyncio.run(daily_pipeline._run_scheduled_review(None))
    assert len(archived) == 1 and len(pushed) == 1


# ── 数据新鲜度门控 ────────────────────────────────────────────────────
# 语义: 定时复盘生成前 enriched 必须达到期望交易日; 落后时等待/补跑管道;
# 补跑失败/等待超时后带警告照常推送, 绝不静默推旧数据。

_CN_TZ = timezone(timedelta(hours=8))


def _repo_with_date(latest):
    """fake repo: 只暴露 enriched_latest_date (fake meta 无 audit_id, 不触 repo.store)。"""
    holder = {"latest": latest}
    return SimpleNamespace(enriched_latest_date=lambda: holder["latest"]), holder


def test_scheduled_review_fresh_data_skips_catchup(monkeypatch):
    from app.jobs import daily_pipeline

    pushed: list = []
    archived: list = []
    _patch_scheduled_review(monkeypatch, pushed, archived)
    preferences.set_review_push_mode("auto")
    expected = date(2026, 7, 17)
    monkeypatch.setattr(daily_pipeline, "_expected_review_date", lambda: expected)
    monkeypatch.setattr(
        daily_pipeline, "_run_tracked",
        lambda *a, **k: pytest.fail("数据新鲜不得触发补跑"),
    )
    repo, _ = _repo_with_date(expected)

    asyncio.run(daily_pipeline._run_scheduled_review(repo))

    assert len(archived) == 1
    assert pushed == [{"as_of": "2026-07-18", "emotion_label": "中性"}]


def test_scheduled_review_catchup_success_no_warning(monkeypatch):
    from app.jobs import daily_pipeline

    pushed: list = []
    archived: list = []
    _patch_scheduled_review(monkeypatch, pushed, archived)
    preferences.set_review_push_mode("auto")
    expected = date(2026, 7, 17)
    repo, holder = _repo_with_date(date(2026, 7, 16))
    monkeypatch.setattr(daily_pipeline, "_expected_review_date", lambda: expected)
    monkeypatch.setattr(daily_pipeline, "_get_app_state",
                        lambda: SimpleNamespace(capabilities=object()))
    monkeypatch.setattr("app.services.pipeline_jobs.job_store.active_id", lambda: None)

    def fake_run_tracked(fn, label):
        assert label == "review_data_catchup"
        holder["latest"] = expected  # 模拟管道落盘 + refresh_cache 后的新鲜性
        return True

    monkeypatch.setattr(daily_pipeline, "_run_tracked", fake_run_tracked)

    asyncio.run(daily_pipeline._run_scheduled_review(repo))

    assert len(archived) == 1
    assert pushed == [{"as_of": "2026-07-18", "emotion_label": "中性"}]


def test_scheduled_review_catchup_failure_pushes_with_warning(monkeypatch):
    from app.jobs import daily_pipeline

    pushed: list = []
    archived: list = []
    _patch_scheduled_review(monkeypatch, pushed, archived)
    preferences.set_review_push_mode("auto")
    expected = date(2026, 7, 17)
    repo, _ = _repo_with_date(date(2026, 7, 16))
    monkeypatch.setattr(daily_pipeline, "_expected_review_date", lambda: expected)
    monkeypatch.setattr(daily_pipeline, "_get_app_state",
                        lambda: SimpleNamespace(capabilities=object()))
    monkeypatch.setattr("app.services.pipeline_jobs.job_store.active_id", lambda: None)
    monkeypatch.setattr(daily_pipeline, "_run_tracked", lambda fn, label: False)

    asyncio.run(daily_pipeline._run_scheduled_review(repo))

    # 仍归档+推送, 但归档体干净、推送 meta 带滞后警告
    assert len(archived) == 1
    assert "stale_warning" not in archived[0]
    assert len(pushed) == 1
    assert "2026-07-16" in pushed[0]["stale_warning"]
    assert "2026-07-17" in pushed[0]["stale_warning"]


def test_scheduled_review_waits_for_active_pipeline(monkeypatch):
    from app.jobs import daily_pipeline

    pushed: list = []
    archived: list = []
    _patch_scheduled_review(monkeypatch, pushed, archived)
    preferences.set_review_push_mode("auto")
    expected = date(2026, 7, 17)
    repo, holder = _repo_with_date(date(2026, 7, 16))
    monkeypatch.setattr(daily_pipeline, "_expected_review_date", lambda: expected)
    monkeypatch.setattr(daily_pipeline, "_REVIEW_DATA_POLL_S", 0.01)
    monkeypatch.setattr(
        daily_pipeline, "_run_tracked",
        lambda *a, **k: pytest.fail("已有管道在跑时不得重复补跑"),
    )
    polls = {"n": 0}

    def fake_active_id():
        polls["n"] += 1
        if polls["n"] >= 2:
            holder["latest"] = expected  # 第 2 轮轮询时管道已落盘刷缓存
        return "j1"

    monkeypatch.setattr("app.services.pipeline_jobs.job_store.active_id", fake_active_id)

    asyncio.run(daily_pipeline._run_scheduled_review(repo))

    assert polls["n"] >= 2
    assert pushed == [{"as_of": "2026-07-18", "emotion_label": "中性"}]


def test_scheduled_review_wait_timeout_pushes_with_warning(monkeypatch):
    from app.jobs import daily_pipeline

    pushed: list = []
    archived: list = []
    _patch_scheduled_review(monkeypatch, pushed, archived)
    preferences.set_review_push_mode("auto")
    expected = date(2026, 7, 17)
    repo, _ = _repo_with_date(date(2026, 7, 16))
    monkeypatch.setattr(daily_pipeline, "_expected_review_date", lambda: expected)
    monkeypatch.setattr(daily_pipeline, "_REVIEW_DATA_POLL_S", 0.01)
    monkeypatch.setattr(daily_pipeline, "_REVIEW_DATA_TIMEOUT_S", 0.05)
    monkeypatch.setattr("app.services.pipeline_jobs.job_store.active_id", lambda: "j1")
    monkeypatch.setattr(
        daily_pipeline, "_run_tracked",
        lambda *a, **k: pytest.fail("等待已有 job 超时不得转为补跑"),
    )

    asyncio.run(daily_pipeline._run_scheduled_review(repo))

    assert len(archived) == 1
    assert len(pushed) == 1
    assert "stale_warning" in pushed[0]


def test_review_push_stale_warning_reaches_all_channels(monkeypatch):
    from app.jobs import daily_pipeline

    calls = []
    email_config = {
        "host": "smtp.example.com",
        "username": "bot@example.com",
        "from_address": "bot@example.com",
        "to_addresses": ["alerts@example.com"],
    }
    monkeypatch.setattr("app.services.preferences.get_review_push_channels",
                        lambda: ["feishu", "wecom", "dingtalk", "custom", "email"])
    monkeypatch.setattr("app.services.preferences.get_feishu_webhook_url", lambda: "u")
    monkeypatch.setattr("app.services.preferences.get_feishu_webhook_secret", lambda: "s")
    monkeypatch.setattr("app.services.preferences.get_wecom_webhook_url", lambda: "u")
    monkeypatch.setattr("app.services.preferences.get_dingtalk_webhook_url", lambda: "u")
    monkeypatch.setattr("app.services.preferences.get_dingtalk_webhook_secret", lambda: "s")
    monkeypatch.setattr("app.services.preferences.get_custom_webhook_url", lambda: "u")
    monkeypatch.setattr("app.services.preferences.get_email_smtp_config", lambda: email_config)
    monkeypatch.setattr("app.secrets_store.get_custom_webhook_secret", lambda: "s")
    monkeypatch.setattr("app.secrets_store.get_email_smtp_password", lambda: "p")
    for channel, name in (("feishu", "send_feishu_card"),
                          ("wecom", "send_wecom_markdown"),
                          ("dingtalk", "send_dingtalk_markdown"),
                          ("custom", "send_custom")):
        monkeypatch.setattr(
            f"app.services.webhook_adapter.{name}",
            lambda *a, _n=channel, **k: calls.append((_n, a, k)) or True,
        )
    monkeypatch.setattr(
        "app.services.email_adapter.send_email",
        lambda *a, **k: calls.append(("email", a, k)) or True,
    )

    warning = "数据截至 2026-07-16，当日(2026-07-17)数据未同步"
    daily_pipeline._maybe_push_review(
        "复盘正文", {"as_of": "2026-07-16", "stale_warning": warning})

    assert [name for name, _, _ in calls] == ["feishu", "wecom", "dingtalk", "custom", "email"]
    bodies = {
        "feishu": calls[0][1][3],
        "wecom": calls[1][1][2],
        "dingtalk": calls[2][1][2],
        "custom": calls[3][1][2],
        "email": calls[4][1][3],
    }
    for name, args, _kwargs in calls:
        # email 的 send_email(config, password, title, body): 标题在 args[2]
        title_idx = 2 if name == "email" else 1
        assert args[title_idx] == "[数据滞后] 每日复盘", name
        body = bodies[name]
        assert f"**警告：{warning}**" in body, name
        assert body.index(warning) < body.index("复盘正文"), name
    # 邮件 HTML 版同样携带警告
    assert warning in calls[4][2]["html_body"]


def test_expected_review_date_cutoff_and_holiday(monkeypatch):
    from app.jobs import daily_pipeline
    from app.services import ai_data_quality as adq

    calendar = {date(2026, 9, 28), date(2026, 9, 29), date(2026, 9, 30),
                date(2026, 12, 9), date(2026, 12, 10)}
    monkeypatch.setattr(adq, "_trading_calendar", lambda: calendar)

    # 定版线(15:35)前期望上一交易日, 之后期望今天
    monkeypatch.setattr(daily_pipeline, "cn_now",
                        lambda: datetime(2026, 12, 10, 15, 10, tzinfo=_CN_TZ))
    assert daily_pipeline._expected_review_date() == date(2026, 12, 9)
    monkeypatch.setattr(daily_pipeline, "cn_now",
                        lambda: datetime(2026, 12, 10, 16, 30, tzinfo=_CN_TZ))
    assert daily_pipeline._expected_review_date() == date(2026, 12, 10)

    # 节假日(10-01 周四不在日历)回退最近交易日 09-30
    monkeypatch.setattr(daily_pipeline, "cn_now",
                        lambda: datetime(2026, 10, 1, 16, 30, tzinfo=_CN_TZ))
    assert daily_pipeline._expected_review_date() == date(2026, 9, 30)
