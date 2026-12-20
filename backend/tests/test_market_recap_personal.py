"""复盘个人化板块: screener 当日命中摘要 + 自选股当日表现 (构建/降级/提示词与流集成)。

screener 侧走真实 strategy_cache.write_cache/read_cache (tmp_path 落盘),
验证「曾命中并集 vs 当前命中」双口径; watchlist 侧 monkeypatch list_symbols +
SimpleNamespace 假 repo (镜像 api/watchlist.py 的资产拆分与行去重口径)。
"""
from __future__ import annotations

import datetime as dt
import json
from types import SimpleNamespace

import polars as pl

from app.services import market_recap, strategy_cache
from app.services import watchlist as watchlist_svc

AS_OF = "2026-12-18"


def _row(symbol: str, name: str, chg: float | None) -> dict:
    return {"symbol": symbol, "name": name, "change_pct": chg}


def _write_strategy_file(tmp_path, sid: str, name: str) -> None:
    p = tmp_path / "strategies" / "custom" / f"{sid}.py"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f'META = {{"name": "{name}", "description": "测试"}}\n', encoding="utf-8")


# ───────────────────────── screener 命中摘要 ─────────────────────────

def test_screener_context_ever_vs_current(tmp_path):
    _write_strategy_file(tmp_path, "alpha", "阿尔法策略")
    rows6 = [_row(f"00000{i}", f"名称{'一二三四五六'[i - 1]}", 0.07 - i * 0.01)
             for i in range(1, 7)]
    strategy_cache.write_cache(tmp_path, AS_OF, {"alpha": {"total": 6, "as_of": AS_OF, "rows": rows6}})
    # 同日二次写入: 当前命中收窄到 2 只, 曾命中并集保持 6 只
    strategy_cache.write_cache(tmp_path, AS_OF, {"alpha": {"total": 2, "as_of": AS_OF, "rows": rows6[:2]}})

    ctx = market_recap._build_screener_context(tmp_path, AS_OF)
    assert "阿尔法策略" in ctx
    assert "曾命中 6" in ctx
    assert "当前 2" in ctx
    assert f"数据日期: {AS_OF}" in ctx
    # 例子按涨跌幅降序取前 5, 第 6 名不出现
    assert "名称一(000001) +6.00%" in ctx
    assert "名称五(000005) +2.00%" in ctx
    assert "名称六" not in ctx
    assert "不构成买卖建议" in ctx


def test_screener_context_top8_strategies(tmp_path):
    results = {
        f"st{i}": {"total": 1, "as_of": AS_OF, "rows": [_row(f"00000{i}", f"股{i}", 0.01)]}
        for i in range(1, 10)
    }
    strategy_cache.write_cache(tmp_path, AS_OF, results)
    ctx = market_recap._build_screener_context(tmp_path, AS_OF)
    assert "st1" in ctx  # 无策略文件 → 名称回退 sid
    assert "st8" in ctx
    assert "st9" not in ctx  # 截断到前 8 (token 预算)


def test_screener_context_as_of_mismatch(tmp_path):
    strategy_cache.write_cache(tmp_path, "2026-12-17",
                               {"alpha": {"total": 1, "as_of": "2026-12-17",
                                          "rows": [_row("000001", "名称一", 0.01)]}})
    assert market_recap._build_screener_context(tmp_path, AS_OF) == ""


def test_screener_context_no_cache(tmp_path):
    assert market_recap._build_screener_context(tmp_path, AS_OF) == ""


def test_screener_context_read_failure_soft(tmp_path, monkeypatch):
    def _boom(_data_dir):
        raise RuntimeError("disk error")

    monkeypatch.setattr(strategy_cache, "read_cache", _boom)
    assert market_recap._build_screener_context(tmp_path, AS_OF) == ""


def test_screener_context_empty_ever_rows(tmp_path):
    strategy_cache.write_cache(tmp_path, AS_OF, {"alpha": {"total": 0, "as_of": AS_OF, "rows": []}})
    assert market_recap._build_screener_context(tmp_path, AS_OF) == ""


# ───────────────────────── 自选股表现 ─────────────────────────

