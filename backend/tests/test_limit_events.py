"""涨停事件时间线验收测试 (A股优化清单第 6 项)。

覆盖:
- derive_limit_events 纯函数: 封→开→回封序列 / 未封不出行 / 尾盘开板 /
  down 方向对称 / 空分钟降级 / 乱序输入按时间排序
- build_limit_events: 候选过滤 (涨停+炸板 / 跌停+翘板)、分钟缺失降级、
  按最近事件排序、limit 截断、30s 缓存
- ladder 封单监控边沿触发: 首轮命中触发 / 持续命中不重复 (即使 cooldown 过期) /
  恢复后再跌破再触发 / cooldown 仍约束 / null 封单重置状态 / 跨日状态失效
"""

from __future__ import annotations

from datetime import date, datetime

import polars as pl
import pytest

from app.market_time import CN_TZ
from app.services import limit_events
from app.services.limit_events import build_limit_events, derive_limit_events
from app.strategy.monitor import MonitorRuleEngine


@pytest.fixture(autouse=True)
def _clear_cache():
    limit_events._cache.clear()
    yield
    limit_events._cache.clear()


def _minutes(symbol: str, seq: list[tuple[str, float]]) -> pl.DataFrame:
    """seq: [("09:31", close), ...] → 单标的分钟K (naive 北京墙钟)。"""
    return pl.DataFrame({
        "symbol": [symbol] * len(seq),
        "datetime": [datetime(2026, 8, 28, int(t[:2]), int(t[3:])) for t, _ in seq],
        "close": [c for _, c in seq],
    })


# ── derive_limit_events 纯函数 ────────────────────────────

def test_seal_open_reseal_sequence():
    df = _minutes("A1", [("09:31", 10.0), ("09:32", 10.0), ("09:33", 9.9), ("09:34", 10.0)])
    out = derive_limit_events(df, {"A1": 10.0})
    a = out["A1"]
    assert a["first_seal_time"] == "09:31"
    assert a["open_count"] == 1
    assert a["reseal_count"] == 1
    assert a["sealed_minutes"] == 3
    assert a["currently_sealed"] is True
    assert a["events"] == [
        {"time": "09:31", "type": "seal"},
        {"time": "09:33", "type": "open"},
        {"time": "09:34", "type": "reseal"},
    ]
    assert a["last_event"] == {"time": "09:34", "type": "reseal"}


def test_never_sealed_excluded():
    df = _minutes("A1", [("09:31", 9.8), ("09:32", 9.9)])
    assert derive_limit_events(df, {"A1": 10.0}) == {}


def test_late_open_not_sealed_now():
    df = _minutes("A1", [("09:31", 10.0), ("09:32", 10.0), ("14:55", 9.9)])
    a = derive_limit_events(df, {"A1": 10.0})["A1"]
    assert a["currently_sealed"] is False
    assert a["open_count"] == 1 and a["reseal_count"] == 0
    assert a["last_event"] == {"time": "14:55", "type": "open"}


def test_down_direction_symmetric():
    df = _minutes("B1", [("09:31", 9.0), ("09:32", 9.1), ("09:33", 9.0)])
    b = derive_limit_events(df, {"B1": 9.0}, direction="down")["B1"]
    assert b["first_seal_time"] == "09:31"
    assert b["open_count"] == 1 and b["reseal_count"] == 1
    assert b["currently_sealed"] is True


def test_empty_and_unsorted():
    assert derive_limit_events(pl.DataFrame(), {"A1": 10.0}) == {}
    df = _minutes("A1", [("09:33", 9.9), ("09:31", 10.0), ("09:32", 10.0)])
    a = derive_limit_events(df, {"A1": 10.0})["A1"]
    assert a["first_seal_time"] == "09:31"
    assert a["last_event"] == {"time": "09:33", "type": "open"}


# ── build_limit_events (stub repo) ────────────────────────

class _FakeRepo:
    def __init__(self, enriched: pl.DataFrame, minute: pl.DataFrame):
        self._enriched = enriched
        self._minute = minute
        self.minute_calls: list[list[str]] = []

    def get_enriched_latest(self):
        return self._enriched, date(2026, 8, 28)

    def get_minute_batch(self, symbols, trade_date, asset_type="stock"):
        self.minute_calls.append(list(symbols))
        return self._minute


