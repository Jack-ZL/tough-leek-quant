"""自选 API。"""
from __future__ import annotations

import logging
import math
import time
from datetime import UTC, date, datetime, timedelta
from typing import Callable, Literal

import anyio
import polars as pl
from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel, Field

from app.db_safe import quote_ident
from app.market import Market, is_hk_symbol, rules_for
from app.market_time import CN_TZ, cn_today
from app.price_limits import (
    daily_candle_events,
    polars_is_risk_warning_name,
    polars_limit_price,
    polars_price_limit_pct,
    polars_tick_scale,
)
from app.services import watchlist
from app.services.watchlist_blk import import_watchlist_blk
from app.services.watchlist_csv import import_watchlist_codes, import_watchlist_csv
from app.services.watchlist_ocr import import_watchlist_image
from app.services.watchlist_ocr.provider import get_ocr_provider

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/watchlist", tags=["watchlist"])

_MAX_IMPORT_IMAGE_BYTES = 12 * 1024 * 1024  # 12MB
_IMPORT_IMAGE_TYPES = {
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/webp",
    "image/bmp",
    "image/gif",
}
# OCR 独立并发上限：避免多张大图同时解码 + 多 Tesseract 子进程
_OCR_LIMITER = anyio.CapacityLimiter(2)
# CSV/TXT 导入：文本远小于截图，上限 5MB 足够
_MAX_IMPORT_CSV_BYTES = 5 * 1024 * 1024
_IMPORT_CSV_TYPES = {
    "text/csv",
    "text/plain",
    "application/csv",
}
# 通达信板块文件：.blk 没有注册 MIME 类型（浏览器一律给 application/octet-stream），
# 所以只按扩展名门禁，不看 content_type。内容是纯代码文本，沿用 CSV 的 5MB 上限。
_IMPORT_BLK_EXTS = (".blk", ".ebk")
_BLK_FILE = File(...)  # 模块级单例，与 strategy._BUNDLE_FILE 同模式（避开 B008）
# 上传分块读取粒度 (与 ext_data 上传一致)
_UPLOAD_CHUNK_BYTES = 1024 * 1024


async def _read_upload_capped(file: UploadFile, max_bytes: int, too_large: str) -> bytes:
    """分块读取上传内容, 累计超过 max_bytes 立即拒绝(400), 返回完整字节。

    与 ext_data._write_upload_capped 同类保护: 一次性 `await file.read()` 会先把整个
    文件读入内存再比较长度, 上限在那之后才生效, 一个远超上限的上传照样把进程内存
    顶满; 分块读取在越过上限的那一块就停止, 内存占用不超过上限 + 一块。
    """
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(_UPLOAD_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(400, too_large)
        chunks.append(chunk)
    return b"".join(chunks)


class AddRequest(BaseModel):
    symbol: str
    note: str = ""
    group_id: str | None = None


class BatchAddRequest(BaseModel):
    symbols: list[str]
    note: str = ""
    group_id: str | None = None
    group_ids: list[str] | None = None


class GroupNameRequest(BaseModel):
    name: str
    color: str | None = None


class GroupReorderRequest(BaseModel):
    ordered_ids: list[str]


class GroupTransferRequest(BaseModel):
    target_group_id: str
    symbols: list[str] = Field(min_length=1)
    action: Literal["move", "copy"]


class GroupAssignRequest(BaseModel):
    group_id: str | None = None


class ImportCodesRequest(BaseModel):
    text: str


def _name_map_with_hk(repo, symbols: list[str]) -> dict[str, str]:
    """``get_name_map`` + 港股维表补名。

    🔴 ``repo.get_name_map`` 只合并 A 股那三份维表 (股票/ETF/指数), 而自选是**一张
    跨市场平表** —— 不补港股维表, 港股行的名称恒为 null, 前端只能显示代码。
    刻意不改 ``get_name_map`` 本身: 它被大量 A 股热路径共用, 且合入港股会让每个
    没同步过港股维表的用户在冷启动时吃一条「港股维表不存在」的 warning。
    这里先判有没有港股代码, 没有就原样返回, A 股用户零额外开销。
    """
    name_map = repo.get_name_map(symbols)
    if not any(is_hk_symbol(s) for s in symbols):
        return name_map
    df_hk = repo.get_hk_instruments()
    if df_hk.is_empty() or not {"symbol", "name"} <= set(df_hk.columns):
        return name_map
    for sym, nm in df_hk.select(["symbol", "name"]).iter_rows():
        name_map.setdefault(sym, nm)
    return name_map


def _with_names(rows: list[dict], request: Request) -> list[dict]:
    if not rows:
        return rows
    try:
        # 股票 + ETF 名称统一由 repo.get_name_map 解析, 自选列表可混合持有;
        # 港股名称走港股维表 (见 _name_map_with_hk)。
        repo = request.app.state.repo
        name_by_symbol = _name_map_with_hk(repo, [r.get("symbol") for r in rows])
        resolve = getattr(repo, "resolve_asset_type", None)
        return [
            {
                **row,
                "name": name_by_symbol.get(row["symbol"], row.get("name")),
                **({"asset_type": resolve(row["symbol"])} if resolve else {}),
            }
            for row in rows
        ]
    except Exception as e:  # noqa: BLE001
        logger.debug("attach watchlist names failed: %s", e)
        return rows


@router.get("")
def list_all(request: Request):
    return {"symbols": _with_names(watchlist.list_symbols(), request)}


@router.post("")
def add_one(req: AddRequest, request: Request):
    try:
        rows = watchlist.add(req.symbol, req.note, req.group_id)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"symbols": _with_names(rows, request)}