def _quote_frame(rows: list[dict], with_limit: bool = False) -> pl.DataFrame:
    data = {
        "symbol": [r["symbol"] for r in rows],
        "date": [dt.date.fromisoformat(AS_OF)] * len(rows),
        "change_pct": [r["change_pct"] for r in rows],
    }
    if "quote_ts" in rows[0]:
        data["quote_ts"] = [r.get("quote_ts") for r in rows]
    if with_limit:
        data["raw_close"] = [r.get("raw_close") for r in rows]
        data["limit_up_price"] = [r.get("limit_up_price") for r in rows]
    schema = {"symbol": pl.Utf8, "date": pl.Date, "change_pct": pl.Float64}
    if "quote_ts" in data:
        schema["quote_ts"] = pl.Utf8
    if with_limit:
        schema["raw_close"] = pl.Float64
        schema["limit_up_price"] = pl.Float64
    return pl.DataFrame(data, schema=schema)


def _fake_repo(stock=None, etf=None, index=None, hk=None, names=None, hk_names=None):
    empty = (pl.DataFrame(), None)
    return SimpleNamespace(
        get_etf_symbol_set=lambda: {"510300"},
        get_index_symbol_set=lambda: set(),
        get_enriched_latest=lambda: stock or empty,
        get_enriched_latest_asset=lambda asset: (etf if asset == "etf" else index) or empty,
        get_hk_enriched_latest=lambda symbols=None, **kw: hk or empty,
        get_name_map=lambda symbols=None: names or {},
        get_hk_instruments=lambda: pl.DataFrame(
            {"symbol": list((hk_names or {}).keys()), "name": list((hk_names or {}).values())},
            schema={"symbol": pl.Utf8, "name": pl.Utf8},
        ),
    )


def _patch_watchlist(monkeypatch, symbols: list[str]):
    monkeypatch.setattr(watchlist_svc, "list_symbols",
                        lambda: [{"symbol": s} for s in symbols])


def _full_watchlist_setup(monkeypatch, hk_date_ok=True):
    stock_rows = [
        {"symbol": "000001", "change_pct": 0.03, "raw_close": 11.0, "limit_up_price": 11.0},
        {"symbol": "000002", "change_pct": 0.01, "raw_close": 10.0, "limit_up_price": 11.0},
        {"symbol": "000003", "change_pct": -0.02, "raw_close": 9.0, "limit_up_price": 11.0},
        {"symbol": "000004", "change_pct": 0.0, "raw_close": 10.0, "limit_up_price": 11.0},
    ]
    stock = (_quote_frame(stock_rows, with_limit=True), dt.date.fromisoformat(AS_OF))
    etf = (_quote_frame([{"symbol": "510300", "change_pct": 0.005}]), dt.date.fromisoformat(AS_OF))
    hk_df = _quote_frame([{"symbol": "00700.HK", "change_pct": 0.02}])
    if not hk_date_ok:
        hk_df = hk_df.with_columns(pl.lit(dt.date(2026, 12, 17)).alias("date"))
    hk = (hk_df, hk_df["date"][0])
    names = {"000001": "平安银行", "000002": "万科A", "000003": "股票三",
             "000004": "股票四", "510300": "沪深300ETF"}
    repo = _fake_repo(stock=stock, etf=etf, hk=hk, names=names, hk_names={"00700.HK": "腾讯控股"})
    _patch_watchlist(monkeypatch, ["000001", "000002", "000003", "000004", "510300", "00700.HK"])
    return repo


def test_watchlist_context_full(monkeypatch):
    repo = _full_watchlist_setup(monkeypatch)
    ctx = market_recap._build_watchlist_context(repo, AS_OF)
    assert f"数据日期: {AS_OF}" in ctx
    assert "覆盖 6 只" in ctx
    assert "上涨 4 / 下跌 1 / 平盘 1" in ctx
    assert "平均涨跌 +0.75%" in ctx
    assert "领涨前三: 平安银行(000001) +3.00%、腾讯控股(00700.HK) +2.00%、万科A(000002) +1.00%" in ctx
    assert "领跌: 股票三(000003) -2.00%" in ctx
    assert "涨停: 平安银行(000001)" in ctx
    assert "不构成买卖建议" in ctx


def test_watchlist_context_date_mismatch(monkeypatch):
    repo = _full_watchlist_setup(monkeypatch)
    assert market_recap._build_watchlist_context(repo, "2026-12-17") == ""


def test_watchlist_context_empty_watchlist(monkeypatch):
    _patch_watchlist(monkeypatch, [])
    assert market_recap._build_watchlist_context(_fake_repo(), AS_OF) == ""