def _enriched(rows: list[dict]) -> pl.DataFrame:
    cols = ["symbol", "name", "close", "change_pct", "limit_up_price", "limit_down_price",
            "signal_limit_up", "signal_broken_limit_up", "signal_limit_down",
            "signal_limit_down_recovery"]
    base = {c: [] for c in cols}
    for r in rows:
        for c in cols:
            base[c].append(r.get(c))
    return pl.DataFrame(base)


def test_build_up_candidates_sort_and_events():
    enriched = _enriched([
        {"symbol": "A1", "name": "甲", "close": 10.0, "change_pct": 0.1,
         "limit_up_price": 10.0, "signal_limit_up": True},
        {"symbol": "B1", "name": "乙", "close": 4.9, "change_pct": 0.02,
         "limit_up_price": 5.0, "signal_broken_limit_up": True},
        {"symbol": "C1", "name": "丙", "close": 8.0, "change_pct": 0.01,
         "limit_up_price": 8.8},  # 无信号 → 不候选
    ])
    minute = pl.concat([
        _minutes("A1", [("09:31", 10.0), ("09:32", 10.0)]),
        _minutes("B1", [("09:40", 5.0), ("10:02", 4.9)]),
    ])
    repo = _FakeRepo(enriched, minute)
    out = build_limit_events(repo)
    assert out["cache_date"] == "2026-08-28"
    assert out["minute_available"] is True
    assert sorted(repo.minute_calls[0]) == ["A1", "B1"]
    # B1 最近事件 10:02 晚于 A1 09:31 → 排前
    assert [r["symbol"] for r in out["rows"]] == ["B1", "A1"]
    b1 = out["rows"][0]
    assert b1["name"] == "乙" and b1["open_count"] == 1
    assert b1["currently_sealed"] is False
    # events 扁平降序
    assert [(e["symbol"], e["time"], e["type"]) for e in out["events"]] == [
        ("B1", "10:02", "open"), ("B1", "09:40", "seal"), ("A1", "09:31", "seal"),
    ]


def test_build_limit_truncates_rows_and_events():
    enriched = _enriched([
        {"symbol": f"S{i}", "limit_up_price": 10.0, "signal_limit_up": True} for i in range(5)
    ])
    minute = pl.concat([
        _minutes(f"S{i}", [("09:31", 10.0), ("09:32", 9.9)]) for i in range(5)
    ])
    out = build_limit_events(_FakeRepo(enriched, minute), limit=2)
    assert len(out["rows"]) == 2
    assert len(out["events"]) == 2


def test_build_minute_missing_degrades():
    enriched = _enriched([
        {"symbol": "A1", "limit_up_price": 10.0, "signal_limit_up": True},
    ])
    out = build_limit_events(_FakeRepo(enriched, pl.DataFrame()))
    assert out["rows"] == [] and out["events"] == []
    assert out["minute_available"] is False


def test_build_down_direction():
    enriched = _enriched([
        {"symbol": "B1", "name": "乙", "close": 9.0, "limit_down_price": 9.0,
         "signal_limit_down": True},
        {"symbol": "A1", "limit_up_price": 10.0, "signal_limit_up": True},  # up 信号不参与 down
    ])
    minute = _minutes("B1", [("09:31", 9.0), ("09:32", 9.1), ("09:33", 9.0)])
    out = build_limit_events(_FakeRepo(enriched, minute), direction="down")
    assert [r["symbol"] for r in out["rows"]] == ["B1"]
    assert out["rows"][0]["reseal_count"] == 1


def test_build_cache_hit():
    enriched = _enriched([
        {"symbol": "A1", "limit_up_price": 10.0, "signal_limit_up": True},
    ])
    repo = _FakeRepo(enriched, _minutes("A1", [("09:31", 10.0)]))
    build_limit_events(repo)
    build_limit_events(repo)
    assert len(repo.minute_calls) == 1  # 30s TTL 内第二次不再读分钟