@router.post("/batch")
def add_batch(req: BatchAddRequest, request: Request):
    try:
        rows, added = watchlist.add_batch(
            req.symbols,
            req.note,
            group_id=req.group_id,
            group_ids=req.group_ids,
        )
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"symbols": _with_names(rows, request), "added": added}


@router.get("/groups")
def list_groups():
    return {"groups": watchlist.list_groups()}


class PrepareRequest(BaseModel):
    symbols: list[str] = Field(min_length=1, max_length=50)


@router.post("/prepare")
def prepare_data(body: PrepareRequest, request: Request):
    """显式提交自选缺数补齐；普通列表读取不创建后台取数任务。"""
    from app.services import daily_bootstrap

    selected = list(dict.fromkeys(s.strip() for s in body.symbols))
    saved = {entry["symbol"] for entry in watchlist.list_symbols()}
    if any(symbol not in saved for symbol in selected):
        raise HTTPException(400, "仅支持补齐已加入自选的标的")
    qs = getattr(request.app.state, "quote_service", None)
    return {"results": daily_bootstrap.prepare(
        request.app.state.repo, request.app.state.capabilities, selected, cn_today(),
        on_updated=qs.notify_data_updated if qs else None,
    )}


@router.post("/groups")
def create_group(req: GroupNameRequest):
    try:
        groups, group = watchlist.create_group(req.name, req.color)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"groups": groups, "group": group}


@router.put("/groups/reorder")
def reorder_groups(req: GroupReorderRequest):
    """重排分组前后顺序 (json 数组顺序即定义顺序, 侧边栏/标签栏/分组视图共用)。"""
    try:
        groups = watchlist.reorder_groups(req.ordered_ids)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"groups": groups}


@router.put("/groups/{group_id}")
def rename_group(group_id: str, req: GroupNameRequest):
    try:
        groups = watchlist.rename_group(group_id, req.name, req.color)
    except KeyError as e:
        raise HTTPException(404, "自选分组不存在") from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"groups": groups}


@router.delete("/groups/{group_id}")
def delete_group(group_id: str, request: Request):
    try:
        groups, rows = watchlist.delete_group(group_id)
    except KeyError as e:
        raise HTTPException(404, "自选分组不存在") from e
    return {"groups": groups, "symbols": _with_names(rows, request)}


@router.post("/groups/{group_id}/clear")
def clear_group(group_id: str, request: Request):
    """清空分组成员:把该分组内所有股票转为未分组,保留分组定义。"""
    try:
        rows = watchlist.clear_group(group_id)
    except KeyError as e:
        raise HTTPException(404, "自选分组不存在") from e
    return {"symbols": _with_names(rows, request)}


@router.get("/ocr-status")
def ocr_status():
    """当前 OCR 引擎是否可用（前端可据此提示安装依赖）。"""
    provider = get_ocr_provider()
    return {"provider": provider.name, "available": provider.available()}


@router.post("/import-image")
async def import_from_image(request: Request, file: UploadFile = File(...)):
    """从自选截图识别股票代码，返回候选列表（不自动写入自选）。"""
    content_type = (file.content_type or "").split(";")[0].strip().lower()
    filename = (file.filename or "").lower()
    # 严格白名单：不接受任意 image/*（如 image/svg+xml）
    ok_type = content_type in _IMPORT_IMAGE_TYPES
    ok_ext = filename.endswith((".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"))
    if not ok_type and not ok_ext:
        raise HTTPException(400, "仅支持 JPG / PNG / WebP / BMP / GIF 图片")

    data = await _read_upload_capped(file, _MAX_IMPORT_IMAGE_BYTES, "图片过大（上限 12MB）")
    if not data:
        raise HTTPException(400, "空文件")

    existing = {r["symbol"] for r in watchlist.list_symbols()}
    data_dir = request.app.state.repo.store.data_dir
    try:
        # OCR 为同步 CPU/子进程；独立 limiter 限制并发，避免卡住事件循环（行情 SSE 等）
        result = await anyio.to_thread.run_sync(
            lambda: import_watchlist_image(data, data_dir, existing_symbols=existing),
            limiter=_OCR_LIMITER,
        )
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except RuntimeError as e:
        raise HTTPException(503, str(e)) from e
    except Exception as e:  # noqa: BLE001
        logger.exception("watchlist import-image failed")
        raise HTTPException(500, f"识别失败: {e}") from e

    # 响应不回传整段 raw_text（可能很长）；调试时可开 query，这里默认省略
    result.pop("raw_text", None)
    return result


def _run_candidate_import(parse: Callable[[], dict], empty_msg: str) -> dict:
    """执行候选解析：ValueError→400、其他→500、空候选→400、剥离 raw_text。"""
    try:
        result = parse()
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except Exception as e:  # noqa: BLE001
        logger.exception("watchlist import failed")
        raise HTTPException(500, f"解析失败: {e}") from e
    if not result["candidates"]:
        raise HTTPException(400, empty_msg)
    result.pop("raw_text", None)
    return result