def test_watchlist_context_none_change_pct_dropped(monkeypatch):
    rows = [
        {"symbol": "000001", "change_pct": 0.03, "raw_close": 11.0, "limit_up_price": 11.0},
        {"symbol": "000002", "change_pct": None, "raw_close": None, "limit_up_price": None},
    ]
    stock = (_quote_frame(rows, with_limit=True), dt.date.fromisoformat(AS_OF))
    repo = _fake_repo(stock=stock, names={"000001": "平安银行", "000002": "万科A"})
    _patch_watchlist(monkeypatch, ["000001", "000002"])
    ctx = market_recap._build_watchlist_context(repo, AS_OF)
    assert "覆盖 1 只" in ctx
    assert "万科A" not in ctx


def test_watchlist_context_hk_date_mismatch_only_hk_dropped(monkeypatch):
    repo = _full_watchlist_setup(monkeypatch, hk_date_ok=False)
    ctx = market_recap._build_watchlist_context(repo, AS_OF)
    assert "覆盖 5 只" in ctx
    assert "腾讯控股" not in ctx
    assert "平安银行" in ctx


def test_watchlist_context_dedup_latest_quote(monkeypatch):
    rows = [
        {"symbol": "000001", "change_pct": 0.01, "quote_ts": "09:30:00",
         "raw_close": 10.0, "limit_up_price": 11.0},
        {"symbol": "000001", "change_pct": 0.03, "quote_ts": "15:00:00",
         "raw_close": 11.0, "limit_up_price": 11.0},
    ]
    stock = (_quote_frame(rows, with_limit=True), dt.date.fromisoformat(AS_OF))
    repo = _fake_repo(stock=stock, names={"000001": "平安银行"})
    _patch_watchlist(monkeypatch, ["000001"])
    ctx = market_recap._build_watchlist_context(repo, AS_OF)
    assert "覆盖 1 只" in ctx
    assert "平安银行(000001) +3.00%" in ctx
    assert "涨停: 平安银行(000001)" in ctx


def test_watchlist_context_repo_failure_soft(monkeypatch):
    _patch_watchlist(monkeypatch, ["000001"])
    # SimpleNamespace 缺 repo 方法 → 异常吞掉, 不阻塞复盘
    assert market_recap._build_watchlist_context(SimpleNamespace(), AS_OF) == ""


# ───────────────────────── 用户提示词集成 ─────────────────────────

def test_user_prompt_personal_sections_only_with_context():
    overview = {"as_of": AS_OF}
    plain = market_recap._build_user_prompt(overview, [], "")
    assert "## 当日策略命中(个人化)" not in plain
    assert "## 自选股表现(个人化)" not in plain
    assert plain == market_recap._build_user_prompt(
        overview, [], "", screener_context="", watchlist_context="")

    prompt = market_recap._build_user_prompt(
        overview, [], "", screener_context="- 阿尔法策略: 今日曾命中 6 只",
        watchlist_context="(覆盖 6 只)")
    assert "## 当日策略命中(个人化)" in prompt
    assert "- 阿尔法策略: 今日曾命中 6 只" in prompt
    assert "## 自选股表现(个人化)" in prompt
    assert "(覆盖 6 只)" in prompt


def test_system_prompt_has_personal_section():
    assert "### 8. 🧭 个人化关注" in market_recap._SYSTEM_PROMPT
    assert "### 9. ⚠️ 风险提示" in market_recap._SYSTEM_PROMPT
    assert "### 8. ⚠️" not in market_recap._SYSTEM_PROMPT


# ───────────────────────── 流集成 (wiring + 审计) ─────────────────────────

async def test_stream_injects_personal_contexts(monkeypatch, tmp_path):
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
    monkeypatch.setattr(market_recap, "_build_hk_sentiment_context", lambda repo: "")
    monkeypatch.setattr(market_recap, "_build_screener_context",
                        lambda data_dir, as_of_str: "- 阿尔法策略: 今日曾命中 6 只(当前 2 只)")
    monkeypatch.setattr(market_recap, "_build_watchlist_context",
                        lambda repo, as_of_str: "(覆盖 6 只: 上涨 4 / 下跌 1 / 平盘 1)")

    captured: list[list[dict]] = []

    async def _fake_stream(messages, **kwargs):
        captured.append(messages)
        yield "正文"

    monkeypatch.setattr("app.services.ai_provider.stream_ai_text", _fake_stream)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    events = [e async for e in market_recap.recap_market_stream(repo)]
    assert "done" in [json.loads(e).get("type") for e in events]
    user_msg = captured[-1][1]["content"]
    assert "## 当日策略命中(个人化)" in user_msg
    assert "- 阿尔法策略: 今日曾命中 6 只(当前 2 只)" in user_msg
    assert "## 自选股表现(个人化)" in user_msg
    assert "(覆盖 6 只: 上涨 4 / 下跌 1 / 平盘 1)" in user_msg
