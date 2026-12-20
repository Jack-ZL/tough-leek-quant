"""A 股过户费 (万0.1, 买卖双边, ETF 免) 回归 — 模拟盘计费口径。

与策略回测 StrategyBacktestConfig.transfer_fee_pct 同默认值;
旧账户缺 transfer_fee_pct 键时按默认费率收取, 已有台账不重算。
"""
from __future__ import annotations

import pytest

from app.strategy import paper

SYM = "600519.SH"


# ── 纯函数口径 ──────────────────────────────────────────
def test_buy_sell_fee_includes_transfer_both_sides():
    # 最低佣金 5 + 过户费 100股 x 10元 x 万0.1 = 0.01
    assert paper.buy_fee(100, 10.0, 0.00025) == 5.01
    # 大额按比例: 25 + 10万 x 万0.1 = 26
    assert paper.buy_fee(10000, 10.0, 0.00025) == 26.0
    # 卖出: 25 佣金 + 100 印花税 + 1 过户费
    assert paper.sell_fee(10000, 10.0, 0.00025, 0.001) == 126.0
    assert paper.buy_fee(10000, 10.0, 0.001) == 101.0


def test_zero_transfer_fee_keeps_legacy_basis():
    assert paper.buy_fee(100, 10.0, 0.00025, transfer_fee_pct=0.0) == 5.0
    assert paper.buy_fee(10000, 10.0, 0.00025, transfer_fee_pct=0.0) == 25.0
    assert paper.sell_fee(10000, 10.0, 0.00025, 0.001, transfer_fee_pct=0.0) == 125.0


# ── 账户参数 ────────────────────────────────────────────
def test_account_default_and_settings_update(tmp_path):
    acc = paper.create_account(tmp_path, 100_000.0)
    assert acc["transfer_fee_pct"] == paper.DEFAULT_TRANSFER_FEE_PCT == 0.00001
    updated = paper.update_settings(tmp_path, transfer_fee_pct=0.00002)
    assert updated["transfer_fee_pct"] == 0.00002
    assert paper.get_account(tmp_path)["transfer_fee_pct"] == 0.00002


def test_settings_rejects_out_of_range_transfer_fee(tmp_path):
    paper.create_account(tmp_path, 100_000.0)
    with pytest.raises(ValueError, match="transfer_fee_pct"):
        paper.update_settings(tmp_path, transfer_fee_pct=0.002)


# ── 成交口径 ────────────────────────────────────────────
def test_stock_fill_charges_transfer_fee(tmp_path):
    paper.create_account(tmp_path, 100_000.0, slippage_bps=0)
    _, err = paper.create_order(tmp_path, SYM, "buy", qty=100, ref_price=10.0)
    assert err is None
    assert paper.evaluate_intraday(tmp_path, {SYM: 10.0})
    assert paper.load_fills(tmp_path)[-1]["fee"] == 5.01
    assert paper.get_account(tmp_path)["cash"] == pytest.approx(100_000 - 1_000 - 5.01)


def test_legacy_account_without_key_charges_default(tmp_path):
    acc = paper.create_account(tmp_path, 100_000.0, slippage_bps=0)
    acc.pop("transfer_fee_pct")
    paper.save_account(tmp_path, acc)
    _, err = paper.create_order(tmp_path, SYM, "buy", qty=100, ref_price=10.0)
    assert err is None
    assert paper.evaluate_intraday(tmp_path, {SYM: 10.0})
    assert paper.load_fills(tmp_path)[-1]["fee"] == 5.01


def test_etf_fill_exempt_from_transfer_fee(tmp_path):
    paper.create_account(tmp_path, 100_000.0, slippage_bps=0)
    _, err = paper.create_order(
        tmp_path, "510300.SH", "buy", qty=1000, order_type="market", asset_type="etf", ref_price=4.0,
    )
    assert err is None
    assert paper.evaluate_intraday(tmp_path, {"510300.SH": 4.0})
    # 佣金 max(5, 4000 x 万2.5 = 1) = 5; ETF 免过户费
    assert paper.load_fills(tmp_path)[-1]["fee"] == 5.0
