"""模拟盘涨跌停口径须与回测/API 一致: ST 名称识别 (含 2026-07-06 改革) 与新股无涨跌幅窗口。"""

from datetime import date, datetime
from types import SimpleNamespace

import polars as pl

from app.market_time import CN_TZ
from app.strategy import paper

ST_SYM = "600001.SH"
NEW_SYM = "601999.SH"
PRE_REFORM = date(2026, 6, 30)   # 主板 ST ±5% 的最后阶段
POST_REFORM = date(2026, 7, 6)  # 当日起主板 ST 恢复 ±10%


def _clock(monkeypatch, now):
    clock = SimpleNamespace(now=now)
    monkeypatch.setattr(paper, "cn_now", lambda: clock.now)
    monkeypatch.setattr(paper, "cn_today", lambda: clock.now.date())
    return clock


def _instruments(root, df):
    d = root / "instruments"
    d.mkdir(parents=True, exist_ok=True)
    df.write_parquet(d / "instruments.parquet")


def _prev_close(root, symbol, day, close):
    part = root / "kline_daily" / f"date={day}"
    part.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": [symbol], "date": [day], "open": [close], "high": [close],
        "low": [close], "close": [close], "volume": [1000.0], "amount": [1e6],
    }).write_parquet(part / "part.parquet")


def _buy(root, clock, symbol, price):
    order, err = paper.create_order(root, symbol, "buy", qty=100, ref_price=price)
    assert err is None and order is not None
    ms = int(clock.now.timestamp() * 1000)
    events = paper.evaluate_intraday(root, {symbol: price}, quote_times={symbol: ms})
    return events


# ── 纯函数: ST / 改革日 / 板块 ──────────────────────────
def test_limit_pct_st_follows_reform_date(tmp_path):
    _instruments(tmp_path, pl.DataFrame({
        "symbol": [ST_SYM, "300001.SZ"],
        "name": ["*ST测试", "ST创业"],
        "listing_date": ["2010-01-01", "2010-01-01"],
    }))
    assert paper.limit_pct(ST_SYM, "stock", day=PRE_REFORM, data_dir=tmp_path) == 0.05
    assert paper.limit_pct(ST_SYM, "stock", day=POST_REFORM, data_dir=tmp_path) == 0.10
    # 创业板/科创板 ST 仍 ±20%
    assert paper.limit_pct("300001.SZ", "stock", day=PRE_REFORM, data_dir=tmp_path) == 0.20
    assert paper.limit_prices(10.0, ST_SYM, "stock", day=PRE_REFORM, data_dir=tmp_path) == (10.5, 9.5)


def test_limit_pct_without_name_data_unchanged(tmp_path):
    # 无 instruments 文件: 维持板块默认幅度
    assert paper.limit_pct(ST_SYM, "stock", day=PRE_REFORM, data_dir=tmp_path) == 0.10
    # 有文件但缺 name 列: 同样降级为板块默认
    _instruments(tmp_path, pl.DataFrame({"symbol": [ST_SYM], "listing_date": ["2010-01-01"]}))
    assert paper.limit_pct(ST_SYM, "stock", day=PRE_REFORM, data_dir=tmp_path) == 0.10


# ── 撮合: ST 涨停拒单 / 新股窗口放行 ────────────────────
def test_st_buy_at_5pct_limit_rejected(tmp_path, monkeypatch):
    clock = _clock(monkeypatch, datetime(2026, 6, 30, 10, 0, tzinfo=CN_TZ))
    paper.create_account(tmp_path, 100_000, slippage_bps=0)
    _instruments(tmp_path, pl.DataFrame({
        "symbol": [ST_SYM], "name": ["*ST测试"], "listing_date": ["2010-01-01"],
    }))
    _prev_close(tmp_path, ST_SYM, date(2026, 6, 29), 10.0)
    # +5% 即涨停, 买单拒单留痕
    assert _buy(tmp_path, clock, ST_SYM, 10.5) == []
    order = paper.load_orders(tmp_path)[0]
    assert order["status"] == "expired" and "涨停" in order["reason"]
    # 涨停价之下正常成交
    assert len(_buy(tmp_path, clock, ST_SYM, 10.4)) == 1
    assert paper.load_fills(tmp_path)[-1]["price"] == 10.4


def test_new_listing_window_allows_big_move(tmp_path, monkeypatch):
    clock = _clock(monkeypatch, datetime(2026, 6, 30, 10, 0, tzinfo=CN_TZ))
    paper.create_account(tmp_path, 100_000, slippage_bps=0)
    _instruments(tmp_path, pl.DataFrame({
        "symbol": [NEW_SYM], "name": ["新票"], "listing_date": ["2026-06-29"],
    }))
    _prev_close(tmp_path, NEW_SYM, date(2026, 6, 29), 10.0)
    # 上市次日仍在无涨跌幅窗口内, +15% 可成交
    assert len(_buy(tmp_path, clock, NEW_SYM, 11.5)) == 1
    assert paper.load_fills(tmp_path)[-1]["price"] == 11.5


def test_outside_window_limit_still_applies(tmp_path, monkeypatch):
    clock = _clock(monkeypatch, datetime(2026, 6, 30, 10, 0, tzinfo=CN_TZ))
    paper.create_account(tmp_path, 100_000, slippage_bps=0)
    _instruments(tmp_path, pl.DataFrame({
        "symbol": [NEW_SYM], "name": ["老票"], "listing_date": ["2026-06-01"],
    }))
    _prev_close(tmp_path, NEW_SYM, date(2026, 6, 29), 10.0)
    # 上市已经 29 个日历天 (超出保守边际), +15% 超过 ±10% 拒单
    assert _buy(tmp_path, clock, NEW_SYM, 11.5) == []
    assert paper.load_orders(tmp_path)[0]["status"] == "expired"


def test_no_instruments_file_keeps_old_behavior(tmp_path, monkeypatch):
    clock = _clock(monkeypatch, datetime(2026, 6, 30, 10, 0, tzinfo=CN_TZ))
    paper.create_account(tmp_path, 100_000, slippage_bps=0)
    _prev_close(tmp_path, ST_SYM, date(2026, 6, 29), 10.0)
    assert _buy(tmp_path, clock, ST_SYM, 11.0) == []
    assert paper.load_orders(tmp_path)[0]["status"] == "expired"
    assert len(_buy(tmp_path, clock, ST_SYM, 10.9)) == 1