@router.post("/import-csv")
async def import_from_csv(request: Request, file: UploadFile = File(...)):
    """从 CSV / TXT 导入自选候选列表（不自动写入自选）。

    兼容同花顺/东财/通达信导出（逗号或 Tab 分隔、UTF-8 或 GBK 编码）。目标分组
    在候选确认时由前端传入 batch 接口，本端点只做解析与主数据校验。
    """
    content_type = (file.content_type or "").split(";")[0].strip().lower()
    filename = (file.filename or "").lower()
    ok_type = content_type in _IMPORT_CSV_TYPES
    ok_ext = filename.endswith((".csv", ".txt"))
    if not ok_type and not ok_ext:
        raise HTTPException(400, "仅支持 CSV / TXT 文件")

    data = await _read_upload_capped(file, _MAX_IMPORT_CSV_BYTES, "文件过大（上限 5MB）")
    if not data:
        raise HTTPException(400, "空文件")

    data_dir = request.app.state.repo.store.data_dir
    # 解码与自选/instruments parquet 读取为同步 CPU/IO，挪线程池避免卡事件循环
    return await anyio.to_thread.run_sync(
        lambda: _run_candidate_import(
            lambda: import_watchlist_csv(
                data,
                data_dir,
                existing_symbols={r["symbol"] for r in watchlist.list_symbols()},
            ),
            "文件中未识别到股票代码或名称",
        )
    )


@router.post("/import-blk")
async def import_from_blk(request: Request, file: UploadFile = _BLK_FILE):
    """从通达信板块文件（``.blk`` / ``.ebk``）导入自选候选列表（不自动写入自选）。

    ``.blk`` 每行是「市场标识 + 六位代码」（``1600000`` = 沪 600000），``.ebk`` 多为
    裸六位码，两种形态按行分别判定，绝不统一砍首字符（那会把裸码错译成另一只证券）。
    板块中文名存在 ``blocknew.cfg`` 里、单文件拿不到，故响应给 ``suggested_group_name``
    （文件名主干）供前端预填，用户可改。
    """
    filename = (file.filename or "").lower()
    if not filename.endswith(_IMPORT_BLK_EXTS):
        raise HTTPException(400, "仅支持通达信板块文件（.blk / .ebk）")

    data = await _read_upload_capped(file, _MAX_IMPORT_CSV_BYTES, "文件过大（上限 5MB）")
    if not data:
        raise HTTPException(400, "空文件")

    data_dir = request.app.state.repo.store.data_dir
    # 解码与 instruments parquet 读取为同步 CPU/IO，挪线程池避免卡事件循环
    return await anyio.to_thread.run_sync(
        lambda: _run_candidate_import(
            lambda: import_watchlist_blk(
                data,
                data_dir,
                existing_symbols={r["symbol"] for r in watchlist.list_symbols()},
                filename=file.filename,
            ),
            "文件中未识别到证券代码",
        )
    )


@router.post("/import-codes")
def import_from_codes(req: ImportCodesRequest, request: Request):
    """从粘贴的证券代码导入自选候选列表（不自动写入自选）。

    粘贴的也可能整段是通达信板块内容（每行 7 位市场前缀码），裸码抽取对这种文本
    一个都抽不到，所以**仅在什么都没抽到时**回退按 ``.blk`` 口径再解析一次；
    既有成功路径的行为完全不变。
    """
    text = req.text.strip()
    if not text:
        raise HTTPException(400, "请输入要导入的股票代码")

    existing = {r["symbol"] for r in watchlist.list_symbols()}
    data_dir = request.app.state.repo.store.data_dir

    def parse() -> dict:
        result = import_watchlist_codes(text, data_dir, existing_symbols=existing)
        if result["candidates"]:
            return result
        # 粘贴没有文件名，分组名交给前端/用户，不猜
        return import_watchlist_blk(text, data_dir, existing_symbols=existing)

    return _run_candidate_import(parse, "未识别到股票代码")


@router.post("/{symbol}/top")
def move_one_to_top(symbol: str, request: Request):
    rows = watchlist.move_to_top(symbol)
    return {"symbols": _with_names(rows, request)}


@router.put("/{symbol}/group")
def assign_group(symbol: str, req: GroupAssignRequest, request: Request):
    """互斥设定分组(仅保留此组; None=移出全部分组)。多组操作用 members 端点。"""
    try:
        rows = watchlist.set_group(symbol, req.group_id)
    except KeyError as e:
        raise HTTPException(404, "自选标的不存在") from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"symbols": _with_names(rows, request)}


@router.post("/groups/{group_id}/transfer")
def transfer_group_members(group_id: str, req: GroupTransferRequest, request: Request):
    try:
        rows, changed = watchlist.transfer_members(group_id, req.target_group_id, req.symbols, req.action)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"symbols": _with_names(rows, request), "changed": changed}


@router.post("/groups/{group_id}/members/{symbol}")
def add_member(group_id: str, symbol: str, request: Request):
    """把标的加入分组(多组成员关系: 不影响其他分组)。"""
    try:
        rows = watchlist.add_to_group(symbol, group_id)
    except KeyError as e:
        raise HTTPException(404, "自选标的不存在") from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"symbols": _with_names(rows, request)}


@router.delete("/groups/{group_id}/members/{symbol}")
def remove_member(group_id: str, symbol: str, request: Request):
    """把标的移出分组(仅摘本组标签; 标的仍在自选, 可能落入未分组)。"""
    try:
        rows = watchlist.remove_from_group(symbol, group_id)
    except KeyError as e:
        raise HTTPException(404, "自选标的不存在") from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"symbols": _with_names(rows, request)}


@router.delete("/{symbol}")
def remove_one(symbol: str, request: Request):
    rows = watchlist.remove(symbol)
    return {"symbols": _with_names(rows, request)}


@router.delete("")
def clear_all():
    """清空自选列表。"""
    count = watchlist.clear()
    return {"removed": count}


