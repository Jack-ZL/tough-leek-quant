"""复盘提示词 港股情绪参考段 (VHSI/人气榜): 构建 / 独立降级 / 提示词与流集成。

VHSI 侧用真实 ``KlineRepository(DataStore(tmp_path))`` 走 DuckDB 视图路径
(项目惯例, 见 ``test_hk_volatility.py``): 读取口径就是视图查询, mock 掉等于没测。
人气榜是纯上游实时读, 单测**必须** monkeypatch 掉 ``hk_hot_rank`` 挡网络。
"""
from __future__ import annotations

import datetime as dt
import json
from types import SimpleNamespace

import polars as pl
import pytest

from app.services import hk_hot_rank as hhr
from app.services import market_recap
from app.services.fs_utils import atomic_write_parquet
from app.tickflow.repository import DataStore, KlineRepository


@pytest.fixture()
def repo(tmp_path):
    return KlineRepository(DataStore(tmp_path))


def _seed_vhsi(tmp_path, repo, closes: list[float]) -> None:
    """按**逐日分区**写 VHSI 日K (一天一个 date=YYYY-MM-DD/, hive 分区键会覆盖
    文件内同名 date 列, 全塞一个分区会让 ORDER BY date 退化成任意序 —— 见
    test_hk_volatility._seed_index_daily 的陷阱说明)。"""
    schema = {
        "symbol": pl.Utf8, "date": pl.Date, "open": pl.Float64,
        "high": pl.Float64, "low": pl.Float64, "close": pl.Float64,
        "volume": pl.Float64,
    }
    day = dt.date(2026, 1, 1)
    for c in closes:
        while day.weekday() >= 5:
            day += dt.timedelta(days=1)
        df = pl.DataFrame(
            {"symbol": ["VHSI"], "date": [day], "open": [c], "high": [c],
             "low": [c], "close": [c], "volume": [1000.0]},
            schema=schema,
        )
        out = tmp_path / "kline_hk_index_daily" / f"date={day.isoformat()}" / "part.parquet"
        out.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_parquet(df, out)
        day += dt.timedelta(days=1)
    repo.rebuild_views()


def _ramp(n: int, start: float = 18.0, step: float = 0.05) -> list[float]:
    """单调递增样本: 第 i 根分位排名恰为 i/n×100, 断言可精确到小数。"""
    return [start + i * step for i in range(n)]


def _rank_result(n: int = 12, market_all_count: int | None = 2811) -> hhr.HkHotRankResult:
    rows = [
        {"rank": i, "symbol": f"{700 + i:05d}.HK", "code": f"{700 + i:05d}",
         "name": None if i == 2 else f"标的{i}",
         "rank_change": 2 if i == 1 else 0, "his_rank_change": 0,
         "rank_percentile": None}
        for i in range(1, n + 1)
    ]
    items = pl.DataFrame(rows, schema=hhr._items_schema())
    return hhr.HkHotRankResult(
        items=items, count=n, market_all_count=market_all_count,
        calc_time="2026-12-04 15:00:00", names_synced=True, source=hhr.HK_HOT_RANK_SOURCE,
    )


# ───────────────────────── 块构建 ─────────────────────────

def test_context_full(repo, tmp_path, monkeypatch):
    # 130 根斜坡: 末根 24.45, 分位 129/130=99.23% → 恐慌; 倒数第二根 98.46% 同档
    # → streak=2; 前收 24.40 → +0.20%
    _seed_vhsi(tmp_path, repo, _ramp(130))
    monkeypatch.setattr(hhr, "hk_hot_rank", lambda **kw: _rank_result())
    ctx = market_recap._build_hk_sentiment_context(repo)
    assert "VHSI(恒指波指): 24.45(+0.20%)" in ctx
    assert "99.2% 分位 → 恐慌" in ctx
    assert "连续 2 天" in ctx
    assert "样本 130 个交易日" in ctx
    assert "人气榜前10" in ctx
    assert "全市场 2811 只参与排名" in ctx
    assert "快照时刻 2026-12-04 15:00:00" in ctx
    assert "1.标的1(00701.HK,名次+2)" in ctx
    assert "2.00702.HK(00702.HK)" in ctx  # 名称缺失回退代码
    assert "11.标的11" not in ctx  # 截断到前 10 (token 预算)
    assert "跨市场参照" in ctx