# ── ladder 封单监控边沿触发 ───────────────────────────────

_T0 = datetime(2026, 8, 28, 9, 30, tzinfo=CN_TZ).timestamp()


def _ladder_rule(cooldown: int = 600) -> dict:
    return {"id": "r1", "name": "封单监控", "type": "ladder", "metric": "sealed_vol",
            "threshold": 1000, "direction": "up", "cooldown_seconds": cooldown}


def _sealed_df(sealed: dict[str, int | None]) -> pl.DataFrame:
    syms = list(sealed)
    return pl.DataFrame({
        "symbol": syms,
        "name": [f"股{s}" for s in syms],
        "close": [10.0] * len(syms),
        "change_pct": [0.1] * len(syms),
        "_sealed_vol": list(sealed.values()),
        # 生产注入 (quote_service._inject_sealed_vol) 恒带方向列; 评估入口缺列即降级
        "_sealed_direction": ["up"] * len(syms),
    }, schema_overrides={"_sealed_vol": pl.Int64})


def test_ladder_edge_first_hit_fires_then_silent():
    eng = MonitorRuleEngine()
    rule = _ladder_rule()
    df = _sealed_df({"A1": 500})
    ev = eng._evaluate_ladder(df, rule, _T0)
    assert len(ev) == 1
    assert ev[0]["type"] == "炸板预警" and ev[0]["symbol"] == "A1"
    # 持续命中: 即使 cooldown 已过期也不再重复告警 (边沿语义升级点)
    assert eng._evaluate_ladder(df, rule, _T0 + 601) == []
    assert eng._evaluate_ladder(df, rule, _T0 + 3600) == []


def test_ladder_edge_recovery_then_rehit():
    eng = MonitorRuleEngine()
    rule = _ladder_rule()
    assert len(eng._evaluate_ladder(_sealed_df({"A1": 500}), rule, _T0)) == 1
    # 封单回升 (脱离阈值) → 不触发, 状态复位
    assert eng._evaluate_ladder(_sealed_df({"A1": 5000}), rule, _T0 + 60) == []
    # 再次跌破且 cooldown 已过 → 再触发
    assert len(eng._evaluate_ladder(_sealed_df({"A1": 500}), rule, _T0 + 601)) == 1


def test_ladder_edge_still_respects_cooldown():
    eng = MonitorRuleEngine()
    rule = _ladder_rule(cooldown=600)
    assert len(eng._evaluate_ladder(_sealed_df({"A1": 500}), rule, _T0)) == 1
    assert eng._evaluate_ladder(_sealed_df({"A1": 5000}), rule, _T0 + 10) == []
    # 边沿跳变但仍在 cooldown 内 → 不触发
    assert eng._evaluate_ladder(_sealed_df({"A1": 500}), rule, _T0 + 20) == []


def test_ladder_null_sealed_resets_state():
    eng = MonitorRuleEngine()
    rule = _ladder_rule(cooldown=0)
    assert len(eng._evaluate_ladder(_sealed_df({"A1": 500}), rule, _T0)) == 1
    # 封单数据缺失 (null) → 状态置 False, 数据恢复后再命中可再触发
    assert eng._evaluate_ladder(_sealed_df({"A1": None}), rule, _T0 + 3) == []
    assert len(eng._evaluate_ladder(_sealed_df({"A1": 500}), rule, _T0 + 6)) == 1


def test_ladder_state_resets_across_days():
    eng = MonitorRuleEngine()
    rule = _ladder_rule(cooldown=0)
    df = _sealed_df({"A1": 500})
    assert len(eng._evaluate_ladder(df, rule, _T0)) == 1
    assert eng._evaluate_ladder(df, rule, _T0 + 60) == []
    # 次日同一条件视为新边沿
    assert len(eng._evaluate_ladder(df, rule, _T0 + 86400)) == 1


def test_ladder_no_sealed_column_degrades():
    eng = MonitorRuleEngine()
    df = pl.DataFrame({"symbol": ["A1"], "close": [10.0]})
    assert eng._evaluate_ladder(df, _ladder_rule(), _T0) == []