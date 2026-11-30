"""港股监控轮 (hk3): 引擎市场分桶 / HK 闸门 fail-closed / 独立拉取评估 / 告警统一出口。

时段本身的半日市/午休语义由 test_market_time.py 钉死; 这里验证闸门接线、
探针 None 即拒、无 HK 规则零拉取、单位口径 (volume 股 / change_pct 小数) 与
CN/HK 事件 schema 差异 (CN 不变, HK 附 market/quote_delay_minutes)。
"""
from __future__ import annotations

import threading
import time
from datetime import date, datetime
from types import SimpleNamespace

import polars as pl
import pytest

from app.market import Market, clear_half_days, register_half_days, rules_for
from app.market_time import CN_TZ, in_continuous_session
from app.services import quote_service as qs
from app.services import trading_day
from app.strategy import monitor as monitor_mod
from app.strategy.monitor import MonitorRuleEngine


def _rule(rule_id: str, **kw) -> dict:
    base = {
        "id": rule_id, "type": "price", "asset_type": "stock", "scope": "symbols",
        "symbols": [], "conditions": [], "logic": "and", "cooldown_seconds": 0,
        "severity": "info", "message": "",
    }
    base.update(kw)
    return base


def _df(rows: list[dict]) -> pl.DataFrame:
    return pl.DataFrame(rows)


def _hk_row(symbol="00700.HK", name="腾讯控股", close=450.0, **kw) -> dict:
    row = {
        "symbol": symbol, "name": name, "close": close, "open": close,
        "high": close, "low": close, "prev_close": close / 1.02,
        "change_pct": 0.02, "change_amount": close * 0.02, "amplitude": 0.03,
        "volume": 2_000_000, "amount": 9e8, "turnover_rate": 0.001,
    }
    row.update(kw)
    return row


# ── 引擎: 标的分桶与市场过滤 ──────────────────────────────


def test_hk_monitor_symbols_bucketing():
    engine = MonitorRuleEngine()
    engine.set_rules([
        _rule("hk_stock", symbols=["00700.HK", "00005.HK"]),
        _rule("hk_index", asset_type="index", symbols=["HSI"]),
        _rule("hk_date", type="date", symbols=["00700.HK"], remind_date="2026-11-29"),
        _rule("cn_all", scope="all"),
        _rule("cn_stock", symbols=["600519.SH"]),
        _rule("hk_off", symbols=["09988.HK"], enabled=False),
    ])
    # date 规则无行情需求; disabled 规则在 set_rules 即被剔除; CN 规则不混入。
    assert engine.hk_monitor_symbols("stock") == {"00700.HK", "00005.HK"}
    assert engine.hk_monitor_symbols("index") == {"HSI"}


def test_cn_scope_all_does_not_eat_hk_df():
    engine = MonitorRuleEngine()
    engine.set_rules([
        _rule("cn_all", scope="all", conditions=[{"field": "close", "op": ">=", "value": 100}]),
        _rule("hk", symbols=["00700.HK"],
              conditions=[{"field": "close", "op": ">=", "value": 400}]),
    ])
    hk_df = _df([_hk_row()])
    # CN scope=all 规则恒归 CN 桶, 不吃 HK df (只命中 hk 规则)。
    events = engine.evaluate(hk_df, market=Market.HK)
    assert [ev["rule_id"] for ev in events] == ["hk"]
    # HK 规则也不进 CN 轮 (默认 market)。CN scope=all 规则按传入 df 行评估,
    # 行归属由调用方保证 (CN 轮只喂 CN enriched), 故用纯 HK 规则引擎验证。
    hk_only = MonitorRuleEngine()
    hk_only.set_rules([
        _rule("hk", symbols=["00700.HK"],
              conditions=[{"field": "close", "op": ">=", "value": 400}]),
    ])
    assert hk_only.evaluate(hk_df) == []