# 自选页需要的列
_WATCHLIST_COLS = [
    "symbol", "date", "close", "open", "high", "low", "prev_close", "volume", "quote_ts",
    "change_pct", "change_amount", "amount",
    "turnover_rate",
    "amplitude", "annual_vol_20d",
    "vol_ratio_5d",
    "ma5", "ma10", "ma20", "ma60",
    "vol_ma5", "vol_ma10",
    "high_60d", "low_60d",
    "rsi_6", "rsi_14", "rsi_24",
    "macd_dif", "macd_dea", "macd_hist",
    "kdj_k", "kdj_d", "kdj_j",
    "boll_upper", "boll_lower",
    "atr_14",
    "momentum_5d", "momentum_10d", "momentum_20d", "momentum_30d", "momentum_60d",
    "deviate_3d", "deviate_10d", "deviate_30d",
    "consecutive_limit_ups", "consecutive_limit_downs",
    "signal_limit_up", "signal_limit_down", "signal_volume_surge",
    "signal_ma_golden_5_20", "signal_macd_golden", "signal_n_day_high",
    "signal_boll_breakout_upper", "signal_ma20_breakout",
    "signal_ma_dead_5_20", "signal_macd_dead", "signal_n_day_low",
    "signal_boll_breakdown_lower", "signal_ma20_breakdown",
]


def _added_dates_bj(entries: list[dict]) -> dict[str, date]:
    """自选条目的 added_at (naive UTC ISO 串) → 北京日期; 空值/非法值跳过该条。

    added_at 由 watchlist.add_batch 以 datetime.utcnow() 写入 (无 Z 后缀), 属 UTC 语义;
    必须显式按 UTC 解析再转北京 —— 否则北京时间 00:00-08:00 加入的记录会被算到前一天。
    换算惯例同 backtest/minute_replay.py, 服务器本地时区不参与 (CONTRIBUTING §3.3)。
    """
    out: dict[str, date] = {}
    for entry in entries:
        raw = entry.get("added_at")
        if not raw:
            continue
        try:
            dt = datetime.fromisoformat(str(raw))
        except (ValueError, TypeError):
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        out[entry["symbol"]] = dt.astimezone(CN_TZ).date()
    return out


def _added_base_closes(
    repo,
    added_dates: dict[str, date],
    stock_symbols: set[str],
) -> pl.DataFrame:
    """取各标的「加入日或之前最近一个交易日」的前复权收盘价, 作为区间收益基准。

    返回 symbol/base_close 两列表; 无可用值返回空表, 由调用方按 null 降级。

    - **只覆盖股票**: 内存历史缓存 (get_enriched_range) 仅含股票, ETF/指数只有最新日
      缓存, 逐只回补会在行情 tick 热路径上形成 N+1 parquet 扫描, 故显式降级为「—」。
    - **基准日取 <= 加入日**: 周末/节假日/停牌自然回落到前一交易日。与 K 线竖线的
      「不 snap」有意不同 —— 价格口径可以回落, 日期事实不行。
    - **超出缓存窗口 (约 300 个自然日) 的标的直接跳过**, 不触发 scan 兜底。
    """
    stock_targets = {s: d for s, d in added_dates.items() if s in stock_symbols}
    if not stock_targets:
        return pl.DataFrame()  # 没有可算的股票标的 → 不碰 repo
    span = repo.get_enriched_history_span()
    if span is None:
        return pl.DataFrame()
    span_start, span_end = span
    in_range = {s: d for s, d in stock_targets.items() if d >= span_start}
    if len(in_range) < len(stock_targets):
        logger.debug(
            "自选加入后涨跌幅: %d/%d 只早于可查询历史 (%s 之前), 降级为 null",
            len(stock_targets) - len(in_range), len(stock_targets), span_start,
        )
    if not in_range:
        return pl.DataFrame()
    # 窗口必须钳制在缓存区间内: get_enriched_range 是全有或全无的 (cache_min > start
    # 或 cache_max < end 即整体返回 None), 一只越界的标的会让全部标的失去基准价。
    # start > end 只出现在「加入日晚于缓存末日」(本地数据未同步) 时, 退化为取缓存末日。
    end = min(max(in_range.values()), span_end)
    start = min(min(in_range.values()), end)
    hist = repo.get_enriched_range(
        start, end, symbols=list(in_range), columns=["symbol", "date", "close"]
    )
    if hist is None or hist.is_empty():
        return pl.DataFrame()
    added = pl.DataFrame(
        {"symbol": list(in_range), "added_date": list(in_range.values())},
        schema={"symbol": pl.Utf8, "added_date": pl.Date},
    )
    return (
        hist.join(added, on="symbol", how="inner")
        .filter(pl.col("date") <= pl.col("added_date"))
        .group_by("symbol")
        .agg(pl.col("close").sort_by(pl.col("date")).last().alias("base_close"))
    )


