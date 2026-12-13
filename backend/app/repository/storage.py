"""底层存储路径、原子写入与窗口工具函数。"""
from __future__ import annotations

import logging
import os
import time
from datetime import date
from pathlib import Path

import polars as pl

from app.market import Market, parse_market

logger = logging.getLogger(__name__)

# GH #480: 后台 warmup 因世代漂移被丢弃时的有界重建上限。
_ENRICHED_WARMUP_MAX_ATTEMPTS = 3
_ENRICHED_WARMUP_PUBLISH_WAIT_SECONDS = 5.0

# 盘中递推状态的最长窗口 (交易日): MA60 部分和 tail(59)、60 日动量 tail(60)
_LIVE_AGG_WINDOW_BARS = 60

# 港股 enriched 读时重算的预热窗 (日历天)。最长指标是 MA60/EMA60 ≈ 60 交易日
# ≈ 150 日历日。🔴 单标的 (:meth:`Repository.get_hk_daily`) 与全量最新日快照
# (:meth:`Repository.get_hk_enriched_latest`) **必须共用这一个常量**: 窗口一旦分叉,
# 自选列表那一行与详情抽屉最后一根蜡烛的 MA/MACD 就会给出两个都「看起来对」的值。
_HK_ENRICHED_WARMUP_DAYS = 150

# 港股 enriched **批量区间**读取 (:meth:`Repository.get_hk_enriched_range`) 的窗口上限
# (日历天), 对齐 A 股 enriched 历史缓存的 300 天窗。超限直接返回 None (fail-closed):
# 该读取器不做指标重算, 没有「必须凑够预热窗」的理由, 放任无界区间会让一次调用扫全表。
# 🔴 消费方 (如自选「加入后涨跌幅」) 必须共用这一个常量: 窗口分叉会让标的在一侧被
# 丢弃、另一侧被拒读, 表现为「看起来对」的 null。
_HK_ENRICHED_RANGE_MAX_DAYS = 300


def _parquet_view_sql(name: str, glob: str) -> str:
    # DuckDB cannot bind parameters in CREATE VIEW.
    literal = glob.replace("'", "''")
    return (
        f"CREATE OR REPLACE VIEW {name} AS "
        f"SELECT * FROM read_parquet('{literal}', union_by_name=true)"
    )

def replace_with_retry(src: Path, dst: Path, *, attempts: int = 10, delay_s: float = 0.5) -> None:
    """os.replace 的 Windows 读锁重试版。

    分区 parquet 的读端 (polars scan_parquet / DuckDB read_parquet 视图) 在扫描进行
    期间持有句柄; Windows 不允许替换"仍被读端打开"的目标文件 (PermissionError,
    WinError 5), Linux 的 inode 交换语义则无此限制。读端扫描通常亚秒级完成,
    短退避重试即可穿过并发读窗口; attempts 次仍被占用则原样抛出, 由上层记录失败。
    """
    last: PermissionError | None = None
    for i in range(attempts):
        try:
            src.replace(dst)
            if i:
                logger.info("parquet replace succeeded after %d blocked attempt(s): %s", i, dst)
            return
        except PermissionError as e:
            last = e
            if i == 0:
                logger.warning(
                    "parquet replace blocked by concurrent reader, retrying (total <= %.1fs): %s",
                    attempts * delay_s, dst,
                )
            if i < attempts - 1:
                time.sleep(delay_s)
    raise last  # type: ignore[misc]  # attempts >= 1 时 last 必已赋值