def test_hk_event_carries_market_and_delay_cn_unchanged():
    engine = MonitorRuleEngine()
    engine.set_rules([
        _rule("hk", symbols=["00700.HK"],
              conditions=[{"field": "close", "op": ">=", "value": 400}]),
        _rule("cn", symbols=["600519.SH"],
              conditions=[{"field": "close", "op": ">=", "value": 100}]),
    ])
    hk_events = engine.evaluate(_df([_hk_row()]), market=Market.HK)
    assert len(hk_events) == 1
    assert hk_events[0]["market"] == "HK"
    assert hk_events[0]["quote_delay_minutes"] == 15
    assert "+2.0%" in hk_events[0]["message"]  # change_pct 小数制 ×100 展示

    cn_events = engine.evaluate(_df([_hk_row(symbol="600519.SH", name="贵州茅台", close=1700.0)]))
    assert len(cn_events) == 1
    assert "market" not in cn_events[0]
    assert "quote_delay_minutes" not in cn_events[0]


def test_hk_price_cooldown(monkeypatch):
    clock = [1_000_000.0]
    monkeypatch.setattr(monitor_mod.time, "time", lambda: clock[0])
    engine = MonitorRuleEngine()
    engine.set_rules([
        _rule("hk", symbols=["00700.HK"], cooldown_seconds=3600,
              conditions=[{"field": "close", "op": ">=", "value": 400}]),
    ])
    df = _df([_hk_row()])
    assert len(engine.evaluate(df, market=Market.HK)) == 1
    clock[0] += 60
    assert engine.evaluate(df, market=Market.HK) == []  # cooldown 内去重
    clock[0] += 3601
    assert len(engine.evaluate(df, market=Market.HK)) == 1  # 过窗重触发


def test_hk_volume_threshold_is_shares_not_lots():
    engine = MonitorRuleEngine()
    engine.set_rules([
        _rule("hk_vol", symbols=["00700.HK"],
              conditions=[{"field": "volume", "op": ">=", "value": 1_000_000}]),
    ])
    # 腾讯港股快照 volume=股: 200 万股达标; 2 万 (若误按手×100 才会达标) 不达标。
    assert len(engine.evaluate(_df([_hk_row(volume=2_000_000)]), market=Market.HK)) == 1
    assert engine.evaluate(_df([_hk_row(volume=20_000)]), market=Market.HK) == []


def test_hk_index_change_pct_stays_decimal():
    engine = MonitorRuleEngine()
    engine.set_rules([
        _rule("hsi", asset_type="index", symbols=["HSI"],
              conditions=[{"field": "change_pct", "op": ">=", "value": 0.015}]),
    ])
    df = _df([_hk_row(symbol="HSI", name="恒生指数", close=26000.0, change_pct=0.02)])
    events = engine.evaluate(df, asset_type="index", market=Market.HK)
    assert len(events) == 1
    assert "+2.0%" in events[0]["message"]
    # 0.1% 不达 1.5% 阈值 (若误把小数当百分数比较会错误触发)。
    df_low = _df([_hk_row(symbol="HSI", name="恒生指数", close=26000.0, change_pct=0.001)])
    assert engine.evaluate(df_low, asset_type="index", market=Market.HK) == []


# ── 快照 df 构造: 重命名 / 陈旧过滤 / 小数口径 ─────────────


def test_hk_quotes_df_rename_and_freshness():
    now_ms = int(time.time() * 1000)
    records = [
        {**_hk_row(), "last_price": 450.0, "timestamp": now_ms},
        {**_hk_row(symbol="00005.HK", name="汇丰控股"), "last_price": 70.0,
         "timestamp": now_ms - 86_400_000},  # 昨日停牌快照 → 过滤
        {**_hk_row(symbol="HSI", name="恒生指数"), "last_price": 26000.0, "timestamp": None},
    ]
    records = [{k: v for k, v in r.items() if k != "close"} for r in records]
    df = qs.QuoteService._hk_quotes_df(records)
    assert set(df["symbol"].to_list()) == {"00700.HK", "HSI"}  # 缺时间戳的保留
    assert "close" in df.columns and "last_price" not in df.columns
    assert df.filter(pl.col("symbol") == "00700.HK")["close"][0] == 450.0
    assert df.filter(pl.col("symbol") == "00700.HK")["change_pct"][0] == 0.02
    assert qs.QuoteService._hk_quotes_df([]).is_empty()