def _added_base_closes_hk(
    repo,
    added_dates: dict[str, date],
    hk_symbols: set[str],
) -> pl.DataFrame:
    """港股版「加入日或之前最近一个交易日」的前复权收盘价, 口径与 A 股版逐条对齐。

    返回 symbol/base_close 两列表; 无可用值返回空表, 由调用方按 null 降级。

    - 数据走 :meth:`KlineRepository.get_hk_enriched_range` (只读已落盘的存储列
      ``close``, **不重算指标**), 与 A 股内存历史缓存物理隔离 —— 拿 A 股缓存去凑
      港股基准价会静默算出一个「看起来对」的数。
    - **窗口右端钳制在港股最新日**: 加入日晚于本地数据末日 (尚未同步) 时, 基准价
      回落到数据末日, 而不是因为区间里一行都没有而整体降级。
    - **早于窗口上限的标的直接丢弃**, 与 A 股「超出缓存窗即 null」同语义; 窗口常量
      与读取器共用, 分叉会让标的在一侧被丢弃、另一侧被拒读。
    """
    # 函数内 import: 与 quote_service 取 repository 内部 helper 同款, 避免 api 模块
    # 加载期就拉起整条仓库依赖链。
    from app.repository import _HK_ENRICHED_RANGE_MAX_DAYS

    targets = {s: d for s, d in added_dates.items() if s in hk_symbols}
    if not targets:
        return pl.DataFrame()  # 没有可算的港股标的 → 不碰 repo
    # refresh=False: 本端点在行情 tick 热路径上, 冷缓存不得触发全量 scan+compute。
    # 港股分支已在上面懒加载过快照, 这里只取它的日期当窗口右端 (同 A 股取 span)。
    _, span_end = repo.get_hk_enriched_latest(refresh=False)
    if span_end is None:
        return pl.DataFrame()
    end = min(max(targets.values()), span_end)
    window_start = end - timedelta(days=_HK_ENRICHED_RANGE_MAX_DAYS)
    in_range = {s: d for s, d in targets.items() if d >= window_start}
    if len(in_range) < len(targets):
        logger.debug(
            "自选加入后涨跌幅(港股): %d/%d 只早于可查询历史 (%s 之前), 降级为 null",
            len(targets) - len(in_range), len(targets), window_start,
        )
    if not in_range:
        return pl.DataFrame()
    # 🔴 区间取**整个窗口**而不是 [最早加入日, end]: 加入日可能落在非交易日/停牌日,
    # 左端贴着最早加入日会让「回落到前一交易日」根本取不到行, 那只标的静默变 null。
    # 窗口已被上限钳死 (≤300 天) 且结果按参数缓存, 多扫的分区是一次性成本。
    hist = repo.get_hk_enriched_range(
        window_start, end, symbols=list(in_range), columns=["symbol", "date", "close"]
    )
    if hist is None or hist.is_empty():
        return pl.DataFrame()
    added = pl.DataFrame(
        {"symbol": list(in_range), "added_date": list(in_range.values())},
        schema={"symbol": pl.Utf8, "added_date": pl.Date},
    )
    return (
        hist.join(added, on="symbol", how="inner")
        .filter(pl.col("date") <= pl.col("added_date"))
        .group_by("symbol")
        .agg(pl.col("close").sort_by(pl.col("date")).last().alias("base_close"))
    )


def _latest_watchlist_rows(frame: pl.DataFrame, symbols: list[str]) -> pl.DataFrame:
    """仅收敛请求的标的，按日期和行情时间选取完整行，避免关联放大。"""
    selected = frame.filter(pl.col("symbol").is_in(symbols))
    order = [column for column in ("date", "quote_ts") if column in selected.columns]
    if order:
        selected = selected.sort(order, descending=True, nulls_last=True, maintain_order=True)
    return selected.unique(subset=["symbol"], keep="first", maintain_order=True)