#: (market, asset_type) → (daily 目录名, enriched 目录名)。
#:
#: 港股走**独立目录** (方案 §4 闸3: 存储隔离)。物理分离后, A 股那 11 处
#: ``kline_daily/**/*.parquet`` 递归 glob 永远扫不到港股文件, 反之亦然 ——
#: 这比任何 ``if market == HK`` 分支都可靠: 分支会漏, 目录不会。
#:
#: 港股无 ETF (本仓 ETF 链路是 A 股场内基金专有), 因此 HK 只登记 stock/index。
#: 传 ``("HK", "etf")`` 会 KeyError —— 刻意的 fail-closed, 不静默回退到 A 股目录
#: (回退会让港股数据写进 A 股分区, 污染全市场统计且难以事后分离)。
_DIRNAMES: dict[Market, dict[str, tuple[str, str]]] = {
    Market.CN: {
        "stock": ("kline_daily", "kline_daily_enriched"),
        "etf": ("kline_etf_daily", "kline_etf_enriched"),
        "index": ("kline_index_daily", "kline_index_enriched"),
    },
    Market.HK: {
        "stock": ("kline_hk_daily", "kline_hk_enriched"),
        "index": ("kline_hk_index_daily", "kline_hk_index_enriched"),
    },
}


def _dirname(asset_type: str, market: object, *, enriched: bool) -> str:
    parsed = parse_market(market)
    if parsed is None:
        raise ValueError(f"未知市场: {market!r} (支持: {', '.join(m.value for m in Market)})")
    by_type = _DIRNAMES[parsed]
    if asset_type not in by_type:
        raise KeyError(
            f"市场 {parsed.value} 不支持 asset_type={asset_type!r} "
            f"(可用: {', '.join(sorted(by_type))})"
        )
    daily, enr = by_type[asset_type]
    return enr if enriched else daily


def enriched_dirname(asset_type: str, *, market: object = Market.CN) -> str:
    """(asset_type, market) → enriched parquet 目录名。ETF 走独立目录, 其余(stock)用日K enriched。

    ``market`` 仅关键字且默认 CN → 存量调用方无需改动, A 股目录名逐字不变。
    """
    return _dirname(asset_type, market, enriched=True)


def daily_dirname(asset_type: str, *, market: object = Market.CN) -> str:
    """(asset_type, market) → 日K parquet 目录名。``market`` 语义同 :func:`enriched_dirname`。"""
    return _dirname(asset_type, market, enriched=False)

def enriched_partition_dates(
    data_dir: Path, asset_type: str, start: date | None = None, end: date | None = None,
) -> list[date]:
    """枚举已发布策略行情文件的日期，不扫描行情行。"""
    dates: set[date] = set()
    for partition in (data_dir / enriched_dirname(asset_type)).glob("date=*"):
        try:
            day = date.fromisoformat(partition.name.removeprefix("date="))
        except ValueError:
            continue
        if (start is not None and day < start) or (end is not None and day > end):
            continue
        if (partition / "part.parquet").is_file():
            dates.add(day)
    return sorted(dates)

def _live_agg_window_start(dates: pl.Series, latest: date, calendar_start: date) -> date:
    """盘中递推历史窗口起点: 自然日起点与「最近 60 个交易日」起点取较早者。

    自然日 90 天通常含 62~65 个交易日, 但春节/国庆长假前后只有 57~59 个,
    tail(59)/tail(60) 会取到残缺窗口 (与 get_enriched_history 按交易日计数同理)。
    """
    trading = dates.filter(dates <= latest).unique().sort()
    if trading.len() >= _LIVE_AGG_WINDOW_BARS:
        return min(calendar_start, trading[-_LIVE_AGG_WINDOW_BARS])
    return calendar_start

def _last_available_rows(df: pl.DataFrame, cutoff: date) -> pl.DataFrame:
    """从已按 symbol/date 排序的数据中取每只标的最后一条有效状态。"""
    if df.is_empty():
        return df
    return (
        df.filter(pl.col("date") <= cutoff)
        .group_by("symbol", maintain_order=True)
        .last()
    )

def _read_concurrency_env() -> int:
    """DuckDB 并发读上限 (默认 3)。

    并发扫描各自持有缓冲, 上限过高会推高峰值内存 (#516 同因); 1 = 恢复
    完全串行的旧行为。
    """
    try:
        value = int(os.environ.get("TICK_DUCKDB_READ_CONCURRENCY", "3"))
    except ValueError:
        return 3
    return min(max(value, 1), 16)
