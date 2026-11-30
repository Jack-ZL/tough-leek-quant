"""港股监控规则市场闸门 (TYPES_BY_MARKET 注册表 + validate)。

钉死 fail-closed 语义:
  - 港股首版只放开 price/date, CN-only 类型一律拒;
  - 港股只支持 scope=symbols (无全市场扫描/分组/板块链路);
  - 条件字段限港股快照白名单 (指标/涨跌停/信号列没有数据源);
  - 港股指数限恒生指数系白名单, 换手率恒 0 拒;
  - 一条规则不得混市场;
  - A 股规则校验行为逐位不变 (零回归)。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.market import Market, rules_for
from app.strategy import monitor_rules
from app.strategy.monitor_rules import (
    CONDITION_FIELDS_BY_MARKET,
    HK_SNAPSHOT_FIELDS,
    RULE_TYPES,
    SCOPES_BY_MARKET,
    TYPES_BY_MARKET,
    rule_market,
    validate,
)


def _rule(**overrides) -> dict:
    base = {
        "id": "hk_test",
        "name": "港股测试",
        "type": "price",
        "scope": "symbols",
        "symbols": ["00700.HK"],
        "conditions": [{"field": "close", "op": ">=", "value": 400}],
        "logic": "and",
        "cooldown_seconds": 3600,
        "enabled": True,
    }
    base.update(overrides)
    return base


# ── 注册表 ──────────────────────────────────────────────


def test_registry_covers_every_market():
    assert set(TYPES_BY_MARKET) == set(Market)
    assert set(SCOPES_BY_MARKET) == set(Market)
    assert set(CONDITION_FIELDS_BY_MARKET) == set(Market)


def test_hk_types_are_price_and_date_only():
    assert TYPES_BY_MARKET[Market.HK] == {"price", "date"}
    assert TYPES_BY_MARKET[Market.CN] == frozenset(RULE_TYPES)


def test_hk_snapshot_fields_match_tencent_contract():
    """白名单 = hk_spot.py 实际产出字段 (volume=股 / amount=元HKD / change_pct 小数)。"""
    assert {
        "close", "open", "high", "low", "prev_close",
        "change_pct", "change_amount", "amplitude",
        "volume", "amount", "turnover_rate",
    } == HK_SNAPSHOT_FIELDS


# ── rule_market 归属 ────────────────────────────────────


def test_rule_market_stock():
    assert rule_market(_rule()) is Market.HK
    assert rule_market(_rule(symbols=["600519.SH"])) is Market.CN
    # 裸码兜底 CN (存量兼容, 规范化是插件层职责)
    assert rule_market(_rule(symbols=["00700"])) is Market.CN


def test_rule_market_index():
    assert rule_market(_rule(asset_type="index", symbols=["HSI"])) is Market.HK
    assert rule_market(_rule(asset_type="index", symbols=["000001.SH"])) is Market.CN


def test_rule_market_empty_symbols_is_cn():
    assert rule_market(_rule(symbols=[], scope="all")) is Market.CN
    assert rule_market({}) is Market.CN


# ── 港股类型闸门 ────────────────────────────────────────


@pytest.mark.parametrize("rtype", [
    "signal", "strategy", "market", "ladder", "sector", "abnormal", "volume_delta",
])
def test_hk_rejects_cn_only_types(rtype):
    with pytest.raises(ValueError, match="HK 市场监控仅支持类型"):
        validate(_rule(type=rtype))


def test_hk_accepts_price_and_date():
    validate(_rule())
    validate(_rule(
        type="date", conditions=[], remind_date="2026-12-24", lead_days=3,
    ))


# ── 港股作用域闸门 ──────────────────────────────────────


@pytest.mark.parametrize("scope", ["all", "watchlist_group"])
def test_hk_rejects_non_symbols_scope(scope):
    """带港股标的的规则不得走全市场/分组作用域 (市场归属由标的推出)。"""
    with pytest.raises(ValueError, match="仅支持作用域"):
        validate(_rule(scope=scope, symbols=["00700.HK"], group_id="g1"))


def test_hk_rejects_mixed_market_symbols():
    with pytest.raises(ValueError, match="混合"):
        validate(_rule(symbols=["00700.HK", "600519.SH"]))


def test_hk_rejects_mixed_market_indices():
    with pytest.raises(ValueError, match="混合"):
        validate(_rule(asset_type="index", symbols=["HSI", "000001.SH"]))


# ── 港股条件字段闸门 ────────────────────────────────────


@pytest.mark.parametrize("field", [
    "ma5", "rsi_14", "macd_dif", "limit_up_price", "consecutive_limit_ups",
    "vol_ratio_5d", "deviate_3d", "raw_close",
])
def test_hk_rejects_fields_without_snapshot_source(field):
    with pytest.raises(ValueError, match="无港股快照数据源"):
        validate(_rule(conditions=[{"field": field, "op": ">=", "value": 1}]))


def test_hk_rejects_signal_truth_condition():
    with pytest.raises(ValueError, match="不支持信号条件"):
        validate(_rule(conditions=[{"field": "signal_limit_up", "op": "truth"}]))


@pytest.mark.parametrize("field", sorted(HK_SNAPSHOT_FIELDS))
def test_hk_accepts_all_snapshot_fields(field):
    validate(_rule(conditions=[{"field": field, "op": ">=", "value": 1}]))


# ── 港股指数闸门 ────────────────────────────────────────


def test_hk_index_price_accepted():
    validate(_rule(
        asset_type="index", symbols=["HSI"],
        conditions=[{"field": "close", "op": ">=", "value": 25000}],
    ))


def test_index_outside_whitelist_rejected():
    with pytest.raises(ValueError, match="白名单"):
        validate(_rule(asset_type="index", symbols=["HSCIFAKE"]))


def test_hk_index_turnover_rate_rejected():
    """sina 指数映射 turnover_rate 恒 0 → 条件永不触发, 拒。"""
    with pytest.raises(ValueError, match="换手率"):
        validate(_rule(
            asset_type="index", symbols=["HSI"],
            conditions=[{"field": "turnover_rate", "op": ">", "value": 0}],
        ))


def test_hk_index_signal_type_rejected():
    with pytest.raises(ValueError):
        validate(_rule(
            asset_type="index", symbols=["HSI"], type="signal",
            conditions=[{"field": "rsi_14", "op": "<", "value": 30}],
        ))


# ── A 股零回归 ──────────────────────────────────────────


def test_cn_indicator_and_signal_conditions_still_pass():
    validate(_rule(
        symbols=["600519.SH"],
        conditions=[{"field": "rsi_14", "op": "<", "value": 30}],
    ))
    validate(_rule(
        symbols=["600519.SH"], type="signal",
        conditions=[{"field": "signal_volume_surge", "op": "truth"}],
    ))
    validate(_rule(
        symbols=[], scope="all", type="market",
        conditions=[{"field": "change_pct", "op": "<", "value": -0.05}],
    ))


def test_cn_index_signal_still_pass():
    """A 股指数 signal 规则 (本地指数库有指标列) 不受港股闸门影响。"""
    validate(_rule(
        asset_type="index", symbols=["000001.SH"], type="signal",
        conditions=[{"field": "rsi_14", "op": "<", "value": 30}],
    ))


def test_normalize_then_validate_hk_roundtrip():
    rule = monitor_rules.normalize(_rule())
    validate(rule)
    assert rule_market(rule) is Market.HK


# ── API options 市场过滤 (hk4) ──────────────────────────


def _fake_request(tmp_path):
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        repo=SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path)),
        sector_monitor_service=None,
        capabilities=None,
    )))


def test_options_default_cn_unchanged(tmp_path):
    from app.api.monitor_rules import get_options

    opts = get_options(_fake_request(tmp_path))
    # ladder 历来不在通用表单选项里 (连板梯队页专用入口), 过滤不改变这一点
    assert {t["key"] for t in opts["types"]} == RULE_TYPES - {"ladder"}
    assert {s["key"] for s in opts["scopes"]} == monitor_rules.SCOPES
    assert opts["builtin_signals"]
    assert opts["quote_delay_minutes"] == rules_for(Market.CN).quote_delay_minutes


def test_options_hk_filtered_by_registry(tmp_path):
    from app.api.monitor_rules import get_options

    opts = get_options(_fake_request(tmp_path), market="HK")
    assert {t["key"] for t in opts["types"]} == TYPES_BY_MARKET[Market.HK]
    assert {s["key"] for s in opts["scopes"]} == SCOPES_BY_MARKET[Market.HK]
    assert {f["key"] for f in opts["threshold_fields"]} == HK_SNAPSHOT_FIELDS
    # 港股无信号链路 → 信号选项置空, 前端不会渲染必然为空的条件行
    assert opts["builtin_signals"] == []
    assert opts["custom_signals"] == []
    delay = opts["quote_delay_minutes"]
    assert delay == rules_for(Market.HK).quote_delay_minutes
    assert delay > 0


def test_options_unknown_market_400(tmp_path):
    from fastapi import HTTPException

    from app.api.monitor_rules import get_options

    with pytest.raises(HTTPException) as ei:
        get_options(_fake_request(tmp_path), market="US")
    assert ei.value.status_code == 400


# ── 指数归属纠正: 港股指数白名单 (hk4) ──────────────────


class _CnOnlyRepo:
    """CN instruments 视角: 港股代码/恒指字母码都 resolve 成 stock。"""

    def resolve_asset_type(self, symbol):
        return "stock"


def test_reconcile_hk_index_whitelist():
    from app.api.monitor_rules import _reconcile_index_asset_type

    rule = {"asset_type": "stock", "scope": "symbols", "symbols": ["HSI"]}
    assert _reconcile_index_asset_type(rule, _CnOnlyRepo())["asset_type"] == "index"
    assert rule_market(rule) is Market.HK


def test_reconcile_hk_stock_and_mixed_untouched():
    from app.api.monitor_rules import _reconcile_index_asset_type

    rule = {"asset_type": "stock", "scope": "symbols", "symbols": ["00700.HK"]}
    assert _reconcile_index_asset_type(rule, _CnOnlyRepo())["asset_type"] == "stock"
    # 混合池 (恒指 + A 股指数) 不动, 与既有 reconcile 语义一致
    mixed = {"asset_type": "stock", "scope": "symbols", "symbols": ["HSI", "000001.SH"]}
    assert _reconcile_index_asset_type(mixed, _CnOnlyRepo())["asset_type"] == "stock"