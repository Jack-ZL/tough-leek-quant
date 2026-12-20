"""涨停事件时间线 — 用已有分钟K派生封板/开板/回封事件 (零新增采集)。

口径: 分钟 close 与 enriched 生效涨跌停价比较 (limit_up_price 已减半 tick,
见 pipeline effective_limit_up), bar 封板 = close >= limit_up_price;
down 方向对称 (close <= limit_down_price)。事件时间 = bar datetime
(naive 北京墙钟, 分钟粒度; 短于 1 分钟的封板可能漏检, 属精度局限)。

候选: enriched 最新快照的 涨停/炸板 (up) 或 跌停/翘板 (down) 信号命中行,
一次 get_minute_batch 批量读当日分钟K; 分钟缺失安全降级 (minute_available=False)。
结果 30s 进程内缓存 (仿 abnormal_moves._hist_cache), 供异动页轮询消费。
"""

from __future__ import annotations

import threading
import time
from typing import Any

import polars as pl

_CACHE_TTL = 30.0
_cache_lock = threading.Lock()
_cache: dict[str, Any] = {}

_DIRECTION_SIGS = {
    "up": ("signal_limit_up", "signal_broken_limit_up"),
    "down": ("signal_limit_down", "signal_limit_down_recovery"),
}
_DIRECTION_PRICE = {"up": "limit_up_price", "down": "limit_down_price"}


def derive_limit_events(
    minute_df: pl.DataFrame,
    limit_prices: dict[str, float],
    direction: str = "up",
) -> dict[str, dict[str, Any]]:
    """分钟K → {symbol: 封板事件摘要}。纯函数, 不读磁盘。

    状态迁移 seal→open→reseal 生成事件; 首封前的未封 bar 不产事件;
    全天未封的标的不产出 (无时间线可展示)。
    """
    if minute_df.is_empty() or not limit_prices:
        return {}
    if not {"symbol", "datetime", "close"} <= set(minute_df.columns):
        return {}
    df = minute_df.filter(pl.col("symbol").is_in(list(limit_prices))).sort(["symbol", "datetime"])
    out: dict[str, dict[str, Any]] = {}
    for key, g in df.group_by("symbol", maintain_order=True):
        symbol = key[0] if isinstance(key, tuple) else key
        limit = limit_prices.get(symbol)
        if limit is None:
            continue
        events: list[dict[str, str]] = []
        sealed = False
        first_seal_time: str | None = None
        open_count = 0
        reseal_count = 0
        sealed_minutes = 0
        for dt, close in g.select(["datetime", "close"]).iter_rows():
            if close is None:
                continue
            is_sealed = close >= limit if direction == "up" else close <= limit
            t = dt.strftime("%H:%M")
            if is_sealed:
                sealed_minutes += 1
                if not sealed:
                    if first_seal_time is None:
                        first_seal_time = t
                        events.append({"time": t, "type": "seal"})
                    else:
                        reseal_count += 1
                        events.append({"time": t, "type": "reseal"})
            elif sealed:
                open_count += 1
                events.append({"time": t, "type": "open"})
            sealed = is_sealed
        if first_seal_time is None:
            continue
        out[symbol] = {
            "first_seal_time": first_seal_time,
            "open_count": open_count,
            "reseal_count": reseal_count,
            "sealed_minutes": sealed_minutes,
            "currently_sealed": sealed,
            "last_event": events[-1],
            "events": events,
        }
    return out


def _compute(repo: Any, df: pl.DataFrame, cache_date: Any, direction: str) -> dict[str, Any]:
    empty = {"rows": [], "events": [], "minute_available": False}
    if df.is_empty() or "symbol" not in df.columns or cache_date is None:
        return empty
    price_col = _DIRECTION_PRICE[direction]
    present = [c for c in _DIRECTION_SIGS[direction] if c in df.columns]
    if not present or price_col not in df.columns:
        return empty
    hits = df.filter(
        pl.any_horizontal([pl.col(c).fill_null(False) for c in present])
        & pl.col(price_col).is_not_null()
    )
    if hits.is_empty():
        return empty
    base_cols = [c for c in ("symbol", "name", "close", "change_pct", price_col) if c in hits.columns]
    base = hits.select(base_cols).to_dicts()
    limit_prices = {str(r["symbol"]): float(r[price_col]) for r in base}
    minute = repo.get_minute_batch(list(limit_prices), cache_date)
    if minute.is_empty():
        return empty
    derived = derive_limit_events(minute, limit_prices, direction=direction)
    rows: list[dict[str, Any]] = []
    for r in base:
        d = derived.get(str(r["symbol"]))
        if d is None:
            continue
        rows.append({
            "symbol": r["symbol"], "name": r.get("name"),
            "close": r.get("close"), "change_pct": r.get("change_pct"), **d,
        })
    rows.sort(key=lambda r: r["last_event"]["time"], reverse=True)
    events = [
        {"symbol": r["symbol"], "name": r["name"], **ev}
        for r in rows for ev in r["events"]
    ]
    events.sort(key=lambda e: e["time"], reverse=True)
    return {"rows": rows, "events": events, "minute_available": True}


def build_limit_events(repo: Any, direction: str = "up", limit: int = 200) -> dict[str, Any]:
    """涨停 (up) / 跌停 (down) 事件时间线: 个股摘要行 + 扁平事件流 (均按时间降序)。"""
    df, cache_date = repo.get_enriched_latest()
    date_iso = cache_date.isoformat() if cache_date else None
    key = f"{direction}:{date_iso}"
    now = time.monotonic()
    with _cache_lock:
        cached = _cache.get("data")
        if cached is not None and cached["key"] == key and now - cached["_ts"] < _CACHE_TTL:
            payload = cached
        else:
            payload = None
    if payload is None:
        payload = {"key": key, "_ts": now, **_compute(repo, df, cache_date, direction)}
        with _cache_lock:
            _cache["data"] = payload
    return {
        "asof": time.time(),
        "cache_date": date_iso,
        "direction": direction,
        "minute_available": payload["minute_available"],
        "rows": payload["rows"][:limit],
        "events": payload["events"][:limit],
    }