def test_context_empty_when_no_data(repo, monkeypatch):
    # 从未同步港股指数 + 人气榜上游失败 → 空串, 提示词整节不出现
    def _boom(**kw):
        raise RuntimeError("upstream down")

    monkeypatch.setattr(hhr, "hk_hot_rank", _boom)
    assert market_recap._build_hk_sentiment_context(repo) == ""


def test_vhsi_insufficient_skipped_but_rank_kept(repo, tmp_path, monkeypatch):
    # 样本 < 120 → VHSI fail closed 不注入档位; 人气榜段独立保留
    _seed_vhsi(tmp_path, repo, _ramp(10))
    monkeypatch.setattr(hhr, "hk_hot_rank", lambda **kw: _rank_result())
    ctx = market_recap._build_hk_sentiment_context(repo)
    assert "VHSI" not in ctx
    assert "人气榜前10" in ctx


def test_rank_failure_keeps_vhsi(repo, tmp_path, monkeypatch):
    _seed_vhsi(tmp_path, repo, _ramp(130))

    def _boom(**kw):
        raise RuntimeError("rate limited")

    monkeypatch.setattr(hhr, "hk_hot_rank", _boom)
    ctx = market_recap._build_hk_sentiment_context(repo)
    assert "VHSI" in ctx
    assert "人气榜" not in ctx


def test_rank_empty_items_skipped(repo, tmp_path, monkeypatch):
    _seed_vhsi(tmp_path, repo, _ramp(130))
    monkeypatch.setattr(hhr, "hk_hot_rank", lambda **kw: _rank_result(n=0))
    ctx = market_recap._build_hk_sentiment_context(repo)
    assert "VHSI" in ctx
    assert "人气榜" not in ctx


def test_rank_denominator_missing_no_fabrication(repo, monkeypatch):
    # 分母缺失 (fail closed 为 None) → 不拿 100 凑数, 段内不出现分母
    monkeypatch.setattr(hhr, "hk_hot_rank",
                        lambda **kw: _rank_result(n=3, market_all_count=None))
    ctx = market_recap._build_hk_sentiment_context(repo)
    assert "人气榜前3" in ctx
    assert "参与排名" not in ctx


# ───────────────────────── 用户提示词集成 ─────────────────────────

def test_user_prompt_section_only_with_context():
    overview = {"as_of": "2026-01-05"}
    prompt = market_recap._build_user_prompt(overview, [], "", hk_context="- VHSI: 24.45")
    assert "## 港股情绪参考" in prompt
    assert "- VHSI: 24.45" in prompt
    # 空串 = 旧行为: 整节不出现, 提示词与不传该参数完全一致
    plain = market_recap._build_user_prompt(overview, [], "")
    assert "## 港股情绪参考" not in plain
    assert plain == market_recap._build_user_prompt(overview, [], "", hk_context="")


# ───────────────────────── 流集成 (wiring + 审计) ─────────────────────────

async def test_stream_injects_hk_context(monkeypatch, tmp_path):
    overview = {
        "as_of": "2026-10-21",
        "indices": [],
        "emotion": {"score": 55, "label": "震荡"},
        "breadth": {"up": 100, "down": 80, "flat": 10},
        "amount": {"total": 1.5e12},
        "limit": {"limit_up": 50},
    }
    monkeypatch.setattr(market_recap, "build_market_overview", lambda *a, **k: overview)
    monkeypatch.setattr("app.services.dragon_tiger.build_recap_context", lambda data_dir: "")
    monkeypatch.setattr("app.services.auction_benchmark.build_recap_context", lambda data_dir: "")
    monkeypatch.setattr(market_recap, "_build_hk_sentiment_context",
                        lambda repo: "- VHSI(恒指波指): 24.45, 恐慌")

    captured: list[list[dict]] = []

    async def _fake_stream(messages, **kwargs):
        captured.append(messages)
        yield "正文"

    monkeypatch.setattr("app.services.ai_provider.stream_ai_text", _fake_stream)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    events = [e async for e in market_recap.recap_market_stream(repo)]
    assert "done" in [json.loads(e).get("type") for e in events]
    user_msg = captured[-1][1]["content"]
    assert "## 港股情绪参考" in user_msg
    assert "- VHSI(恒指波指): 24.45, 恐慌" in user_msg