# ── HK 闸门: 时段 (半日市感知) + 探针 fail-closed ─────────


@pytest.fixture
def hk_half_day():
    register_half_days(Market.HK, [date(2026, 12, 24)])
    yield
    clear_half_days()


@pytest.mark.parametrize("now,verdict,expected", [
    (datetime(2026, 12, 22, 10, 0, tzinfo=CN_TZ), True, True),    # 全日市上午盘
    (datetime(2026, 12, 22, 12, 30, tzinfo=CN_TZ), True, False),  # 午休 12:00-13:00
    (datetime(2026, 12, 22, 15, 30, tzinfo=CN_TZ), True, True),   # HK 下午盘至 16:00 (CN 已收)
    (datetime(2026, 12, 22, 16, 1, tzinfo=CN_TZ), True, False),   # 16:00 收盘后
    (datetime(2026, 12, 24, 11, 0, tzinfo=CN_TZ), True, True),    # 半日市上午盘
    (datetime(2026, 12, 24, 12, 1, tzinfo=CN_TZ), True, False),   # 半日市 12:00 收市即停
    (datetime(2026, 12, 22, 10, 0, tzinfo=CN_TZ), None, False),   # 探针未知 → 拒 (fail-closed)
    (datetime(2026, 12, 22, 10, 0, tzinfo=CN_TZ), False, False),  # 探针判休市 → 拒
])
def test_hk_monitor_gate(monkeypatch, hk_half_day, now, verdict, expected):
    svc = qs.QuoteService.__new__(qs.QuoteService)
    real_session = in_continuous_session
    monkeypatch.setattr(qs, "in_continuous_session",
                        lambda *, market: real_session(now=now, market=market))
    monkeypatch.setattr(trading_day, "is_trading_day",
                        lambda now=None, *, market=None: verdict)
    assert svc._hk_monitor_gate() is expected


# ── 轮询入口: 零需求零开销 / 闸门拦截 / date 共享去重 ─────


def _svc_with_engine(engine) -> qs.QuoteService:
    svc = qs.QuoteService.__new__(qs.QuoteService)
    svc._app_state = SimpleNamespace(monitor_engine=engine)
    svc._evaluate_lock = threading.Lock()
    svc._hk_quote_cache = {}
    svc._hk_quote_fetched_at = 0.0
    svc._hk_index_client = None
    return svc


def test_poll_hk_zero_demand_skips_gate():
    engine = MonitorRuleEngine()
    engine.set_rules([_rule("cn", symbols=["600519.SH"])])
    svc = _svc_with_engine(engine)

    def _gate_spy():
        raise AssertionError("无 HK 规则不得调用闸门")

    svc._hk_monitor_gate = _gate_spy
    svc._poll_hk_monitors()  # 无 HK 标的且无 date 规则 → 直接返回


def test_poll_hk_gate_closed_no_fetch(monkeypatch):
    engine = MonitorRuleEngine()
    engine.set_rules([_rule("hk", symbols=["00700.HK"])])
    svc = _svc_with_engine(engine)
    monkeypatch.setattr(svc, "_hk_monitor_gate", lambda: False)
    called = []
    monkeypatch.setattr(svc, "_fetch_hk_monitor_quotes",
                        lambda *a: called.append(a))
    svc._poll_hk_monitors()
    assert called == []