@router.get("/enriched")
def watchlist_enriched(
    request: Request,
    ext_columns: str | None = Query(None, description="逗号分隔的 ext 列: config_id.field_name"),
    include_events: bool = False,
):
    """自选 enriched 数据 — 直接从 enriched 最新日读取, 无重计算。

    仅两列为按行向量化现算 (不落盘): 涨跌停价, 以及「加入后涨跌幅」(pct_since_added,
    以加入日收盘价为基准)。本端点在行情 tick 热路径上被反复调用, 故不做历史 scan 兜底。

    ext_columns 参数示例: "industry_rating.score,fund_flow.net_inflow"
    会动态 LEFT JOIN 对应的 ext_{config_id} DuckDB view。
    """
    t0 = time.perf_counter()

    repo = request.app.state.repo
    entries = watchlist.list_symbols()
    symbols = [r["symbol"] for r in entries]
    if not symbols:
        return {"rows": [], "as_of": None, "elapsed_ms": 0,
                "dates": {"stock": None, "etf": None, "index": None, "hk": None}}

    # 按资产拆分自选 symbol; ETF enriched 是独立缓存, 仅自选真的含 ETF 才去加载
    # (避免无 ETF 用户在缓存冷启动时触发 ETF 全量懒加载)
    #
    # 🔴 港股先摘出来: 自选是**一张跨市场平表** (services/watchlist.py 无 market 列),
    # 港股代码不在 A 股 etf/index 集合里, 不先摘就会落进 stock_symbols, 再去 LEFT JOIN
    # A 股 enriched 缓存 —— 结果是一整行 null, 前端渲染 "—", 看起来像「没同步」而不是
    # 「读错了表」。归属判定走 app.market.is_hk_symbol (契约), 不在这里写代码形状字面量。
    hk_symbols = [s for s in symbols if is_hk_symbol(s)]
    hk_set = set(hk_symbols)
    etf_set = repo.get_etf_symbol_set()
    index_set = repo.get_index_symbol_set()
    etf_symbols = [s for s in symbols if s in etf_set and s not in hk_set]
    index_symbols = [s for s in symbols if s not in etf_set and s in index_set and s not in hk_set]
    stock_symbols = [s for s in symbols if s not in etf_set and s not in index_set and s not in hk_set]

    df_e, cache_date = repo.get_enriched_latest()

    # 以自选列表为主表 LEFT JOIN enriched, 保证自选的每一只都返回一行;
    # 不在 enriched 缓存里的标的 (新股/冷门股/新用户未同步) 指标为 null, 前端渲染为 "—".
    # 旧实现是 df_e.filter(is_in(stock_symbols)), 方向反了 (以 enriched 为主),
    # 会把不在缓存 universe 里的自选静默丢弃.
    if stock_symbols:
        watchlist_df = pl.DataFrame({"symbol": stock_symbols})
        if df_e.is_empty():
            df = watchlist_df
        else:
            df = watchlist_df.join(_latest_watchlist_rows(df_e, stock_symbols), on="symbol", how="left")
    else:
        df = pl.DataFrame()

    # ETF 行合并; 缺失列 (换手率/涨跌停信号等) 为 null
    etf_date = None
    if etf_symbols:
        df_etf_all, etf_date = repo.get_enriched_latest_asset("etf")
        etf_watchlist_df = pl.DataFrame({"symbol": etf_symbols})
        if not df_etf_all.is_empty():
            # ETF 同样以自选为主表 LEFT JOIN, 缺失标的指标为 null
            df_etf = etf_watchlist_df.join(_latest_watchlist_rows(df_etf_all, etf_symbols), on="symbol", how="left")
        else:
            df_etf = etf_watchlist_df
        df = df_etf if df.is_empty() else pl.concat([df, df_etf], how="diagonal_relaxed")

    # 指数行合并 (镜像 ETF 分支); 缺失列 (换手率/涨跌停信号等) 为 null
    index_date = None
    if index_symbols:
        df_idx_all, index_date = repo.get_enriched_latest_asset("index")
        idx_watchlist_df = pl.DataFrame({"symbol": index_symbols})
        if not df_idx_all.is_empty():
            df_idx = idx_watchlist_df.join(_latest_watchlist_rows(df_idx_all, index_symbols), on="symbol", how="left")
        else:
            df_idx = idx_watchlist_df
        df = df_idx if df.is_empty() else pl.concat([df, df_idx], how="diagonal_relaxed")

    # 港股行合并 (镜像 ETF/指数分支)。数据来自**独立的港股最新日快照缓存**
    # (get_hk_enriched_latest): 港股 enriched 与 A 股 enriched 物理隔离, 指标口径也不同
    # (换手率按股、无涨跌停)。与 stock 分支的 get_enriched_latest() 同语义 —— 冷缓存
    # 时懒加载一次, 之后走缓存; 本端点在 tick 热路径上, 不做逐标的历史 scan 兜底。
    hk_date = None
    if hk_symbols:
        df_hk_all, hk_date = repo.get_hk_enriched_latest(symbols=hk_symbols)
        hk_watchlist_df = pl.DataFrame({"symbol": hk_symbols})
        if not df_hk_all.is_empty():
            # 同样以自选为主表 LEFT JOIN: 未同步的港股标的留 null 行, 不静默丢弃
            df_hk = hk_watchlist_df.join(_latest_watchlist_rows(df_hk_all, hk_symbols), on="symbol", how="left")
        else:
            df_hk = hk_watchlist_df
        df = df_hk if df.is_empty() else pl.concat([df, df_hk], how="diagonal_relaxed")

    # as_of 取各资产缓存中较旧者
    dates = [
        d for d in (cache_date if stock_symbols else None, etf_date, index_date, hk_date)
        if d is not None
    ]
    as_of = min(dates) if dates else None
    # 按资产类型的行情日期 (ISO): as_of 是三类取 min 的全局值, 分不清哪类过期。
    # 前端分时缩略图续画据此判定「该类行情是否为当日」—— ETF 未开实时拉取时
    # etf 缓存停在旧日, 过期 close 拼到当日分钟K尾部会画出错价 (issue 场景)。
    # None = 未加载/无缓存, 前端一律按不新鲜处理 (fail-closed)。
    quote_dates = {
        "stock": str(cache_date) if cache_date else None,
        "etf": str(etf_date) if etf_date else None,
        "index": str(index_date) if index_date else None,
        "hk": str(hk_date) if hk_date else None,
    }
    if df.is_empty():
        return {"rows": [], "as_of": str(as_of) if as_of else None,
                "elapsed_ms": 0, "dates": quote_dates}

    # JOIN float_shares (仅股票有) + 名称 (股票/ETF 统一走 get_name_map)
    # 🔴 港股不在 A 股那三份维表里, get_name_map / get_instruments 都覆盖不到 ——
    # 名称与流通股本必须从港股维表补, 否则自选里的港股行名称恒为 null。
    df_hk_dim = repo.get_hk_instruments() if hk_symbols else pl.DataFrame()
    df_i = repo.get_instruments()
    shares_parts = [
        d.select(["symbol", "float_shares"]).unique(subset=["symbol"], keep="first")
        for d in (df_i, df_hk_dim)
        if not d.is_empty() and "float_shares" in d.columns
    ]
    if shares_parts:
        shares = (
            pl.concat(shares_parts, how="vertical_relaxed")
            .unique(subset=["symbol"], keep="first")
        )
        df = df.join(shares, on="symbol", how="left")
    name_map = _name_map_with_hk(repo, df["symbol"].to_list())
    df = df.with_columns(
        pl.col("symbol").replace_strict(name_map, default=None, return_dtype=pl.Utf8).alias("name")
    )

    # 标注资产类型: 前端据此渲染徽标/豁免板块筛选/分时列降级
    asset_map = {**{s: "etf" for s in etf_symbols}, **{s: "index" for s in index_symbols}}
    df = df.with_columns(
        pl.col("symbol").replace_strict(asset_map, default="stock", return_dtype=pl.Utf8).alias("asset_type")
    )

    # 定向补齐仅作缺失行回退，不把旧日K注入全市场实时快照。
    prepared_reader = getattr(repo, "get_prepared_daily", None)
    if callable(prepared_reader):
        parts = []
        for asset, group in (("stock", stock_symbols), ("etf", etf_symbols), ("index", index_symbols)):
            missing = df.filter(pl.col("symbol").is_in(group))
            if "close" in missing.columns:
                missing = missing.filter(pl.col("close").is_null())
            if missing.height:
                fallback = prepared_reader(asset, missing["symbol"].to_list())
                if isinstance(fallback, pl.DataFrame) and not fallback.is_empty():
                    parts.append(_latest_watchlist_rows(fallback, missing["symbol"].to_list()).with_columns(
                        pl.lit(asset).alias("asset_type"), pl.lit(True).alias("prepared_daily"),
                    ))
        if parts:
            prepared = pl.concat(parts, how="diagonal_relaxed")
            df = pl.concat([df.filter(~pl.col("symbol").is_in(prepared["symbol"].to_list())), prepared], how="diagonal_relaxed")
            # 回退行也由维表统一补名称/股本。
            df = df.with_columns(pl.col("symbol").replace_strict(name_map, default=None, return_dtype=pl.Utf8).alias("name"))

    # 选择内置需要的列
    keep = [c for c in _WATCHLIST_COLS + ["name", "float_shares", "asset_type", "prepared_daily"] if c in df.columns]
    # K 线保留引擎判定价（含容差、无价格限制日），展示列的跌停价稍后按昨收现算。
    df = df.select(*keep, daily_candle_events(df)) if include_events else df.select(keep)

    # 每行自带行情延时分钟数。港股免费源是**交易所授权的延时行情**, 属正常状态而非
    # 故障, 前端 QuoteDelayBadge 据此出中性色角标 (刻意不复用 QuoteFreshnessBadge —
    # 那套的 delayed 语义是「数据源坏了」)。A 股为 0 → 徽章不渲染。
    # 🔴 数值取自 rules_for(), 不在这里写字面量: 写死会在源侧调整延时后静默说谎。
    df = df.with_columns(
        pl.when(pl.col("symbol").is_in(hk_symbols))
        .then(pl.lit(rules_for(Market.HK).quote_delay_minutes))
        .otherwise(pl.lit(rules_for(Market.CN).quote_delay_minutes))
        .alias("quote_delay_minutes")
    )

    # 涨跌停价: 股票和 ETF 各自按报价日期与最小价位计算 (读时向量化现算, 不写回
    # enriched 存储); 指数与港股不显示涨跌停价, 置 null 由前端渲染 "—"。
    as_of_date = as_of if isinstance(as_of, date) else None
    if as_of_date is None and as_of:
        try:
            as_of_date = date.fromisoformat(str(as_of)[:10])
        except ValueError:
            as_of_date = None
    if {"symbol", "prev_close", "name", "asset_type"}.issubset(df.columns) and as_of_date is not None:
        quote_date = pl.col("date").cast(pl.Date, strict=False) if "date" in df.columns else pl.lit(None)
        fallback = pl.when(pl.col("asset_type") == "etf").then(pl.lit(etf_date)).otherwise(pl.lit(cache_date))
        pct = polars_price_limit_pct(
            pl.col("symbol"),
            pl.coalesce(quote_date, fallback.cast(pl.Date, strict=False), pl.lit(as_of_date)),
            polars_is_risk_warning_name(pl.col("name")),
        )
        # 🔴 港股排除: 港股无涨跌停制度, 而 polars_price_limit_pct 只认 A 股规则 ——
        # 拿它算 .HK 会得出一个「看起来对」的 ±10% 限价 (CONTRIBUTING §3 要拦的形状)。
        # 港股行限价列保持 null, 前端渲染 "—"。
        priced = (
            pl.col("asset_type").is_in(["stock", "etf"])
            & pl.col("prev_close").is_not_null()
            & ~pl.col("symbol").is_in(hk_symbols)
        )
        df = df.with_columns(
            pl.when(priced)
            .then(polars_limit_price(pl.col("prev_close"), pct, up=True, scale=polars_tick_scale()))
            .otherwise(None)
            .alias("limit_up_price"),
            pl.when(priced)
            .then(polars_limit_price(pl.col("prev_close"), pct, up=False, scale=polars_tick_scale()))
            .otherwise(None)
            .alias("limit_down_price"),
        )

    # 「加入日期」与「加入以来」— 与涨跌停价同为读时现算, 不落盘。只在这一处挂一次即
    # 覆盖 stock/etf/index 三分支。pct_since_added 为小数口径 (与 momentum_* 一致)。
    try:
        added_at_df = pl.DataFrame(
            {
                "symbol": symbols,
                # 旧 schema 迁移补的空串归一为 null, 前端只需判断一种「缺失」
                "added_at": [(r.get("added_at") or None) for r in entries],
            },
            schema={"symbol": pl.Utf8, "added_at": pl.Utf8},
        )
        with_base = df.join(added_at_df, on="symbol", how="left")
        # 基准价**分市场取数**: A 股走内存 enriched 历史缓存, 港股走独立的历史区间
        # 读取器 (get_hk_enriched_range, 只读已落盘的前复权 close)。两边口径一致
        # (基准日 <= 加入日、超窗降级 null), 但各读各的表 —— 混用会静默算错。
        # ETF/指数仍无基准价 (只有最新日缓存), 如实为 null, 前端渲染 "—"。
        added_dates = _added_dates_bj(entries)
        base_df = _added_base_closes(repo, added_dates, set(stock_symbols))
        if hk_symbols:
            # 仅当自选真的含港股才碰港股读取器: 纯 A 股用户不该付一次港股 scan
            base_hk = _added_base_closes_hk(repo, added_dates, hk_set)
            if not base_hk.is_empty():
                base_df = (
                    base_hk if base_df.is_empty()
                    else pl.concat([base_df, base_hk], how="diagonal_relaxed")
                )
        if base_df.is_empty():
            # 无基准价 (缓存冷 / 全为 ETF 或超窗): 整列降级为 null
            df = with_base.with_columns(pl.lit(None, dtype=pl.Float64).alias("pct_since_added"))
        else:
            # 整链算完再回绑 df, 异常时 df 保持原样
            df = (
                with_base.join(base_df, on="symbol", how="left")
                .with_columns(
                    pl.when(
                        pl.col("base_close").is_not_null()
                        & pl.col("base_close").is_finite()
                        & (pl.col("base_close") > 0)
                        & pl.col("close").is_not_null()
                    )
                    .then(pl.col("close") / pl.col("base_close") - 1.0)
                    .otherwise(None)
                    .alias("pct_since_added")
                )
                .drop("base_close")
            )
    except Exception as e:
        # 装饰列失败不得影响自选主表; 两列必须存在 (值可为 null), 否则前端排序/筛选静默失效
        logger.warning("自选加入日期/加入后涨跌幅计算跳过: %s", e, exc_info=True)
        df = df.with_columns(
            pl.lit(None, dtype=pl.Utf8).alias("added_at"),
            pl.lit(None, dtype=pl.Float64).alias("pct_since_added"),
        )

    # 动态 JOIN 扩展数据表
    ext_specs = _parse_ext_columns(ext_columns) if ext_columns else []
    if ext_specs:
        db = repo.store.db
        data_dir = repo.store.data_dir
        from app.api.ext_data import _read_ext_dataframe
        from app.services.ext_data import ExtConfigStore, collapse_ext_rows_at

        ext_store = ExtConfigStore(data_dir)
        configs = {c.id: c for c in ext_store.load_all()}

        for config_id, field_name, at in ext_specs:
            view_name = f"ext_{config_id}"
            ext_col_name = f"{config_id}__{field_name}"
            try:
                # 扩展时序数据必须只取最新分区；否则一个 symbol 会按历史分区数被 JOIN 放大。
                cfg = configs.get(config_id)
                if cfg:
                    ext_df, _ = _read_ext_dataframe(cfg, data_dir)
                else:
                    ext_df = pl.from_arrow(db.query(
                        f"SELECT symbol, {quote_ident(field_name)} FROM {view_name}"
                    ).arrow())
                if not ext_df.is_empty() and "symbol" in ext_df.columns:
                    time_field = cfg.pull.time_field if cfg and cfg.pull else None
                    # 收敛在 select 之前: 时间列被裁掉后 collapse 会静默回退末行
                    ext_df = (
                        collapse_ext_rows_at(ext_df, at, time_field)
                        .select(["symbol", field_name])
                        .rename({field_name: ext_col_name})
                    )
                    df = df.join(ext_df.select(["symbol", ext_col_name]), on="symbol", how="left")
            except Exception:
                # view 不存在或字段不存在，尝试直接读 parquet
                cfg = configs.get(config_id)
                if cfg:
                    try:
                        ext_df, _ = _read_ext_dataframe(cfg, data_dir)
                        if not ext_df.is_empty() and "symbol" in ext_df.columns and field_name in ext_df.columns:
                            ext_df = (
                                ext_df
                                .select(["symbol", field_name])
                                .unique(subset=["symbol"], keep="last")
                                .rename({field_name: ext_col_name})
                            )
                            df = df.join(ext_df, on="symbol", how="left")
                    except Exception as e2:
                        logger.debug("ext join fallback failed for %s.%s: %s", config_id, field_name, e2)

    # 最终输出也保证每标的一行，兼容旧名单或附加数据中的重复记录。
    df = df.unique(subset=["symbol"], keep="first", maintain_order=True)

    # sanitize NaN / Inf
    float_cols = [c for c in df.columns if df[c].dtype.is_float()]
    if float_cols:
        df = df.with_columns([
            pl.when(pl.col(c).is_nan() | pl.col(c).is_infinite())
              .then(None)
              .otherwise(pl.col(c))
              .alias(c)
            for c in float_cols
        ])

    # 按自选添加顺序（新加的在前）重排行
    order_map = {s: i for i, s in enumerate(symbols)}
    df = df.with_columns(pl.col("symbol").map_elements(lambda s: order_map.get(s, len(symbols)), return_dtype=pl.Int32).alias("_sort_order"))
    df = df.sort("_sort_order").drop("_sort_order")

    rows = df.to_dicts()
    from app.services.quote_freshness import QuoteFreshness

    freshness = QuoteFreshness.for_request(request)
    for row in rows:
        row["quote_freshness"] = freshness.describe(row)
    elapsed = (time.perf_counter() - t0) * 1000
    return {"rows": rows, "as_of": str(as_of) if as_of else None,
            "elapsed_ms": elapsed, "dates": quote_dates}


def _parse_ext_columns(ext_columns: str) -> list[tuple[str, str, str | None]]:
    """解析并去重扩展列；同一输出列存在歧义时返回 400。"""
    from app.services.ext_data import parse_ext_columns

    try:
        return parse_ext_columns(ext_columns)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
