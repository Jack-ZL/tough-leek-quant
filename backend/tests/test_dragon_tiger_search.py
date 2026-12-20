"""龙虎榜插件化 + 本地检索测试 (不依赖真实网络)。

覆盖:
- _provider 按数据集契约选源: 非 fuyao 声明源可用 / fuyao 优先 /
  声明但无 dragon_tiger 方法跳过 / 全无 → None
- fuyao _DATASETS 与外部插件包 DATASETS 均声明 dragon_tiger
- ProviderRequestError (非 fuyao 源异常) 同样走 no_data / fallback_prev
- search_dragon_tiger: 关键词 (名称/代码, 大小写不敏感)、个股/席位维度、
  日期范围、all/org 合并 (org 字段优先 + boards 标记)、无缓存 no_cache
- GET /api/market-recap/dragon-tiger/search 参数校验 (400) 与成功响应
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.data_providers.base import ProviderRequestError
from app.services import dragon_tiger as dt


def _mk_days(data_dir: Path, *days: str) -> None:
    for d in days:
        (data_dir / "kline_daily" / f"date={d}").mkdir(parents=True, exist_ok=True)


@pytest.fixture()
def data_dir(tmp_path: Path) -> Path:
    _mk_days(tmp_path, "2026-08-26", "2026-08-27", "2026-08-28")
    return tmp_path


# ---- provider 选择 (数据集契约) ----

class _DTProvider:
    def __init__(self, name: str):
        self.name = name

    def dragon_tiger(self, board_type: str, date: str | None) -> dict:
        return {"trade_date": date, "stock_items": [], "hot_money_items": []}


def _patch_registry(monkeypatch, providers: dict, datasets: dict[str, set[str]]):
    from app.data_providers import custom

    monkeypatch.setattr(custom, "names", lambda: set(providers))
    monkeypatch.setattr(custom, "is_custom_provider", lambda n: n in providers)
    monkeypatch.setattr(custom, "get_provider", lambda n: providers[n])
    monkeypatch.setattr(
        custom, "provider_has_dataset", lambda n, ds: ds in datasets.get(n, set())
    )


def test_provider_selects_non_fuyao_declared_source(monkeypatch):
    alt = _DTProvider("alt")
    _patch_registry(monkeypatch, {"alt": alt}, {"alt": {"dragon_tiger"}})
    assert dt._provider() is alt


def test_provider_prefers_fuyao(monkeypatch):
    fuyao = _DTProvider("fuyao")
    alt = _DTProvider("alt")
    _patch_registry(
        monkeypatch,
        {"alt": alt, "fuyao": fuyao},
        {"alt": {"dragon_tiger"}, "fuyao": {"dragon_tiger"}},
    )
    assert dt._provider() is fuyao


def test_provider_skips_declared_without_method(monkeypatch):
    no_method = SimpleNamespace(name="aaa")  # 声明了数据集但没有 dragon_tiger 方法
    ok = _DTProvider("zzz")
    _patch_registry(
        monkeypatch,
        {"aaa": no_method, "zzz": ok},
        {"aaa": {"dragon_tiger"}, "zzz": {"dragon_tiger"}},
    )
    assert dt._provider() is ok


def test_provider_none_when_no_source_declares(monkeypatch):
    _patch_registry(monkeypatch, {"alt": _DTProvider("alt")}, {"alt": {"daily"}})
    assert dt._provider() is None
    _patch_registry(monkeypatch, {}, {})
    assert dt._provider() is None


def test_fuyao_datasets_declare_dragon_tiger():
    from app.plugins.fuyao.provider import _DATASETS, _FuyaoConfig

    assert "dragon_tiger" in _DATASETS
    assert "dragon_tiger" in _FuyaoConfig().datasets


def test_external_package_datasets_allow_dragon_tiger():
    from app.data_providers.custom.packages import DATASETS

    assert "dragon_tiger" in DATASETS


# ---- 非 fuyao 源异常 (ProviderRequestError) ----

class _ErrorProvider:
    def __init__(self, fail_dates: set[str]):
        self.fail_dates = fail_dates

    def dragon_tiger(self, board_type: str, date: str | None) -> dict:
        if date in self.fail_dates:
            raise ProviderRequestError(f"源请求失败: {date}")
        return {
            "trade_date": date,
            "stock_items": [{"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台"}],
            "hot_money_items": [],
        }


def test_provider_request_error_returns_no_data(data_dir, monkeypatch):
    provider = _ErrorProvider({"2026-08-28", "2026-08-27"})
    monkeypatch.setattr(dt, "_provider", lambda: provider)
    out = dt.get_dragon_tiger(data_dir, date(2026, 8, 28))
    assert out["state"] == "no_data"


def test_provider_request_error_falls_back_prev(data_dir, monkeypatch):
    provider = _ErrorProvider({"2026-08-28"})
    monkeypatch.setattr(dt, "_provider", lambda: provider)
    out = dt.get_dragon_tiger(data_dir, date(2026, 8, 28))
    assert out["state"] == "fallback_prev"
    assert out["trade_date"] == "2026-08-27"


# ---- 本地检索 ----

def _payload_0828() -> dict:
    return {
        "state": "ok",
        "trade_date": "2026-08-28",
        "all": {"stock_items": [
            {"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台",
             "change": 0.05, "net_value": 1.5e8},
            {"thscode": "000858.SZ", "ticker": "000858", "name": "五粮液",
             "change": -0.03, "net_value": -0.6e8},
        ]},
        "org": {"stock_items": [
            # org 榜字段优先 (net_value 与 all 榜不同)
            {"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台",
             "change": 0.05, "net_value": 1.6e8, "org_net_value": 0.8e8},
            # 仅机构榜的标的
            {"thscode": "300750.SZ", "ticker": "300750", "name": "宁德时代",
             "change": 0.02, "net_value": 2e8, "org_net_value": 1.2e8},
        ]},
        "hot_money": {"hot_money_items": [
            {"name": "宁波桑田路", "buying": 1.9e8,
             "rows": [{"thscode": "600519.SH", "name": "贵州茅台",
                       "hot_money_item_net_value": 1.2e8}]},
            {"name": "上海朝阳门", "buying": 0.7e8, "rows": []},
        ]},
    }


def _payload_0827() -> dict:
    return {
        "state": "ok",
        "trade_date": "2026-08-27",
        "all": {"stock_items": [
            {"thscode": "002731.SZ", "ticker": "002731", "name": "萃华珠宝",
             "change": 0.1, "net_value": 0.3e8},
        ]},
        "org": {"stock_items": []},
        "hot_money": {"hot_money_items": [
            {"name": "宁波桑田路", "buying": 0.5e8,
             "rows": [{"thscode": None, "ticker": "002731", "name": "萃华珠宝"}]},
        ]},
    }


def _write_cache(data_dir: Path, iso: str, payload: dict) -> None:
    p = data_dir / "dragon_tiger" / f"date={iso}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


@pytest.fixture()
def cached_dir(data_dir: Path) -> Path:
    _write_cache(data_dir, "2026-08-27", _payload_0827())
    _write_cache(data_dir, "2026-08-28", _payload_0828())
    return data_dir


def test_search_no_cache_state(data_dir):
    out = dt.search_dragon_tiger(data_dir)
    assert out["state"] == "no_cache"
    assert out["results"] == [] and out["dates"] == []


def test_search_stock_keyword_name_and_code(cached_dir):
    out = dt.search_dragon_tiger(cached_dir, keyword="茅台")
    assert out["state"] == "ok"
    assert len(out["results"]) == 1
    r = out["results"][0]
    assert r["date"] == "2026-08-28" and r["thscode"] == "600519.SH"
    assert r["boards"] == ["all", "org"]
    assert r["net_value"] == 1.6e8  # org 字段优先
    assert r["org_net_value"] == 0.8e8

    # ticker 匹配 + thscode 大小写不敏感
    by_ticker = dt.search_dragon_tiger(cached_dir, keyword="000858")
    assert [r["thscode"] for r in by_ticker["results"]] == ["000858.SZ"]
    by_code = dt.search_dragon_tiger(cached_dir, keyword="600519.sh")
    assert [r["thscode"] for r in by_code["results"]] == ["600519.SH"]


def test_search_stock_empty_keyword_all_dates_desc(cached_dir):
    out = dt.search_dragon_tiger(cached_dir)
    assert out["state"] == "ok"
    assert out["dates"] == ["2026-08-28", "2026-08-27"]
    pairs = [(r["date"], r["thscode"]) for r in out["results"]]
    assert pairs == [
        ("2026-08-28", "600519.SH"),
        ("2026-08-28", "000858.SZ"),
        ("2026-08-28", "300750.SZ"),
        ("2026-08-27", "002731.SZ"),
    ]
    org_only = next(r for r in out["results"] if r["thscode"] == "300750.SZ")
    assert org_only["boards"] == ["org"]
    only_all = next(r for r in out["results"] if r["thscode"] == "000858.SZ")
    assert only_all["boards"] == ["all"]


def test_search_date_range(cached_dir):
    out = dt.search_dragon_tiger(cached_dir, start=date(2026, 8, 28))
    assert out["dates"] == ["2026-08-28"]
    assert all(r["date"] == "2026-08-28" for r in out["results"])
    out2 = dt.search_dragon_tiger(cached_dir, end=date(2026, 8, 27))
    assert out2["dates"] == ["2026-08-27"]
    assert out["start"] == "2026-08-28" and out["end"] is None


def test_search_seat_dimension(cached_dir):
    out = dt.search_dragon_tiger(cached_dir, keyword="桑田", dimension="seat")
    assert out["state"] == "ok" and out["dimension"] == "seat"
    assert [(r["date"], r["name"]) for r in out["results"]] == [
        ("2026-08-28", "宁波桑田路"),
        ("2026-08-27", "宁波桑田路"),
    ]
    assert out["results"][0]["buying"] == 1.9e8
    # 席位关联股票 rows 读回时归一 (旧缓存 thscode=null → ticker 推导)
    assert out["results"][1]["rows"][0]["thscode"] == "002731.SZ"
    # 空关键词 → 全部席位
    all_seats = dt.search_dragon_tiger(cached_dir, dimension="seat")
    assert len(all_seats["results"]) == 3


def test_search_range_without_matches_is_ok(cached_dir):
    out = dt.search_dragon_tiger(cached_dir, start=date(2027, 1, 1))
    assert out["state"] == "ok"
    assert out["dates"] == [] and out["results"] == []


def test_search_corrupt_cache_skipped(cached_dir):
    _write_cache(cached_dir, "2026-08-26", _payload_0827())  # 先建目录再写坏
    (cached_dir / "dragon_tiger" / "date=2026-08-26.json").write_text(
        "{broken", encoding="utf-8"
    )
    out = dt.search_dragon_tiger(cached_dir)
    assert out["state"] == "ok"
    assert out["dates"] == ["2026-08-28", "2026-08-27"]


# ---- API 契约 ----

@pytest.fixture()
def client(tmp_path: Path) -> TestClient:
    from app.api.market_recap import router

    app = FastAPI()
    app.include_router(router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    return TestClient(app)


def test_search_api_rejects_bad_params(client):
    assert client.get("/api/market-recap/dragon-tiger/search", params={"start": "bad"}).status_code == 400
    assert client.get("/api/market-recap/dragon-tiger/search", params={"end": "2026/08/28"}).status_code == 400
    assert client.get("/api/market-recap/dragon-tiger/search", params={"dimension": "foo"}).status_code == 400


def test_search_api_ok(client, tmp_path):
    r = client.get("/api/market-recap/dragon-tiger/search")
    assert r.status_code == 200
    assert r.json()["state"] == "no_cache"

    _write_cache(tmp_path, "2026-08-28", _payload_0828())
    r2 = client.get(
        "/api/market-recap/dragon-tiger/search",
        params={"keyword": "茅台", "start": "2026-08-28", "end": "2026-08-28"},
    )
    assert r2.status_code == 200
    body = r2.json()
    assert body["state"] == "ok" and body["keyword"] == "茅台"
    assert [x["thscode"] for x in body["results"]] == ["600519.SH"]