def test_poll_hk_date_rule_evaluated_without_quote_fetch(monkeypatch):
    today = date.today().isoformat()
    engine = MonitorRuleEngine()
    engine.set_rules([
        _rule("hk_date", type="date", symbols=["00700.HK"],
              remind_date=today, message="港股日期提醒"),
    ])
    svc = _svc_with_engine(engine)
    monkeypatch.setattr(svc, "_hk_monitor_gate", lambda: True)
    fetched = []
    monkeypatch.setattr(svc, "_fetch_hk_monitor_quotes", lambda *a: fetched.append(a))
    captured = []
    monkeypatch.setattr(svc, "_dispatch_rule_events",
                        lambda events, eng: captured.extend(events))
    svc._poll_hk_monitors()
    assert fetched == []  # date 规则无行情需求
    assert len(captured) == 1
    assert captured[0]["source"] == "date"
    assert captured[0]["message"] == "港股日期提醒 · 今日到期"


# ── 拉取评估轮: 个股+指数 / 源失败降级 / last-good 缓存 ───


def _stock_records():
    return [{k: v for k, v in {**_hk_row(), "last_price": 450.0,
                               "timestamp": int(time.time() * 1000)}.items() if k != "close"}]


def _index_records():
    return [{k: v for k, v in {
        **_hk_row(symbol="HSI", name="恒生指数", close=26000.0),
        "last_price": 26000.0, "timestamp": int(time.time() * 1000),
    }.items() if k != "close"}]


def _patch_hk_sources(monkeypatch, stock_fn, index_fn):
    monkeypatch.setattr("app.plugins.tencent.client.get_client", lambda: object())
    monkeypatch.setattr("app.plugins.tencent.hk_spot.fetch_hk_spot", stock_fn)
    monkeypatch.setattr("app.plugins.sina.client.SinaClient", lambda: object())
    monkeypatch.setattr("app.plugins.sina.hk_index.fetch_hk_index_spot", index_fn)


def test_fetch_hk_monitor_quotes_evaluates_stock_and_index(monkeypatch):
    engine = MonitorRuleEngine()
    engine.set_rules([
        _rule("hk", symbols=["00700.HK"],
              conditions=[{"field": "close", "op": ">=", "value": 400}]),
        _rule("hsi", asset_type="index", symbols=["HSI"],
              conditions=[{"field": "change_pct", "op": ">=", "value": 0.01}]),
    ])
    svc = _svc_with_engine(engine)
    _patch_hk_sources(monkeypatch,
                      lambda client, symbols, **kw: _stock_records(),
                      lambda client, codes=None: _index_records())
    captured = []
    monkeypatch.setattr(svc, "_dispatch_rule_events",
                        lambda events, eng: captured.extend(events))
    svc._fetch_hk_monitor_quotes(["00700.HK"], ["HSI"], engine)
    assert {ev["symbol"] for ev in captured} == {"00700.HK", "HSI"}
    assert all(ev["market"] == "HK" and ev["quote_delay_minutes"] == 15 for ev in captured)
    assert set(svc._hk_quote_cache) == {"00700.HK", "HSI"}
    assert svc._hk_quote_fetched_at > 0


def test_fetch_hk_stock_source_failure_degrades_to_index(monkeypatch):
    engine = MonitorRuleEngine()
    engine.set_rules([
        _rule("hk", symbols=["00700.HK"],
              conditions=[{"field": "close", "op": ">=", "value": 400}]),
        _rule("hsi", asset_type="index", symbols=["HSI"],
              conditions=[{"field": "change_pct", "op": ">=", "value": 0.01}]),
    ])
    svc = _svc_with_engine(engine)

    def _boom(client, symbols, **kw):
        raise RuntimeError("tencent down")

    _patch_hk_sources(monkeypatch, _boom, lambda client, codes=None: _index_records())
    captured = []
    monkeypatch.setattr(svc, "_dispatch_rule_events",
                        lambda events, eng: captured.extend(events))
    svc._fetch_hk_monitor_quotes(["00700.HK"], ["HSI"], engine)
    # 个股源失败: 不用陈旧价告警, 指数照常评估。
    assert [ev["symbol"] for ev in captured] == ["HSI"]
    assert set(svc._hk_quote_cache) == {"HSI"}


