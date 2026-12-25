"""龙虎榜数据服务 — 复盘页卡片 + AI 复盘上下文 + 本地检索。

非路由数据集: tickflow 无对应能力, 按数据集契约经 custom_sources 选源
(声明 dragon_tiger 且实现该方法的源, fuyao 优先); 无可用源时返回
source_unavailable 状态, 前端降级提示。

数据契约 (实测 2026-08, 文档的 limit_reason/amount 实际不返回):
- 三榜一次取齐: all/org 为股票表 (org 额外带机构 4 字段), hot_money 为席位表
- 历史榜单不可变 → 按日落 JSON 缓存 (data/dragon_tiger/date=YYYY-MM-DD.json)
- 当日已发布也落快照 (cached_on=当日), 次日首读/盘后管道现拉定版覆写
  (盘后补充披露以定版为准; 盘中现拉路径不受缓存影响)
- 当日榜单盘中未发布 → 自动回退上一交易日并标记 state=fallback_prev

日期解析: 接口对显式非交易日报 code=1002, 本层用本地 kline_daily 分区日期
把目标日回退到「≤目标日的最近交易日」, 规避报错。
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
from datetime import date as date_cls
from pathlib import Path

from app.market_time import cn_today

logger = logging.getLogger(__name__)

_BOARDS = ("all", "org", "hot_money")
_DATE_DIR_RE = re.compile(r"^date=(\d{4}-\d{2}-\d{2})$")
_CACHE_FILE_RE = re.compile(r"^date=(\d{4}-\d{2}-\d{2})\.json$")


def _local_trading_days(data_dir: Path) -> list[date_cls]:
    """本地日K分区日期 = 已知交易日集合 (升序)。扫描失败返回空。"""
    root = data_dir / "kline_daily"
    out: list[date_cls] = []
    try:
        for d in root.iterdir():
            m = _DATE_DIR_RE.match(d.name)
            if d.is_dir() and m:
                try:
                    out.append(date_cls.fromisoformat(m.group(1)))
                except ValueError:
                    continue
    except OSError:
        return []
    return sorted(out)


def resolve_trade_date(data_dir: Path, target: date_cls | None) -> date_cls | None:
    """目标日 → ≤目标日的最近本地交易日。None 或本地无更早分区 → None (由 fuyao 默认)。

    目标日早于全部本地分区 (极老的历史复盘) → 原样返回, 由调用方试显式日期,
    失败如实报 no_data, 不静默给错日期的数据。
    """
    if target is None:
        return None
    days = _local_trading_days(data_dir)
    if not days:
        return target
    candidates = [d for d in days if d <= target]
    return max(candidates) if candidates else target


def _prev_trading_day(data_dir: Path, d: date_cls) -> date_cls | None:
    days = _local_trading_days(data_dir)
    earlier = [x for x in days if x < d]
    return max(earlier) if earlier else None


def _provider():
    """按数据集契约选源: fuyao 优先, 其余按名称排序取第一个可用者。

    可用 = config.datasets 声明 dragon_tiger 且实际实现 dragon_tiger() 方法
    (声明但未实现 / 源不可用占位对象均跳过)。全无 → None。
    """
    from app.data_providers import custom as custom_sources

    names = custom_sources.names()
    ordered = (["fuyao"] if "fuyao" in names else []) + sorted(names - {"fuyao"})
    for name in ordered:
        if not custom_sources.provider_has_dataset(name, "dragon_tiger"):
            continue
        provider = custom_sources.get_provider(name)
        if callable(getattr(provider, "dragon_tiger", None)):
            return provider
    return None


def _fetch_boards(provider, d: date_cls) -> dict:
    """三榜取齐。任一榜失败抛 FuyaoError (整日失败, 不留半套缓存)。"""
    return {bt: _boards_of(provider, bt, d.isoformat()) for bt in _BOARDS}


def _boards_of(provider, board_type: str, iso: str | None) -> dict:
    data = provider.dragon_tiger(board_type, iso)
    return {
        "trade_date": data.get("trade_date"),
        "stock_count": data.get("stock_count"),
        "count": data.get("count"),
        "stock_items": normalize_stock_items(data.get("stock_items") or []),
        "hot_money_items": normalize_hot_money_items(data.get("hot_money_items") or []),
    }


_TICKER_RE = re.compile(r"^(\d{6})(?:\.[A-Za-z]{2})?$")


def derive_thscode(ticker: object) -> str | None:
    """由 ticker 推导带市场后缀的 thscode (如 002731 → 002731.SZ)。

    fuyao 对退市整理期股 / B 股返回的 thscode 可能为 null (ticker 有值),
    不能把 null 透传给前端 (各消费方按 string 契约使用)。规则:
    6xxxxx / 900xxx (沪B)         → .SH
    0xxxxx / 3xxxxx / 200xxx(深B)  → .SZ
    4xxxxx / 8xxxxx (北交所)       → .BJ
    """
    if not isinstance(ticker, str):
        return None
    raw = ticker.strip()
    m = _TICKER_RE.match(raw)
    if not m:
        return None
    if "." in raw:
        return raw
    code = m.group(1)
    if code.startswith("900") or code[0] == "6":
        return f"{code}.SH"
    if code.startswith("200") or code[0] in ("0", "3"):
        return f"{code}.SZ"
    if code[0] in ("4", "8"):
        return f"{code}.BJ"
    return None


def normalize_stock_items(items: object) -> list[dict]:
    """榜单个股行规范化: thscode 缺失时由 ticker 推导, 两者都不可用则丢弃并告警。"""
    if not isinstance(items, list):
        return []
    out: list[dict] = []
    dropped: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        code = item.get("thscode")
        if not isinstance(code, str) or not code.strip():
            derived = derive_thscode(item.get("ticker"))
            if derived is None:
                dropped.append(str(item.get("name") or item.get("ticker") or "?"))
                continue
            item = {**item, "thscode": derived}
        out.append(item)
    if dropped:
        logger.warning(
            "龙虎榜 %d 条标的缺少可识别代码 (thscode/ticker 均不可用), 已跳过: %s",
            len(dropped),
            dropped[:5],
        )
    return out


def normalize_hot_money_items(items: object) -> list[dict]:
    """游资席位行: 席位本身无代码, 但关联股票 rows 必须带可用 thscode。"""
    if not isinstance(items, list):
        return []
    out: list[dict] = []
    for seat in items:
        if not isinstance(seat, dict):
            continue
        rows = seat.get("rows")
        if isinstance(rows, list):
            seat = {**seat, "rows": normalize_stock_items(rows)}
        out.append(seat)
    return out


def normalize_payload(payload: dict) -> dict:
    """规范化整个龙虎榜容器 (新拉取与历史缓存读回共用)。"""
    for board in ("all", "org"):
        b = payload.get(board)
        if isinstance(b, dict):
            payload[board] = {
                **b,
                "stock_items": normalize_stock_items(b.get("stock_items") or []),
            }
    hot = payload.get("hot_money")
    if isinstance(hot, dict):
        payload["hot_money"] = {
            **hot,
            "hot_money_items": normalize_hot_money_items(hot.get("hot_money_items") or []),
        }
    return payload


def _cache_path(data_dir: Path, d: date_cls) -> Path:
    return data_dir / "dragon_tiger" / f"date={d.isoformat()}.json"


def _load_cache(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    # 旧版本写入的缓存可能已含 thscode=null (fuyao 退市/B股数据), 读回时同样规范化
    return normalize_payload(data) if isinstance(data, dict) else None


def _store_cache(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _is_stale_snapshot(cached: dict, d: date_cls) -> bool:
    """当日快照 (cached_on == 榜单日) 次日需现拉定版; 旧缓存无 cached_on 视为定版。"""
    return cached.get("cached_on") == d.isoformat()


def get_dragon_tiger(data_dir: Path, target: date_cls | None = None) -> dict:
    """取龙虎榜 (三榜)。返回给前端的统一容器。

    state: ok (正常) | fallback_prev (当日未发布, 已回退上一期并带上一期数据)
          | source_unavailable (未配置 fuyao) | no_data (拉取失败)
    """
    # 无目标日 → 最近本地交易日 (走缓存判定; 本地无任何分区才让 fuyao 自取默认)
    if target is None:
        days = _local_trading_days(data_dir)
        target = max(days) if days else None
    trade_date = resolve_trade_date(data_dir, target)
    today = cn_today()

    # 历史日缓存优先 (纯本地, 不触发插件注册表加载)
    if trade_date is not None and trade_date < today:
        cached = _load_cache(_cache_path(data_dir, trade_date))
        if cached is not None and not _is_stale_snapshot(cached, trade_date):
            return cached

    provider = _provider()
    if provider is None:
        return {"state": "source_unavailable"}

    from app.data_providers.base import ProviderRequestError
    from app.plugins.fuyao.client import FuyaoError

    # 日期未知 (target=None / 本地无分区) → 省略 date 让 provider 取最近已发布交易日
    explicit = trade_date.isoformat() if trade_date is not None else None
    try:
        raw = {bt: _boards_of(provider, bt, explicit) for bt in _BOARDS}
        try:
            actual = date_cls.fromisoformat(str(raw["all"].get("trade_date")))
        except ValueError:
            actual = None
        payload = {
            "state": "ok",
            "requested_date": explicit,
            "trade_date": raw["all"].get("trade_date"),
            **raw,
        }
        # 历史日不可变 → 落缓存; 当日已发布落快照 (cached_on=当日),
        # 次日首读/盘后管道现拉定版 (含盘后补充披露); 当日现拉路径不读缓存不受影响
        if actual is not None:
            with contextlib.suppress(OSError):
                _store_cache(_cache_path(data_dir, actual),
                             {**payload, "cached_on": today.isoformat()})
        return payload
    except (FuyaoError, ProviderRequestError) as e:
        # 显式日期失败 (当日未发布 / 边界日) → 回退上一交易日一次
        if trade_date is not None:
            prev = _prev_trading_day(data_dir, trade_date)
            if prev is not None:
                try:
                    cached_prev = _load_cache(_cache_path(data_dir, prev))
                    if cached_prev is not None and not _is_stale_snapshot(cached_prev, prev):
                        base = dict(cached_prev)
                        base.pop("state", None)
                        return {**base, "state": "fallback_prev", "requested_date": explicit}
                    raw_prev = _fetch_boards(provider, prev)
                    base = {
                        "requested_date": prev.isoformat(),
                        "trade_date": prev.isoformat(),
                        **raw_prev,
                    }
                    with contextlib.suppress(OSError):
                        _store_cache(_cache_path(data_dir, prev),
                                     {**base, "state": "ok", "cached_on": today.isoformat()})
                    return {**base, "state": "fallback_prev", "requested_date": explicit}
                except (FuyaoError, ProviderRequestError):
                    pass
        logger.warning("龙虎榜拉取失败: %s", e)
        return {"state": "no_data", "message": str(e)}


def finalize_stale_caches(data_dir: Path) -> list[str]:
    """把缓存里的当日快照现拉定版 (盘后管道调用), 返回成功定版的日期。

    仅处理 cached_on == 榜单日 的快照 (含盘后补充披露的终版覆写);
    逐日 fail-soft: 单日拉取失败保留快照等下次重试, 不影响其余日期。
    """
    out: list[str] = []
    for d in _cached_dates(data_dir):
        cached = _load_cache(_cache_path(data_dir, d))
        if cached is None or not _is_stale_snapshot(cached, d):
            continue
        try:
            payload = get_dragon_tiger(data_dir, d)
        except Exception:  # noqa: BLE001 — 定版失败不阻断管道
            logger.warning("龙虎榜定版失败 %s (soft)", d, exc_info=True)
            continue
        if payload.get("state") == "ok" and payload.get("trade_date") == d.isoformat():
            out.append(d.isoformat())
    return out


def _cached_dates(data_dir: Path) -> list[date_cls]:
    """本地已缓存的龙虎榜日期 (降序)。扫描失败返回空。"""
    root = data_dir / "dragon_tiger"
    out: list[date_cls] = []
    try:
        for f in root.iterdir():
            m = _CACHE_FILE_RE.match(f.name)
            if f.is_file() and m:
                try:
                    out.append(date_cls.fromisoformat(m.group(1)))
                except ValueError:
                    continue
    except OSError:
        return []
    return sorted(out, reverse=True)


def _match_keyword(keyword: str, *fields: object) -> bool:
    """大小写不敏感子串匹配; 空关键词匹配全部。"""
    if not keyword:
        return True
    kw = keyword.lower()
    return any(isinstance(v, str) and kw in v.lower() for v in fields)


def search_dragon_tiger(
    data_dir: Path,
    start: date_cls | None = None,
    end: date_cls | None = None,
    keyword: str = "",
    dimension: str = "stock",
) -> dict:
    """龙虎榜本地检索 — 只扫 data/dragon_tiger 历史缓存, 不打网络。

    dimension: stock (个股, all/org 榜按 (日期,代码) 合并, org 字段优先并记 boards)
             | seat (游资席位, 按席位名匹配, 附带关联股票 rows)
    state: no_cache (本地无任何缓存日期) | ok (含范围/关键词无结果的情况)
    """
    keyword = (keyword or "").strip()
    base = {
        "dimension": dimension,
        "keyword": keyword,
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
    }
    dates = _cached_dates(data_dir)
    if not dates:
        return {**base, "state": "no_cache", "dates": [], "results": []}

    scanned: list[str] = []
    results: list[dict] = []
    for d in dates:
        if (start and d < start) or (end and d > end):
            continue
        payload = _load_cache(_cache_path(data_dir, d))
        if payload is None:  # 损坏缓存跳过, 不影响其余日期
            continue
        iso = d.isoformat()
        scanned.append(iso)
        if dimension == "seat":
            for seat in payload.get("hot_money", {}).get("hot_money_items") or []:
                if _match_keyword(keyword, seat.get("name")):
                    results.append({
                        "date": iso,
                        "name": seat.get("name"),
                        "buying": seat.get("buying"),
                        "rows": seat.get("rows") or [],
                    })
            continue
        merged: dict[str, dict] = {}
        for board in ("all", "org"):
            for item in payload.get(board, {}).get("stock_items") or []:
                code = item.get("thscode")
                if code in merged:
                    prev = merged[code]
                    merged[code] = {**prev, **item, "boards": [*prev["boards"], board]}
                else:
                    merged[code] = {**item, "boards": [board]}
        for item in merged.values():
            if _match_keyword(
                keyword, item.get("name"), item.get("thscode"), item.get("ticker")
            ):
                results.append({"date": iso, **item})
    return {**base, "state": "ok", "dates": scanned, "results": results}


def build_recap_context(data_dir: Path) -> str:
    """AI 复盘的龙虎榜摘要段 (纯文本, 失败返回空串不影响复盘)。"""
    try:
        payload = get_dragon_tiger(data_dir, None)
        if payload.get("state") not in ("ok", "fallback_prev"):
            return ""
        items = payload.get("all", {}).get("stock_items") or []
        org_items = payload.get("org", {}).get("stock_items") or []
        hm_items = payload.get("hot_money", {}).get("hot_money_items") or []
        trade_date = payload.get("trade_date") or ""
        lines = [f"(数据日期: {trade_date})"]

        top_buy = sorted(
            [i for i in items if (i.get("net_value") or 0) > 0],
            key=lambda x: x.get("net_value") or 0,
            reverse=True,
        )[:5]
        if top_buy:
            lines.append(
                "净买入居前: "
                + "; ".join(
                    f"{i.get('name')}({i.get('thscode')}) 净买{float(i.get('net_value') or 0) / 1e8:.2f}亿"
                    f" 涨跌{(i.get('change') or 0) * 100:.1f}%"
                    + (" [3日榜]" if i.get("range_days") == 3 else "")
                    for i in top_buy
                )
            )
        top_sell = sorted(
            [i for i in items if (i.get("net_value") or 0) < 0],
            key=lambda x: x.get("net_value") or 0,
        )[:5]
        if top_sell:
            lines.append(
                "净卖出居前: "
                + "; ".join(
                    f"{i.get('name')} 净卖{abs(float(i.get('net_value') or 0)) / 1e8:.2f}亿"
                    for i in top_sell
                )
            )
        if org_items:
            lines.append(
                "机构净买居前: "
                + "; ".join(
                    f"{i.get('name')} 机构净买{float(i.get('org_net_value') or 0) / 1e8:.2f}亿"
                    for i in sorted(
                        org_items, key=lambda x: x.get("org_net_value") or 0, reverse=True
                    )[:5]
                )
            )
        if hm_items:
            lines.append(
                "活跃游资: "
                + "; ".join(
                    f"{h.get('name')} 净买{float(h.get('buying') or 0) / 1e8:.2f}亿"
                    for h in sorted(hm_items, key=lambda x: x.get("buying") or 0, reverse=True)[:5]
                )
            )
        return "\n".join(lines)
    except Exception as e:  # noqa: BLE001 — 摘要失败不影响复盘主流程
        logger.debug("龙虎榜复盘摘要构建失败: %s", e)
        return ""