# ── CN 指数拉取集合: 剔除 HK 指数 ─────────────────────────


def test_collect_monitor_index_symbols_excludes_hk():
    engine = MonitorRuleEngine()
    engine.set_rules([
        _rule("cn_idx", asset_type="index", symbols=["000001.SH"]),
        _rule("hk_idx", asset_type="index", symbols=["HSI", "HSCEI"]),
    ])
    svc = qs.QuoteService.__new__(qs.QuoteService)
    svc._app_state = SimpleNamespace(monitor_engine=engine)
    assert svc._collect_monitor_index_symbols() == {"000001.SH"}


# ── 告警统一出口: SSE 透传 market/quote_delay_minutes ─────


def _event(**kw) -> dict:
    base = {
        "source": "price", "type": "price", "rule_id": "r1", "symbol": "00700.HK",
        "name": "腾讯控股", "message": "m", "price": 450.0, "change_pct": 0.02,
        "signals": [], "severity": "info", "conditions": [], "logic": "and",
        "triggered_at": int(time.time() * 1000),
    }
    base.update(kw)
    return base


def test_dispatch_rule_events_sse_market_keys(monkeypatch, tmp_path):
    svc = qs.QuoteService.__new__(qs.QuoteService)
    svc._app_state = SimpleNamespace(
        repo=SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path)))
    monkeypatch.setattr(svc, "_format_extension_notifications", lambda events: events)
    monkeypatch.setattr(svc, "_enrich_alerts_ext", lambda alerts: None)
    monkeypatch.setattr(svc, "_maybe_send_system_notifications", lambda alerts: None)
    monkeypatch.setattr(svc, "_maybe_send_webhook", lambda evs, eng: None)
    monkeypatch.setattr("app.services.alert_store.append_many",
                        lambda data_dir, events: None)
    broadcast = []
    monkeypatch.setattr(svc, "_broadcast_alerts", lambda alerts: broadcast.extend(alerts))

    svc._dispatch_rule_events([_event(market="HK", quote_delay_minutes=15)], None)
    assert broadcast[0]["market"] == "HK"
    assert broadcast[0]["quote_delay_minutes"] == 15

    broadcast.clear()
    svc._dispatch_rule_events([_event(symbol="600519.SH", name="贵州茅台")], None)
    assert "market" not in broadcast[0]
    assert "quote_delay_minutes" not in broadcast[0]

    broadcast.clear()
    svc._dispatch_rule_events([], None)
    assert broadcast == []


# ── 推送正文延时标注 (hk4) ──────────────────────────────


def test_body_with_quote_hk_delay_annotation():
    delay = rules_for(Market.HK).quote_delay_minutes
    ev = {"price": 450.0, "change_pct": 0.02,
          "market": "HK", "quote_delay_minutes": delay}
    body = qs._body_with_quote("00700.HK 腾讯控股 上穿 400", ev)
    assert f"延时{delay}分钟" in body
    # 幂等: 已带延时标注不重复追加
    assert qs._body_with_quote(body, ev) == body


def test_body_with_quote_cn_schema_unchanged():
    ev = {"price": 1800.0, "change_pct": 0.01}
    body = qs._body_with_quote("600519.SH 贵州茅台 上穿 1700", ev)
    assert "延时" not in body
    assert body != "600519.SH 贵州茅台 上穿 1700"  # 引语仍按原逻辑追加


def test_body_with_quote_no_quote_no_delay():
    # 日期提醒无行情: 即使带 delay 键也不补延时文案 (延时描述的是行情时效)
    ev = {"price": None, "change_pct": None, "quote_delay_minutes": 15}
    assert qs._body_with_quote("日期提醒 · 今日到期", ev) == "日期提醒 · 今日到期"
