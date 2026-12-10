"""Repository 层(§7.4)。

数据分层:
  - DuckDB 视图: 冷查询(统计、元数据、用户自定义SQL)
  - Polars 缓存: 热路径(enriched 最新日 ~5500行 + instruments ~5500行)
  - Polars scan_parquet: 分钟K/历史日K (predicate pushdown)

缓存生命周期:
  - startup 时不加载(数据可能为空)
  - pipeline 完成后调用 refresh_cache()
  - 服务层通过 get_enriched_latest() / get_instruments() 获取缓存
"""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path

import duckdb
import polars as pl

from app.config import settings
from app.enriched_generation import (
    EnrichedGenerationSnapshot,
    EnrichedGenerationUnavailableError,
    EnrichedPublication,
    bump_enriched_generation,
    enriched_publication_incomplete,
    get_enriched_generation,
    get_enriched_generation_snapshot,
)
from app.market import Market, parse_market
from app.market_time import CN_TZ, cn_today
from app.parquet import ENRICHED_STORAGE_SCHEMA, parquet_glob, scan_daily_parquet, scan_enriched_parquet
from app.polars_guard import guarded_collect
from app.services.minute_adjust import apply_minute_adjustment, minute_basis_is_raw
from app.startup_diagnostics import startup_phase

logger = logging.getLogger(__name__)

# GH #480: 后台 warmup 因世代漂移被丢弃时的有界重建上限。compute 窗口长达
# 数十秒, 启动期与 quote 实时刷新的 commit 撞车后若不重建, 历史缓存长期
# 为空, K 线接口逐请求现算指标。仅 warmup 线程用, 同步/懒加载路径单次。
_ENRICHED_WARMUP_MAX_ATTEMPTS = 3
_ENRICHED_WARMUP_PUBLISH_WAIT_SECONDS = 5.0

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
                    attempts * delay_s,
                    dst,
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


# 盘中递推状态的最长窗口 (交易日): MA60 部分和 tail(59)、60 日动量 tail(60)
_LIVE_AGG_WINDOW_BARS = 60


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
    return df.filter(pl.col("date") <= cutoff).group_by("symbol", maintain_order=True).last()


class DataStore:
    """唯一的存储入口 — 进程启动时创建。"""

    def __init__(self, data_dir: Path | None = None, *, defer_database: bool = False) -> None:
        self.data_dir = Path(data_dir or settings.data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)

        # 一次性数据迁移: 旧桌面版把数据放在 exe 同级的兄弟目录 TickFlowStockPanel_Data/,
        # 新版改为 {app}/data/。老用户首次启动时自动把旧数据搬过来, 无感升级。
        with startup_phase(logger, "legacy data migration"):
            self._migrate_legacy_data_dir()

        # 关键子目录(§7.2)
        for sub in (
            "kline_daily",
            "kline_daily_enriched",
            "kline_index_daily",
            "kline_index_enriched",
            "kline_etf_daily",
            "kline_etf_enriched",
            "kline_etf_minute",
            "kline_minute",
            "adj_factor",
            "adj_factor_etf",
            "financials",
            "instruments",
            "instruments_index",
            "instruments_etf",
            "instruments_ext",
            "kline_ext",
            "pools",
            "backtest_results",
            "screener_results",
            "ai_cache",
            "user_data",
            "depth5",
            # ---- 港股独立目录 (方案 §4 闸3: 存储隔离) ----
            # 与 A 股物理分离: A 股那 11 处 kline_daily/**/*.parquet 递归 glob
            # 扫不到这里, 反之亦然。目录级隔离比 if market 分支可靠 —— 分支会漏。
            "instruments_hk",
            "kline_hk_daily",
            "kline_hk_enriched",
            "kline_hk_index_daily",
            "kline_hk_index_enriched",
            "adj_factor_hk",
            "financials_hk",
        ):
            (self.data_dir / sub).mkdir(parents=True, exist_ok=True)

        # 财务数据子目录
        for sub in ("metrics", "income", "balance_sheet", "cash_flow", "shares"):
            (self.data_dir / "financials" / sub).mkdir(parents=True, exist_ok=True)

        # 港股财务子目录 (与 A 股 financials/ 物理分离, 同闸3 隔离原则)
        # 表名与 app.services.financial_sync_hk.HK_FINANCIAL_TABLES 保持一致;
        # 此处内联而非跨层导入, 与上面 A 股财务子目录的写法一致。
        for sub in ("main_indicator", "income", "balance"):
            (self.data_dir / "financials_hk" / sub).mkdir(parents=True, exist_ok=True)

        self._db_lock = threading.Lock()
        self._db = None if defer_database else self._open_database()

    def _open_database(self) -> duckdb.DuckDBPyConnection:
        # DuckDB 内存模式 — 不建 .db 文件(§7.1)
        with startup_phase(logger, "DuckDB connection"):
            db = duckdb.connect(database=":memory:")
        try:
            with startup_phase(logger, "DuckDB view registration"):
                self._register_views(db)
        except BaseException:
            db.close()
            raise
        return db

    @property
    def db(self) -> duckdb.DuckDBPyConnection:
        if self._db is None:
            with self._db_lock:
                if self._db is None:
                    self._db = self._open_database()
        return self._db

    def close(self) -> None:
        with self._db_lock:
            if self._db is not None:
                self._db.close()

    def _migrate_legacy_data_dir(self) -> None:
        """Compatibility entry for frozen workers and callers outside desktop.main."""
        from app.services.data_dir_upgrade import recover_desktop_data

        recover_desktop_data(self.data_dir)

    def _register_views(self, db: duckdb.DuckDBPyConnection) -> None:
        """把 Parquet 目录挂载为 DuckDB 视图(§7.3)。"""
        views = {
            name: parquet_glob(self.data_dir / name)
            for name in (
                "kline_daily", "kline_index_daily", "kline_index_enriched", "kline_etf_daily",
                "kline_etf_enriched", "kline_etf_minute", "kline_minute", "adj_factor",
                "adj_factor_etf", "instruments", "instruments_index", "instruments_etf",
                "instruments_ext", "kline_ext", "depth5",
                # ---- 港股视图 (独立命名, 不与 A 股视图 UNION; 方案 §4 闸3) ----
                # 视图名与目录名一致 (A 股有 kline_daily_enriched→kline_enriched 的历史
                # 改名, 港股不沿用该特例, 避免「视图名与目录名对不上」的排查成本)。
                "instruments_hk", "kline_hk_daily", "kline_hk_enriched",
                "kline_hk_index_daily", "kline_hk_index_enriched", "adj_factor_hk",
            )
        }
        views["kline_enriched"] = parquet_glob(self.data_dir / "kline_daily_enriched")
        views.update({
            f"financials_{table}": parquet_glob(self.data_dir / "financials" / table, "*.parquet")
            for table in ("metrics", "income", "balance_sheet", "cash_flow", "shares")
        })
        for name, glob in views.items():
            try:
                with startup_phase(logger, f"DuckDB view {name}"):
                    db.execute(_parquet_view_sql(name, glob))
            except Exception:  # noqa: BLE001
                # 空数据目录(首次启动)或权限问题时 DuckDB 会抛 IOException;
                # 跨版本/平台也可能抛 CatalogException 等。空目录缺视图不影响启动
                # (后续同步写入数据后会重新刷新视图),这里一律降级为 debug 日志。
                logger.debug("view registration skipped: %s", name)
        with startup_phase(logger, "unified DuckDB views"):
            self._register_unified_views(db)

    def _has_parquet(self, subdir: str) -> bool:
        return any((self.data_dir / subdir).rglob("*.parquet"))

    def _register_unified_views(self, con=None) -> None:
        """Register optional all-asset views when their backing parquet exists.

        Physical storage remains split for performance and compatibility. These
        views are convenience read models for new APIs/features. 运行期调用方
        传独立 cursor (rebuild_views/refresh_index_views), 初始化走根连接。
        """
        db = con if con is not None else self.db
        daily_parts: list[str] = []
        enriched_parts: list[str] = []
        minute_parts: list[str] = []
        inst_parts: list[str] = []

        if self._has_parquet("kline_daily"):
            daily_parts.append("""
                SELECT symbol, date, open, high, low, close, volume, amount,
                       'stock' AS asset_type, 'tickflow' AS source
                FROM kline_daily
            """)
        if self._has_parquet("kline_index_daily"):
            daily_parts.append("""
                SELECT symbol, date, open, high, low, close, volume, amount,
                       'index' AS asset_type, 'tickflow' AS source
                FROM kline_index_daily
            """)
        if self._has_parquet("kline_etf_daily"):
            daily_parts.append("""
                SELECT symbol, date, open, high, low, close, volume, amount,
                       'etf' AS asset_type, 'tickflow' AS source
                FROM kline_etf_daily
            """)

        if self._has_parquet("kline_daily_enriched"):
            enriched_parts.append(
                "SELECT *, 'stock' AS asset_type, 'tickflow' AS source FROM kline_enriched"
            )
        if self._has_parquet("kline_index_enriched"):
            enriched_parts.append(
                "SELECT *, 'index' AS asset_type, 'tickflow' AS source FROM kline_index_enriched"
            )
        if self._has_parquet("kline_etf_enriched"):
            enriched_parts.append(
                "SELECT *, 'etf' AS asset_type, 'tickflow' AS source FROM kline_etf_enriched"
            )

        if self._has_parquet("kline_minute"):
            minute_parts.append("""
                SELECT symbol, datetime, open, high, low, close, volume, amount,
                       'stock' AS asset_type, 'tickflow' AS source
                FROM kline_minute
            """)
        if self._has_parquet("kline_etf_minute"):
            minute_parts.append("""
                SELECT symbol, datetime, open, high, low, close, volume, amount,
                       'etf' AS asset_type, 'tickflow' AS source
                FROM kline_etf_minute
            """)

        if self._has_parquet("instruments"):
            inst_parts.append("""
                SELECT symbol, name, code, exchange, 'stock' AS asset_type, 'tickflow' AS source
                FROM instruments
            """)
        if self._has_parquet("instruments_index"):
            inst_parts.append("""
                SELECT symbol, name, code, NULL AS exchange, 'index' AS asset_type, 'tickflow' AS source
                FROM instruments_index
                WHERE coalesce(asset_type, 'index') != 'etf'
            """)
        if self._has_parquet("instruments_etf"):
            inst_parts.append("""
                SELECT symbol, name, code, NULL AS exchange, 'etf' AS asset_type, 'tickflow' AS source
                FROM instruments_etf
            """)

        unions = {
            "kline_daily_all": daily_parts,
            "kline_enriched_all": enriched_parts,
            "kline_minute_all": minute_parts,
            "instruments_all": inst_parts,
        }
        for name, parts in unions.items():
            if not parts:
                continue
            try:
                db.execute(f"CREATE OR REPLACE VIEW {name} AS " + " UNION ALL BY NAME ".join(parts))
            except Exception as e:  # noqa: BLE001
                logger.debug("unified view %s skipped: %s", name, e)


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


class KlineRepository:
    """日 K / 分钟 K 的读写入口。"""

    def __init__(self, store: DataStore) -> None:
        self.store = store
        # DuckDB 读并发: cursor() 即同一内存库实例的独立连接 (MVCC 快照隔离,
        # 1.5.3 实测并发读+换视图零异常)。用信号量限制同时进行的扫描数, 取代
        # 原全局互斥 —— 同步期的长查询 (全视图扫描) 不再把交互读堵到超时。
        self._read_limiter = threading.Semaphore(_read_concurrency_env())
        # DDL (视图重建) 互斥: 并发 CREATE OR REPLACE VIEW 同名视图会抛
        # Catalog write-write conflict (1.5.3 实测), 必须串行; 与读不互斥。
        self._ddl_lock = threading.RLock()
        # 根连接运行期只作连接工厂, 不直接执行 SQL (跨线程共用一个
        # Connection 对象没有契约保证, cursor 各自独立)
        self._cursor_lock = threading.Lock()
        # 序列化 parquet 分区的读-改-写: 实时轮询线程、手动 refresh、盘后管道
        # 可能并发 merge/flush 同一分区文件, 无锁会互相覆盖丢数据
        self._write_lock = threading.Lock()
        # 自选/详情定向补齐的最新行。只供展示回退，不能混入全市场当日策略快照。
        self._prepared_daily_lock = threading.Lock()
        self._prepared_daily: OrderedDict = OrderedDict()

        # ---- Polars 缓存 ----
        self._enriched_cache: pl.DataFrame | None = None  # 最新一天 (~5500行)
        self._enriched_cache_date: date | None = None
        self._live_agg_cache: pl.DataFrame | None = None  # 预计算聚合表 (~5500行)
        self._live_agg_cache_date: date | None = None
        self._live_agg_check_date: date | None = None  # 上次跨日校验时的 today (快路径节流)
        self._instruments_cache: pl.DataFrame | None = None
        self._name_map_cache: dict[str, str] | None = None
        self._historical_shares_cache: pl.DataFrame | None = None
        self._historical_shares_mtime_ns: int | None = None
        # 港股维表缓存 (mtime 失效, 与 historical_shares 同款)。读时重算换手率要用,
        # 而详情抽屉每个行情 tick 调一次日K接口 —— 不做缓存会把轮询变成磁盘 IO 热点。
        self._hk_instruments_cache: pl.DataFrame | None = None
        self._hk_instruments_mtime_ns: int | None = None
        # 完整 enriched 历史 (含所有指标, 供 filter_history 策略使用)
        self._enriched_history_cache: pl.DataFrame | None = None  # ~100万行
        self._enriched_history_start: date | None = None
        self._enriched_history_generation: str | None = None
        self._enriched_history_snapshot: tuple[pl.DataFrame, EnrichedGenerationSnapshot] | None = None
        self._index_instruments_cache: pl.DataFrame | None = None
        self._etf_enriched_cache: pl.DataFrame | None = None
        self._etf_enriched_cache_date: date | None = None
        self._etf_live_agg_cache: pl.DataFrame | None = None
        self._etf_live_agg_cache_date: date | None = None
        self._etf_instruments_cache: pl.DataFrame | None = None
        # symbol 集合 memo (随对应 instruments 缓存失效): 供每请求资产分流用
        self._index_symbol_set_cache: set[str] | None = None
        self._etf_symbol_set_cache: set[str] | None = None
        self._index_enriched_cache: pl.DataFrame | None = None
        self._index_enriched_cache_date: date | None = None
        # 港股 enriched「最新日全量快照」缓存。与 A 股 _enriched_cache 刻意**分开**:
        # ① 港股没有实时行情注入/世代快照那套机械 (只有显式同步落盘的数据);
        # ② 指标口径不同 (volume 单位按「股」、限价列恒 null), 混进同一张缓存会让
        #    A 股消费方读到港股行 —— 正是 CONTRIBUTING §3 的「看起来对但错」。
        self._hk_enriched_cache: pl.DataFrame | None = None
        self._hk_enriched_cache_date: date | None = None
        # 港股 enriched 批量区间的**单条目**结果缓存 (见 get_hk_enriched_range)。
        # 自选端点在行情 tick 上每拍调一次, 不缓存就是每拍一次磁盘 scan。
        # 🔴 (key, frame) 必须作为**一个元组一次赋值**: 分两步写 key 和帧, 并发读者
        # 会在两步之间命中「新 key + 旧帧」, 拿到**另一个窗口**的数据。
        # None 表示从未读过; 帧可以是 None (超窗/无数据也缓存, 避免每拍重试)。
        self._hk_enriched_range_snapshot: tuple[
            tuple[date, date, tuple[str, ...], tuple[str, ...]], pl.DataFrame | None
        ] | None = None

        # ---- enriched 后台预热 ----
        # 启动时 compute_indicators (107万行, 低配机 50s+) 移出 lifespan 关键路径,
        # 推到 daemon 线程异步完成。预热期间 get_enriched_latest / get_live_agg
        # 返回空表 (上层优雅降级), 不触发同步重算 (否则会抵消异步化收益)。
        self._enriched_warming: bool = False
        self._warmup_thread: threading.Thread | None = None
        self._warmup_lock = threading.Lock()
        # 预热完成后的回调 (lifespan 注入, 用于设置 app.state.indicators_ready)
        self._on_warmup_done: Callable[[], None] | None = None
        # parquet/instruments 同步刷新完成后的轻量回调；用于调度派生缓存预热。
        self._on_refresh_done: Callable[[], None] | None = None

        # parquet glob 路径
        self._enriched_glob = parquet_glob(store.data_dir / "kline_daily_enriched")
        self._index_enriched_glob = parquet_glob(store.data_dir / "kline_index_enriched")
        self._etf_enriched_glob = parquet_glob(store.data_dir / "kline_etf_enriched")
        self._inst_glob = parquet_glob(store.data_dir / "instruments")
        self._index_inst_glob = parquet_glob(store.data_dir / "instruments_index")
        self._etf_inst_glob = parquet_glob(store.data_dir / "instruments_etf")
        # 港股 glob 经 enriched_dirname/daily_dirname 查 _DIRNAMES 得出, **不写字面量**
        # —— 「港股落哪个目录」只允许 _DIRNAMES 一处定义 (见该表注释)。
        self._hk_enriched_glob = parquet_glob(
            store.data_dir / enriched_dirname("stock", market=Market.HK)
        )
        self._hk_daily_glob = parquet_glob(
            store.data_dir / daily_dirname("stock", market=Market.HK)
        )

    @property
    def db(self) -> duckdb.DuckDBPyConnection:
        return self.store.db

    def _new_cursor(self):
        """从根连接复制一个独立连接 (共享同一库实例, 创建开销极低)。"""
        with self._cursor_lock:
            return self.db.cursor()

    def execute_all(self, sql: str, params: list | None = None) -> list[tuple]:
        """并发安全的 SELECT → fetchall。

        cursor 是同一库实例的独立连接: 读与读并发、读与视图重建并发 (MVCC,
        运行中的查询继续用旧定义) 均安全; _read_limiter 只限制同时扫描数。
        """
        with self._read_limiter:
            cursor = self._new_cursor()
            try:
                return cursor.execute(sql, params or []).fetchall()
            finally:
                cursor.close()

    def execute_one(self, sql: str, params: list | None = None) -> tuple | None:
        """并发安全的 SELECT → fetchone。"""
        with self._read_limiter:
            cursor = self._new_cursor()
            try:
                return cursor.execute(sql, params or []).fetchone()
            finally:
                cursor.close()

    def refresh_view(self, name: str, glob: str) -> bool:
        """重建指向 parquet glob 的视图 (创建时绑定文件结构, 不读取全部数据行)。

        运行期所有视图重建必须走此方法, 不得直连 db.execute:
        - 并发重建同名视图抛 Catalog write-write conflict (1.5.3 实测),
          _ddl_lock 内互斥, 也修复了旧代码两处同步路径同时刷视图的静默失败;
        - 与读不互斥 (MVCC), 换视图期间查询不中断。
        """
        if not name.isidentifier():
            logger.warning("refresh view rejected, invalid name: %r", name)
            return False
        with self._ddl_lock:
            cursor = self._new_cursor()
            try:
                cursor.execute(_parquet_view_sql(name, glob))
                return True
            except Exception as e:  # noqa: BLE001 — 空目录/权限问题降级为警告, 与既有刷新行为一致
                logger.warning("refresh view %s failed: %s", name, e)
                return False
            finally:
                cursor.close()

    # ================================================================
    # Polars 缓存管理
    # ================================================================

    def refresh_cache(self, background: bool = False) -> None:
        """刷新 Polars 缓存。在 pipeline 完成后、服务启动时调用。

        background=True (启动时): instruments/index/ETF 同步刷新 (毫秒级),
        enriched 的重计算 (compute_indicators, 107万行) 推到 daemon 线程,
        不阻塞 FastAPI lifespan。预热期间上层走空表降级。
        background=False (盘后管道/手动刷新): 全部同步, 保证数据即时一致。
        """
        started = time.perf_counter()
        logger.info("cache refresh start (background=%s)", background)

        step = time.perf_counter()
        logger.info("cache refresh step start: instruments")
        self._refresh_instruments()
        logger.info("cache refresh step done: instruments (%.2fs)", time.perf_counter() - step)

        step = time.perf_counter()
        logger.info("cache refresh step start: index instruments")
        self._refresh_index_instruments()
        logger.info(
            "cache refresh step done: index instruments (%.2fs)", time.perf_counter() - step
        )

        step = time.perf_counter()
        logger.info("cache refresh step start: ETF instruments")
        self._refresh_etf_instruments()
        logger.info("cache refresh step done: ETF instruments (%.2fs)", time.perf_counter() - step)

        # ETF enriched 只失效不重建: 下次访问时按新数据懒加载,
        # 避免自选无 ETF 的用户在管道后白付全量重算成本
        self._etf_enriched_cache = None
        self._etf_enriched_cache_date = None
        # 指数 enriched 同样只失效不重建 (懒加载)
        self._index_enriched_cache = None
        self._index_enriched_cache_date = None
        # 港股 enriched 最新日快照同理 (没有港股自选的用户不该白付全量重算)
        self.invalidate_hk_enriched()

        if background:
            logger.info("cache refresh: enriched 推后台线程预热")
            self._start_enriched_warmup()
        else:
            step = time.perf_counter()
            logger.info("cache refresh step start: enriched")
            self._refresh_enriched()
            logger.info("cache refresh step done: enriched (%.2fs)", time.perf_counter() - step)
            self._notify_refresh_done()

        logger.info("cache refresh done (%.2fs)", time.perf_counter() - started)

    def _start_enriched_warmup(self) -> None:
        """启动后台 daemon 线程预热 enriched 缓存 (compute_indicators)。

        仿 QuoteService 的线程模式: 设 warming 标志 → 起 daemon → 完成后清标志 +
        触发回调。重复调用时若已有线程在跑则跳过 (避免重复预热)。
        预热走 _warmup_enriched: 世代漂移导致丢弃时有界重建 (GH #480),
        同步/懒加载路径仍走单次 _refresh_enriched, 不阻塞 HTTP。
        """
        with self._warmup_lock:
            if self._enriched_warming:
                logger.info("enriched warmup already in progress, skip")
                return
            self._enriched_warming = True

        def _warmup() -> None:
            t0 = time.perf_counter()
            try:
                logger.info("enriched warmup thread started")
                self._warmup_enriched()
                logger.info("enriched warmup thread done (%.1fs)", time.perf_counter() - t0)
                self._notify_refresh_done()
            except Exception:  # noqa: BLE001
                logger.exception("enriched warmup thread failed")
            finally:
                with self._warmup_lock:
                    self._enriched_warming = False
                cb = self._on_warmup_done
                if cb is not None:
                    try:
                        cb()
                    except Exception:  # noqa: BLE001
                        logger.warning("enriched warmup callback failed", exc_info=True)

        self._warmup_thread = threading.Thread(
            target=_warmup,
            name="enriched-warmup",
            daemon=True,
        )
        self._warmup_thread.start()

    def _notify_refresh_done(self) -> None:
        callback = self._on_refresh_done
        if callback is None:
            return
        try:
            callback()
        except Exception:  # noqa: BLE001
            logger.warning("repository refresh callback failed", exc_info=True)

    @property
    def enriched_ready(self) -> bool:
        """enriched 缓存是否已就绪 (非 None 且不在后台预热中)。"""
        return (
            not self._enriched_warming
            and self._enriched_cache is not None
            and self._live_agg_cache is not None
        )

    def clear_cache(self) -> None:
        """清空所有 Polars 内存缓存。

        与 refresh_cache 的区别: refresh_cache 在磁盘无数据时会提前 return,
        导致内存里的旧缓存残留 (clear 数据后看板仍显示旧数据的根因)。
        本方法无条件清空, 供清除数据/重置场景调用。
        """
        with self._prepared_daily_lock:
            self._prepared_daily.clear()
        self._enriched_cache = None
        self._enriched_cache_date = None
        self._enriched_history_cache = None
        self._enriched_history_start = None
        self._enriched_history_generation = None
        self._enriched_history_snapshot = None
        self._live_agg_cache = None
        self._live_agg_cache_date = None
        self._live_agg_check_date = None
        self._instruments_cache = None
        self._index_instruments_cache = None
        self._etf_enriched_cache = None
        self._etf_enriched_cache_date = None
        self._etf_live_agg_cache = None
        self._etf_live_agg_cache_date = None
        self._etf_instruments_cache = None
        self._index_symbol_set_cache = None
        self._etf_symbol_set_cache = None
        self._name_map_cache = None
        self._index_enriched_cache = None
        self._index_enriched_cache_date = None
        # 走同一个失效入口: 港股侧有快照与区间两份缓存, 分散赋值必漏其一
        self.invalidate_hk_enriched()

    def _refresh_enriched(self) -> bool:
        """刷新 enriched 内存缓存。返回 True 表示因数据换代被丢弃、可重试。

        返回 False 覆盖两种情形: 成功建成, 或非换代失败 (不重试, 保持降级)。
        现有调用方均不读返回值, 行为不变; 仅后台 warmup 线程用返回值做有界重建。
        """
        from app.services.heavy_job_limiter import shared_heavy_job_limiter

        with shared_heavy_job_limiter.slot("exclusive"):
            try:
                self._refresh_enriched_impl()
            except EnrichedGenerationUnavailableError as e:
                logger.warning("enriched 历史缓存因数据换代被丢弃 (可重试): %s", e)
                return True
            except Exception as e:  # noqa: BLE001
                logger.warning("enriched 缓存刷新失败: %s", e)
                return False
        return False

    def _warmup_enriched(self) -> None:
        """仅后台预热线程调用: 世代漂移导致丢弃时以新世代有界重建。

        warmup 的 compute 窗口长达数十秒, 启动期与 quote 实时刷新的 commit
        撞车概率高; 丢弃后不重建会把缓存长期留冷, K 线接口逐请求现算指标
        (GH #480)。每轮重新捕获世代、各自仍 fail-closed; 发布未完成时短暂
        等待再试; 超过上限则放弃并保持冷缓存降级 (非无限重读)。
        """
        for attempt in range(_ENRICHED_WARMUP_MAX_ATTEMPTS):
            if attempt and enriched_publication_incomplete(self.store.data_dir, "stock"):
                time.sleep(_ENRICHED_WARMUP_PUBLISH_WAIT_SECONDS)
            if not self._refresh_enriched():
                return
        logger.warning(
            "enriched 历史缓存预热因持续换代被丢弃, %d 轮后放弃 (保持冷缓存降级)",
            _ENRICHED_WARMUP_MAX_ATTEMPTS,
        )

    def _refresh_enriched_impl(self) -> None:
        """从 parquet 加载 enriched 最新日到内存 + 构建聚合表。

        enriched parquet 仅存 14 列基础数据。启动时读入历史数据并即时计算完整指标，
        将结果缓存在内存中供各服务使用。

        优化: 扩大历史读取范围, 同时缓存完整历史 (含指标), 供 filter_history 策略直接复用。
        """
        try:
            started = time.perf_counter()
            refresh_snapshot = self.get_enriched_generation_snapshot("stock")
            refresh_generation = refresh_snapshot.generation
            logger.info("enriched refresh start")

            step = time.perf_counter()
            logger.info("enriched refresh step start: latest date")
            latest = self._latest_enriched_date_duckdb()
            logger.info(
                "enriched refresh step done: latest date=%s (%.2fs)",
                latest,
                time.perf_counter() - step,
            )
            if not latest:
                # 磁盘已无数据: 必须清空内存缓存, 否则旧数据会残留
                # (清数据后看板仍显示旧数据的根因)
                self.clear_cache()
                logger.info(
                    "enriched refresh skipped: no latest date (%.2fs)",
                    time.perf_counter() - started,
                )
                return

            # Step 1: 直接读最新日期的分区文件 (仅 14 列)
            enriched_dir = self.store.data_dir / "kline_daily_enriched"
            ds = latest.isoformat() if hasattr(latest, "isoformat") else str(latest)
            target_parquet = enriched_dir / f"date={ds}" / "part.parquet"

            if not target_parquet.exists():
                logger.info(
                    "enriched refresh skipped: %s not found (%.2fs)",
                    target_parquet,
                    time.perf_counter() - started,
                )
                return

            step = time.perf_counter()
            logger.info("enriched refresh step start: read latest parquet %s", target_parquet)
            df_latest = pl.read_parquet(target_parquet, glob=False)
            logger.info(
                "enriched refresh step done: read latest parquet rows=%d (%.2fs)",
                len(df_latest),
                time.perf_counter() - step,
            )
            if df_latest.is_empty():
                logger.info(
                    "enriched refresh skipped: latest parquet empty (%.2fs)",
                    time.perf_counter() - started,
                )
                return

            # Step 2: 读近 300 天 14 列数据 → compute → filter(latest) → 缓存
            # 300 日历天 ≈ 210 交易日, 覆盖 filter_history 最大 lookback(90) + warmup(60)
            try:
                from datetime import timedelta

                from app.indicators.pipeline import compute_enriched_history_window

                start_full = latest - timedelta(days=300)
                lf = (
                    scan_enriched_parquet(self._enriched_glob)
                    .filter(pl.col("date") >= start_full)
                    .sort(["symbol", "date"])
                )
                lf_cols = set(lf.collect_schema().names())
                # 换手率/连板是存储列: 必须随行透传, 无 instruments 无从重算时
                # 历史帧仍可用 (有 instruments 时由 compute_limit_signals 重算);
                # 按扫描 schema 筛选而非仅看最新日分区, 避免最新日缺列拖累历史分区 (#622)
                read_cols = [c for c in ["symbol", "date", "open", "high", "low", "close",
                                         "volume", "amount", "quote_ts", "raw_close", "raw_high", "raw_low",
                                         "turnover_rate", "consecutive_limit_ups", "consecutive_limit_downs"]
                             if c in lf_cols]

                step = time.perf_counter()
                logger.info("enriched refresh step start: collect history from %s", start_full)
                df_hist = guarded_collect(lf.select(read_cols), priority="background")
                logger.info(
                    "enriched refresh step done: collect history rows=%d (%.2fs)",
                    len(df_hist),
                    time.perf_counter() - step,
                )
                if not df_hist.is_empty():
                    # clear_cache() 会连 instruments 一起清掉, 而本方法也会被懒加载路径
                    # 直接触发 (不经 refresh_cache): 必须先加载, 否则历史帧缺涨停价/
                    # 连板/换手率等列, 引用方报缺列或静默返回空。
                    if self._instruments_cache is None:
                        self._refresh_instruments()
                    instruments = (
                        self._instruments_cache
                        if self._instruments_cache is not None
                        else pl.DataFrame()
                    )

                    # 分批计算并关联元数据, 保留完整历史, 限制宽表临时副本。
                    step = time.perf_counter()
                    logger.info("enriched refresh step start: compute window (batched)")
                    df_full = compute_enriched_history_window(
                        df_hist,
                        self.store.data_dir,
                        instruments=instruments,
                        historical_shares=(
                            self.get_historical_shares()
                            if instruments is not None and not instruments.is_empty()
                            else None
                        ),
                        include_instrument_metadata=True,
                    )
                    del df_hist
                    logger.info(
                        "enriched refresh step done: compute window rows=%d (%.2fs)",
                        len(df_full),
                        time.perf_counter() - step,
                    )

                    # 缓存完整历史 (含指标+必要基础信息) 供 filter_history/backtest 直接复用
                    if self.get_matrix_data_generation("stock") != refresh_generation:
                        raise EnrichedGenerationUnavailableError(
                            "enriched data changed while refreshing its history cache"
                        )
                    self._enriched_history_cache = df_full
                    self._enriched_history_start = df_full["date"].min()
                    self._enriched_history_generation = refresh_generation
                    self._enriched_history_snapshot = (df_full, refresh_snapshot)
                    logger.info(
                        "enriched 历史缓存: %d rows, %s ~ %s",
                        len(df_full),
                        self._enriched_history_start,
                        latest,
                    )

                    # 只取最新一天作为 enriched_cache
                    df_today = df_full.filter(pl.col("date") == latest)
                    if not df_today.is_empty():
                        self._enriched_cache = df_today
                        self._enriched_cache_date = latest
                        # 构建盘中递推基准: 若最新分区是今天的实时盘中数据,
                        # 递推状态必须停在上一交易日, 不能把今天作为“昨日”。
                        step = time.perf_counter()
                        logger.info("enriched refresh step start: build live agg")
                        self._build_live_agg(self._live_agg_baseline_date(latest))
                        logger.info(
                            "enriched refresh step done: build live agg (%.2fs)",
                            time.perf_counter() - step,
                        )
                        repaired_today = self._restore_missing_latest_rows(
                            latest,
                            df_today,
                            df_full,
                        )
                        if len(repaired_today) > len(df_today):
                            df_full = pl.concat(
                                [df_full.filter(pl.col("date") != latest), repaired_today],
                                how="diagonal_relaxed",
                            ).sort(["symbol", "date"])
                            self._enriched_history_cache = df_full
                            self._enriched_history_snapshot = (df_full, refresh_snapshot)
                            self._enriched_cache = repaired_today
                            df_today = repaired_today
                        logger.info(
                            "enriched 缓存已计算: %d 只, 日期 %s (即时计算)", len(df_today), latest
                        )
                        logger.info("enriched refresh done (%.2fs)", time.perf_counter() - started)
                        return
            except EnrichedGenerationUnavailableError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning("enriched 即时计算失败, 使用原始 14 列缓存: %s", e)

            # 降级: 直接使用 14 列数据 + 构建 live_agg
            self._enriched_cache = df_latest
            self._enriched_cache_date = latest
            step = time.perf_counter()
            logger.info("enriched refresh fallback step start: build live agg")
            self._build_live_agg(self._live_agg_baseline_date(latest))
            logger.info(
                "enriched refresh fallback step done: build live agg (%.2fs)",
                time.perf_counter() - step,
            )

            logger.info("enriched 缓存已加载: %d 只, 日期 %s", len(df_latest), latest)
            logger.info("enriched refresh done fallback (%.2fs)", time.perf_counter() - started)
        except EnrichedGenerationUnavailableError:
            # 换代丢弃上抛给 _refresh_enriched: 后台 warmup 可重试, 同步路径记 warning 降级
            raise

    def _restore_missing_latest_rows(
        self,
        latest: date,
        df_today: pl.DataFrame,
        history: pl.DataFrame,
    ) -> pl.DataFrame:
        """用同日原始日K补齐旧实时快照漏写的正常成交股票。"""
        if self._live_agg_cache is None or self._live_agg_cache.is_empty():
            return df_today
        daily_path = (
            self.store.data_dir / "kline_daily" / f"date={latest.isoformat()}" / "part.parquet"
        )
        if not daily_path.exists():
            return df_today

        try:
            from app.indicators.pipeline import compute_enriched_today, filter_halt_days

            daily = filter_halt_days(pl.read_parquet(daily_path, glob=False))
            missing = daily.join(
                df_today.select("symbol").unique(),
                on="symbol",
                how="anti",
            )
            if missing.is_empty():
                return df_today

            missing_symbols = missing.select("symbol").unique()
            previous = history.filter(pl.col("date") < latest).join(
                missing_symbols,
                on="symbol",
                how="semi",
            )
            if not previous.is_empty():
                previous = _last_available_rows(previous, latest)
            recovered = compute_enriched_today(
                self._live_agg_cache,
                previous,
                missing,
                self.get_instruments(),
            )
            if recovered.is_empty():
                return df_today
            recovered = self._with_instrument_metadata("stock", recovered)
            result = (
                pl.concat(
                    [df_today, recovered],
                    how="diagonal_relaxed",
                )
                .unique(subset=["symbol", "date"], keep="last")
                .sort("symbol")
            )
            logger.info(
                "enriched latest cache restored from daily: date=%s, rows=%d",
                latest,
                len(result) - len(df_today),
            )
            return result
        except Exception as e:  # noqa: BLE001
            logger.warning("enriched latest cache restore skipped: %s", e)
            return df_today

    def _build_live_agg(self, latest: date) -> None:
        """从 OHLCV 即时计算递推状态 + 窗口聚合, 构建盘中实时聚合表。

        优化: 优先使用 _enriched_history_cache (启动时已计算), 避免重复 compute_indicators。
        """
        from datetime import timedelta

        from app.indicators.pipeline import _ema_alpha

        started = time.perf_counter()
        logger.info("live agg build start: latest=%s", latest)
        start_60d = latest - timedelta(days=90)  # 日历90天 ≈ 60个交易日
        # EMA12/26、RSI 递推状态的暖机来源; None = 与窗口切片 df_hist 同源 (降级路径)
        ewm_history: pl.DataFrame | None = None

        # 优先使用已有的历史缓存 (避免重复 scan_parquet + compute_indicators)
        if self._enriched_history_cache is not None and not self._enriched_history_cache.is_empty():
            hist_all = self._enriched_history_cache
            if "date" in hist_all.columns and hist_all["date"].min() <= start_60d:
                # 从历史缓存中提取所需列 (历史缓存已有指标列)
                base_cols = [
                    "symbol",
                    "date",
                    "open",
                    "high",
                    "low",
                    "close",
                    "volume",
                    "raw_close",
                    "raw_high",
                    "raw_low",
                    "consecutive_limit_ups",
                    "consecutive_limit_downs",
                ]
                needed = [c for c in base_cols if c in hist_all.columns]
                step = time.perf_counter()
                logger.info("live agg step start: slice history cache")
                window_start = _live_agg_window_start(hist_all["date"], latest, start_60d)
                df_hist = (
                    hist_all.select(needed)
                    .filter((pl.col("date") >= window_start) & (pl.col("date") <= latest))
                    .sort(["symbol", "date"])
                )
                logger.info(
                    "live agg step done: slice history cache rows=%d (%.2fs)",
                    len(df_hist),
                    time.perf_counter() - step,
                )

                state_cols = [
                    "symbol",
                    "ema5",
                    "ema10",
                    "ema20",
                    "ema30",
                    "ema60",
                    "macd_dea",
                    "kdj_k",
                    "kdj_d",
                    "atr_14",
                    "close",
                    "high",
                    "low",
                    "annual_vol_20d",
                ]
                existing_state = [c for c in state_cols if c in hist_all.columns]
                state_source = _last_available_rows(
                    hist_all.select("date", *existing_state),
                    latest,
                )
                agg_a = state_source.select(existing_state)
                # ema5~ema60 / macd_dea 等状态取自完整历史缓存; _ema12/_ema26 与 RSI 也必须
                # 同源暖机, 只用 90 天窗口递推会与 macd_dea、盘后全量口径不一致
                ewm_history = hist_all.select("symbol", "date", "close")
            else:
                df_hist = pl.DataFrame()
                agg_a = pl.DataFrame()
        else:
            # 降级: 读 parquet + compute_indicators
            df_hist, agg_a = self._build_live_agg_from_parquet(latest, start_60d)

        if df_hist.is_empty():
            self._live_agg_cache = pl.DataFrame()
            self._live_agg_cache_date = None
            logger.info(
                "live agg build skipped: empty history (%.2fs)", time.perf_counter() - started
            )
            return

        if agg_a.is_empty():
            self._live_agg_cache = pl.DataFrame()
            self._live_agg_cache_date = None
            logger.info(
                "live agg build skipped: empty state (%.2fs)", time.perf_counter() - started
            )
            return

        ewm_source = df_hist if ewm_history is None else ewm_history

        # 单独计算 _ema12 / _ema26 (compute_indicators 内部会 drop 掉)
        step = time.perf_counter()
        logger.info("live agg step start: ema state")
        df_ema = _last_available_rows(
            ewm_source.sort(["symbol", "date"])
            .with_columns(
                [
                    pl.col("close")
                    .ewm_mean(alpha=_ema_alpha(12), adjust=False)
                    .over("symbol")
                    .alias("_ema12"),
                    pl.col("close")
                    .ewm_mean(alpha=_ema_alpha(26), adjust=False)
                    .over("symbol")
                    .alias("_ema26"),
                ]
            )
            .select("symbol", "date", "_ema12", "_ema26"),
            latest,
        ).select("symbol", "_ema12", "_ema26")

        agg_a = agg_a.join(df_ema, on="symbol", how="inner")
        logger.info("live agg step done: ema state (%.2fs)", time.perf_counter() - step)

        # 单独计算 RSI 状态列 (compute_indicators 内部会 drop 掉)
        step = time.perf_counter()
        logger.info("live agg step start: rsi state")
        df_rsi_base = ewm_source.sort(["symbol", "date"]).with_columns(
            pl.col("close").diff().over("symbol").alias("_daily_delta")
        )
        gain = pl.when(pl.col("_daily_delta") > 0).then(pl.col("_daily_delta")).otherwise(0.0)
        loss = pl.when(pl.col("_daily_delta") < 0).then(-pl.col("_daily_delta")).otherwise(0.0)
        rsi_exprs = []
        for n in (6, 14, 24):
            a = 1.0 / n
            rsi_exprs.append(
                gain.ewm_mean(alpha=a, adjust=False).over("symbol").alias(f"_rsi_avg_gain_{n}")
            )
            rsi_exprs.append(
                loss.ewm_mean(alpha=a, adjust=False).over("symbol").alias(f"_rsi_avg_loss_{n}")
            )
        df_rsi = _last_available_rows(
            df_rsi_base.with_columns(rsi_exprs),
            latest,
        ).select(
            "symbol",
            *[f"_rsi_avg_gain_{n}" for n in (6, 14, 24)],
            *[f"_rsi_avg_loss_{n}" for n in (6, 14, 24)],
        )
        agg_a = agg_a.join(df_rsi, on="symbol", how="inner")
        logger.info("live agg step done: rsi state (%.2fs)", time.perf_counter() - step)

        # 前复权因子: adj_factor = close(复权) / raw_close(原始)
        if "raw_close" in df_hist.columns:
            step = time.perf_counter()
            logger.info("live agg step start: adj factor state")
            adj_factor_df = _last_available_rows(
                df_hist.select("symbol", "date", "close", "raw_close"),
                latest,
            ).select("symbol", (pl.col("close") / pl.col("raw_close")).alias("_adj_factor"))
            agg_a = agg_a.join(adj_factor_df, on="symbol", how="left")
            if "_adj_factor" in agg_a.columns:
                agg_a = agg_a.with_columns(pl.col("_adj_factor").fill_null(1.0))
            logger.info("live agg step done: adj factor state (%.2fs)", time.perf_counter() - step)

        # annual_vol_20d 递推状态: 最近 19 天日收益率的部分和 / 平方和
        step = time.perf_counter()
        logger.info("live agg step start: annual vol state")
        df_daily_pct = df_hist.sort(["symbol", "date"]).with_columns(
            pl.col("close").pct_change().over("symbol").alias("_daily_pct")
        )
        df_vol = df_daily_pct.group_by("symbol").agg(
            [
                pl.col("_daily_pct").tail(19).sum().alias("_vol_19d_pct_sum"),
                (pl.col("_daily_pct") ** 2).tail(19).sum().alias("_vol_19d_pct_sq_sum"),
            ]
        )
        agg_a = agg_a.join(df_vol, on="symbol", how="left")
        logger.info("live agg step done: annual vol state (%.2fs)", time.perf_counter() - step)

        # 昨日连板数: 使用每只股票最后一个有效交易日状态 (用于增量计算同向 +1)
        step = time.perf_counter()
        logger.info("live agg step start: consecutive state")
        consec_cols = [
            c
            for c in ["symbol", "consecutive_limit_ups", "consecutive_limit_downs"]
            if c in df_hist.columns
        ]
        consec_source = df_hist
        if len(consec_cols) != 3:
            lf = (
                scan_enriched_parquet(self._enriched_glob)
                .filter((pl.col("date") >= start_60d) & (pl.col("date") <= latest))
                .sort(["symbol", "date"])
            )
            consec_cols = [
                c
                for c in ["symbol", "consecutive_limit_ups", "consecutive_limit_downs"]
                if c in lf.collect_schema().names()
            ]
            consec_source = guarded_collect(lf.select("date", *consec_cols), priority="background")
        if len(consec_cols) == 3:
            consec_df = _last_available_rows(
                consec_source.select("date", *consec_cols),
                latest,
            )
            if not consec_df.is_empty():
                consec = consec_df.select(
                    "symbol",
                    pl.col("consecutive_limit_ups").alias("_prev_consec_up"),
                    pl.col("consecutive_limit_downs").alias("_prev_consec_down"),
                )
                agg_a = agg_a.join(consec, on="symbol", how="left")
        logger.info("live agg step done: consecutive state (%.2fs)", time.perf_counter() - step)

        # B类: 按 symbol 分组聚合 — 窗口统计
        step = time.perf_counter()
        logger.info("live agg step start: rolling windows")
        agg_b = (
            df_hist.sort(["symbol", "date"])
            .group_by("symbol")
            .agg(
                [
                    pl.col("close").tail(4).sum().alias("_ma5_partial_sum"),
                    pl.col("close").tail(9).sum().alias("_ma10_partial_sum"),
                    pl.col("close").tail(19).sum().alias("_ma20_partial_sum"),
                    pl.col("close").tail(29).sum().alias("_ma30_partial_sum"),
                    pl.col("close").tail(59).sum().alias("_ma60_partial_sum"),
                    pl.col("close").tail(19).sum().alias("_boll_partial_sum"),
                    (pl.col("close").tail(19) ** 2).sum().alias("_boll_partial_sq_sum"),
                    # 60 日极值为收盘价口径 (与 compute_indicators / 回测矩阵 high_60d 一致)
                    pl.col("close").tail(59).max().alias("_high_59d"),
                    pl.col("close").tail(59).min().alias("_low_59d"),
                    # 异动偏离 deviate_3d 用 (与 5d/10d/30d 同语义: 尾部第 N 个收盘)
                    pl.col("close").tail(3).first().alias("_close_3d_ago"),
                    pl.col("close").tail(5).first().alias("_close_5d_ago"),
                    pl.col("close").tail(10).first().alias("_close_10d_ago"),
                    pl.col("close").tail(20).first().alias("_close_20d_ago"),
                    pl.col("close").tail(30).first().alias("_close_30d_ago"),
                    pl.col("close").tail(60).first().alias("_close_60d_ago"),
                    pl.col("volume").tail(4).sum().alias("_vol_ma5_partial_sum"),
                    pl.col("volume").tail(9).sum().alias("_vol_ma10_partial_sum"),
                    # 标准量比分母: 前5日成交量之和(不含当天), 用于 vol_ratio_5d
                    pl.col("volume").tail(5).sum().alias("_vol_ma5_prev_sum"),
                    pl.col("low").tail(8).min().alias("_kdj_8d_low"),
                    pl.col("high").tail(8).max().alias("_kdj_8d_high"),
                    # 窗口内实际 K 线根数 (≤ 窗口天数): compute_enriched_today 据此把
                    # 历史不足的窗口指标置空, 与全量 rolling(窗口满才出值) 同口径
                    pl.len().alias("_window_len"),
                ]
            )
        )

        self._live_agg_cache = agg_a.join(agg_b, on="symbol", how="inner")
        self._live_agg_cache_date = latest
        logger.info("live agg step done: rolling windows (%.2fs)", time.perf_counter() - step)
        logger.info(
            "live agg build done: rows=%d (%.2fs)",
            len(self._live_agg_cache),
            time.perf_counter() - started,
        )

    def _live_agg_baseline_date(self, latest: date) -> date:
        """盘中递推基准日期。当天实时分区存在时使用上一可用交易日。"""
        if latest != cn_today():
            return latest
        try:
            row = self.execute_one(
                "SELECT max(date) FROM kline_enriched WHERE date < ?",
                [latest],
            )
            if row and row[0]:
                d = row[0]
                return d if isinstance(d, date) else date.fromisoformat(str(d))
        except Exception:  # noqa: BLE001
            pass
        return latest

    def _build_live_agg_from_parquet(
        self, latest: date, start_60d: date
    ) -> tuple[pl.DataFrame, pl.DataFrame]:
        """降级路径: 从 parquet 读取数据并计算指标 (当 _enriched_history_cache 不可用时)。"""
        from datetime import timedelta

        from app.indicators.pipeline import compute_indicators

        # 多读一段自然日, 再按交易日计数确定窗口起点 (长假前后 90 个自然日不足 60 个交易日)
        lf = (
            scan_enriched_parquet(self._enriched_glob)
            .filter(pl.col("date") >= start_60d - timedelta(days=60))
            .filter(pl.col("date") <= latest)
            .sort(["symbol", "date"])
        )

        read_cols = [
            c
            for c in [
                "symbol",
                "date",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "raw_close",
                "raw_high",
                "raw_low",
                "consecutive_limit_ups",
                "consecutive_limit_downs",
            ]
            if c in lf.collect_schema().names()
        ]
        df_hist = guarded_collect(lf.select(read_cols), priority="background")

        if df_hist.is_empty():
            return df_hist, pl.DataFrame()
        window_start = _live_agg_window_start(df_hist["date"], latest, start_60d)
        df_hist = df_hist.filter(pl.col("date") >= window_start)

        df_with_indicators = compute_indicators(df_hist)

        state_cols = [
            "symbol",
            "ema5",
            "ema10",
            "ema20",
            "ema30",
            "ema60",
            "macd_dea",
            "kdj_k",
            "kdj_d",
            "atr_14",
            "close",
            "high",
            "low",
            "annual_vol_20d",
        ]
        existing_state = [c for c in state_cols if c in df_with_indicators.columns]
        agg_a = _last_available_rows(
            df_with_indicators.select("date", *existing_state),
            latest,
        ).select(existing_state)

        return df_hist, agg_a

    def _refresh_etf_enriched(self) -> None:
        """从 ETF enriched parquet 加载最新日到内存缓存。"""
        try:
            enriched_dir = self.store.data_dir / "kline_etf_enriched"
            dates = (
                sorted(
                    p.name[5:]
                    for p in enriched_dir.glob("date=*")
                    if p.is_dir() and p.name.startswith("date=")
                )
                if enriched_dir.exists()
                else []
            )
            if not dates:
                self._etf_enriched_cache = None
                self._etf_enriched_cache_date = None
                return
            latest = date.fromisoformat(dates[-1])
            target_parquet = enriched_dir / f"date={dates[-1]}" / "part.parquet"
            df_latest = pl.read_parquet(target_parquet, glob=False)
            if df_latest.is_empty():
                return

            from datetime import timedelta

            from app.indicators.pipeline import compute_indicators, compute_signals

            start_full = latest - timedelta(days=300)
            read_cols = [
                c
                for c in [
                    "symbol",
                    "date",
                    "open",
                    "high",
                    "low",
                    "close",
                    "volume",
                    "amount",
                    "quote_ts",
                    "raw_close",
                    "raw_high",
                    "raw_low",
                ]
                if c in df_latest.columns
            ]
            df_hist = guarded_collect(
                scan_enriched_parquet(
                    self._etf_enriched_glob,
                    cast_options=pl.ScanCastOptions(integer_cast="allow-float"),
                )
                .filter(pl.col("date") >= start_full)
                .select(read_cols)
                .sort(["symbol", "date"]),
                priority="background",
            )
            if df_hist.is_empty():
                self._etf_enriched_cache = df_latest.sort(["symbol"])
            else:
                df_full = compute_signals(compute_indicators(df_hist))
                self._etf_enriched_cache = df_full.filter(pl.col("date") == latest).sort(["symbol"])
            self._etf_enriched_cache_date = latest
        except Exception as e:  # noqa: BLE001
            logger.debug("ETF enriched 缓存刷新跳过: %s", e)

    def _refresh_index_enriched(self) -> None:
        """从指数 enriched parquet 加载最新日到内存缓存 (300天重算通用指标)。

        磁盘窄表无指标列, 必须 scan 近 300 天重算, 否则监控信号规则无列可评估。
        指数无复权需求, 不读 raw_close/raw_high/raw_low。
        """
        try:
            enriched_dir = self.store.data_dir / "kline_index_enriched"
            dates = (
                sorted(
                    p.name[5:]
                    for p in enriched_dir.glob("date=*")
                    if p.is_dir() and p.name.startswith("date=")
                )
                if enriched_dir.exists()
                else []
            )
            if not dates:
                self._index_enriched_cache = None
                self._index_enriched_cache_date = None
                return
            latest = date.fromisoformat(dates[-1])
            target_parquet = enriched_dir / f"date={dates[-1]}" / "part.parquet"
            df_latest = pl.read_parquet(target_parquet, glob=False)
            if df_latest.is_empty():
                return

            from datetime import timedelta

            start_full = latest - timedelta(days=300)
            read_cols = [
                c
                for c in ["symbol", "date", "open", "high", "low", "close", "volume", "amount", "quote_ts"]
                if c in df_latest.columns
            ]
            df_hist = guarded_collect(
                scan_enriched_parquet(
                    self._index_enriched_glob,
                    cast_options=pl.ScanCastOptions(integer_cast="allow-float"),
                )
                .filter(pl.col("date") >= start_full)
                .select(read_cols)
                .sort(["symbol", "date"]),
                priority="background",
            )
            if df_hist.is_empty():
                self._index_enriched_cache = df_latest.sort(["symbol"])
            else:
                df_full = self._compute_index_enriched_range(df_hist)
                self._index_enriched_cache = df_full.filter(pl.col("date") == latest).sort(
                    ["symbol"]
                )
            self._index_enriched_cache_date = latest
        except Exception as e:  # noqa: BLE001
            logger.debug("指数 enriched 缓存刷新跳过: %s", e)

    def _refresh_instruments(self) -> None:
        """加载 instruments 到内存。"""
        try:
            files = sorted((self.store.data_dir / "instruments").rglob("*.parquet"))
            if not files:
                return
            # 先合并各文件的字段，旧文件缺少 as_of 时也能使用新文件的日期。
            df = guarded_collect(
                pl.concat([pl.scan_parquet(path, glob=False) for path in files], how="diagonal_relaxed"),
                priority="background",
            )
            if not df.is_empty():
                # 旧 part.parquet 与当前 instruments.parquet 可能共存。
                # 缓存必须每标的一行，按元数据日期保留最新整行。
                if "as_of" in df.columns:
                    df = df.sort("as_of", descending=True, nulls_last=True, maintain_order=True)
                df = df.unique(subset=["symbol"], keep="first", maintain_order=True)
                self._instruments_cache = df
                self._name_map_cache = None
                logger.info("instruments 缓存已加载: %d 只", len(df))
        except Exception as e:  # noqa: BLE001
            logger.warning("instruments 缓存刷新失败: %s", e)

    def _refresh_index_instruments(self) -> None:
        """加载指数 instruments 到内存。"""
        try:
            df = guarded_collect(pl.scan_parquet(self._index_inst_glob), priority="background")
            if not df.is_empty():
                self._index_instruments_cache = df
                self._index_symbol_set_cache = None
                self._name_map_cache = None
                logger.info("index instruments 缓存已加载: %d 只", len(df))
        except Exception as e:  # noqa: BLE001
            logger.debug("index instruments 缓存刷新跳过: %s", e)

    def _refresh_etf_instruments(self) -> None:
        """加载 ETF instruments 到内存；兼容旧版 instruments_index 中的 ETF。"""
        parts: list[pl.DataFrame] = []
        try:
            df = guarded_collect(pl.scan_parquet(self._etf_inst_glob), priority="background")
            if not df.is_empty():
                parts.append(df)
        except Exception as e:  # noqa: BLE001
            logger.debug("etf instruments 缓存刷新跳过(new): %s", e)
        try:
            legacy = self.get_index_instruments()
            if not legacy.is_empty() and "asset_type" in legacy.columns:
                legacy = legacy.filter(pl.col("asset_type") == "etf")
                if not legacy.is_empty():
                    parts.append(legacy)
        except Exception as e:  # noqa: BLE001
            logger.debug("etf instruments legacy fallback skipped: %s", e)
        if parts:
            df_all = (
                pl.concat(parts, how="diagonal_relaxed")
                .unique(subset=["symbol"], keep="last")
                .sort("symbol")
            )
            self._etf_instruments_cache = df_all
            self._etf_symbol_set_cache = None
            self._name_map_cache = None
            logger.info("ETF instruments 缓存已加载: %d 只", len(df_all))

    def _assert_daily_usable(self, asset_type="stock", *, symbols=None, end=None) -> None:
        from app.services.daily_health import assert_usable

        root = getattr(getattr(self, "store", None), "data_dir", None)
        if root is not None:
            assert_usable(root, asset_type, symbols=symbols, end=end, enriched_only=True)

    def get_enriched_latest(self, *, symbols=None, end=None, refresh: bool = True) -> tuple[pl.DataFrame, date | None]:
        """返回缓存的 enriched 最新日 DataFrame + 日期。refresh=False 仅读已有快照。

        后台预热期间 (_enriched_warming=True) 返回空表, 不触发同步重算 ——
        否则首次访问会把异步化想避免的 50s+ 计算拉回同步路径。
        """
        self._assert_daily_usable(symbols=symbols, end=end)
        if self._enriched_cache is None:
            if not refresh or self._enriched_warming:
                return pl.DataFrame(), None
            self._refresh_enriched()
        if self._enriched_cache is None:
            return pl.DataFrame(), self._enriched_cache_date
        frame = self._enriched_cache
        if symbols is not None:
            frame = frame.filter(pl.col("symbol").is_in(symbols))
        return frame, self._enriched_cache_date

    def get_enriched_latest_asset(
        self, asset_type: str, refresh: bool = True
    ) -> tuple[pl.DataFrame, date | None]:
        """按资产类型返回最新 enriched 缓存。stock 保持旧缓存语义。

        refresh=False: 缓存冷时不触发同步 _refresh_etf_enriched(300 天 scan+compute)。
        供行情轮询线程使用 —— 避免在热路径上做重活阻塞股票行情/告警;缓存由 ETF 实时
        flush 焐热, 未焐热(无 ETF 实时数据)时返回空表, 本轮跳过 ETF 评估即可。
        """
        self._assert_daily_usable(asset_type)
        if asset_type == "stock":
            return self.get_enriched_latest()
        if asset_type == "etf":
            if self._etf_enriched_cache is None and refresh:
                self._refresh_etf_enriched()
            if self._etf_enriched_cache is None:
                return pl.DataFrame(), self._etf_enriched_cache_date
            return self._etf_enriched_cache, self._etf_enriched_cache_date
        if asset_type == "index":
            if self._index_enriched_cache is None and refresh:
                self._refresh_index_enriched()
            if self._index_enriched_cache is None:
                return pl.DataFrame(), self._index_enriched_cache_date
            return self._index_enriched_cache, self._index_enriched_cache_date
        return pl.DataFrame(), None

    def remember_prepared_daily(self, asset_type: str, frame: pl.DataFrame) -> None:
        """保留定向补齐的最新展示行，按已有 generation 验证有效性。"""
        if frame.is_empty():
            return
        snapshot = self.get_enriched_generation_snapshot(asset_type)
        latest = frame.sort("date").unique(subset=["symbol"], keep="last")
        with self._prepared_daily_lock:
            for part in latest.partition_by("symbol"):
                key = (asset_type, part["symbol"][0])
                day = part["date"][0]
                self._prepared_daily[key] = (day, snapshot.through(day), part)
                self._prepared_daily.move_to_end(key)
            while len(self._prepared_daily) > 1024:
                self._prepared_daily.popitem(last=False)

    def get_prepared_daily(self, asset_type: str, symbols: list[str]) -> pl.DataFrame:
        """热路径仅读有界快照与版本标记，不扫描历史文件或访问上游。"""
        snapshot = self.get_enriched_generation_snapshot(asset_type)
        parts = []
        with self._prepared_daily_lock:
            for symbol in symbols:
                key = (asset_type, symbol)
                entry = self._prepared_daily.get(key)
                if entry is None:
                    continue
                day, version, frame = entry
                if snapshot.through(day) != version:
                    del self._prepared_daily[key]
                else:
                    parts.append(frame)
        return pl.concat(parts, how="diagonal_relaxed") if parts else pl.DataFrame()

    def get_enriched_history(self, target_date: date, lookback_days: int) -> pl.DataFrame | None:
        """返回预计算的 enriched 历史数据 (仅 lookback 范围, 不含 warmup)。

        warmup 部分在 _refresh_enriched 计算指标时已使用, 策略只需要最终的 lookback 窗口。
        返回 ~33万行 (90日历天) 而非 ~107万行, filter_history 策略的 group_by 快 20x+。
        """
        self._assert_daily_usable(end=target_date)
        cache = self._enriched_history_cache
        if cache is None or cache.is_empty():
            return None
        if "date" not in cache.columns:
            return None
        cache_max = cache["date"].max()
        cache_min = cache["date"].min()
        from datetime import timedelta

        # 验证缓存覆盖完整范围 (含 warmup)。lookback_days 是交易日语义, 用 ×2 日历日
        # 放宽确保覆盖 (节假日/周末), 与 warmup 60 一起留足余量。
        warmup_start = target_date - timedelta(days=(lookback_days + 60) * 2)
        if cache_min > warmup_start or cache_max < target_date:
            return None
        # 按交易日计数裁剪: 从数据里实际存在的交易日序列取最后 lookback_days 个交易日。
        # 不能用 timedelta(days=N) (自然日), 否则周末/节假日会让窗口只有 ~N×5/7 个交易日,
        # 导致 filter_history 策略的滚动窗口/行号差(_gap)漏算, 与回测结果不一致。
        # 只数目标日及之前的交易日: 历史日期运行策略时缓存里还有更晚的交易日
        trading_dates = cache["date"].filter(cache["date"] <= target_date).unique().sort()
        if len(trading_dates) > lookback_days:
            lookback_start = trading_dates[-(lookback_days + 1)]
        else:
            lookback_start = trading_dates[0]
        return cache.filter((pl.col("date") >= lookback_start) & (pl.col("date") <= target_date))

    def get_enriched_range(
        self,
        start: date,
        end: date,
        symbols: list[str] | None = None,
        columns: list[str] | None = None,
    ) -> pl.DataFrame | None:
        """从预计算 enriched 历史缓存返回完整区间；缓存不覆盖时返回 None。"""
        self._assert_daily_usable(symbols=symbols, end=end)
        if self._enriched_history_cache is None:
            if self._enriched_warming:
                # 后台预热中: 返回 None (缓存不覆盖), 调用方各自走慢路径;
                # 否则请求线程会与预热线程并发重复 300 天全量重算
                # (同 get_enriched_latest 的守卫语义)。
                return None
            self._refresh_enriched()
        cache = self._enriched_history_cache
        data_dir = getattr(getattr(self, "store", None), "data_dir", None)
        if data_dir is not None:
            try:
                current = self.get_enriched_generation_snapshot("stock")
            except EnrichedGenerationUnavailableError:
                return None
            snapshot = self._enriched_history_snapshot
            if snapshot is not None and snapshot[0] is cache:
                if snapshot[1].through(end) != current.through(end):
                    return None
            elif self._enriched_history_generation != current.generation:
                return None
        if cache is None or cache.is_empty() or "date" not in cache.columns:
            return None

        cache_min = cache["date"].min()
        cache_max = cache["date"].max()
        if cache_min > start or cache_max < end:
            return None

        df = cache
        if columns:
            existing = [c for c in columns if c in df.columns]
            if "symbol" not in existing and "symbol" in df.columns:
                existing.insert(0, "symbol")
            if "date" not in existing and "date" in df.columns:
                existing.insert(1, "date")
            df = df.select(list(dict.fromkeys(existing)))
        df = df.filter((pl.col("date") >= start) & (pl.col("date") <= end))
        if symbols is not None:
            df = df.filter(pl.col("symbol").is_in(symbols))
        if columns:
            # 保持旧接口空结果的完整 schema, 非空时沿用请求列校验。
            df = cache.clear() if df.is_empty() else df.select(existing)
        return df.sort(["symbol", "date"])

    def get_enriched_history_span(self) -> tuple[date, date] | None:
        """内存 enriched 历史缓存的可用日期区间 (含端点); 不可用/预热中返回 None。

        纯读 O(1), 不触发刷新: 调用方 (随行情 tick 反复调用的自选 enriched 端点) 需要
        区分「预热中」与「日期超窗」, 而 get_enriched_range 对两者都返回 None。
        """
        cache = self._enriched_history_cache
        start = self._enriched_history_start
        if cache is None or cache.is_empty() or start is None:
            return None
        # 历史缓存与最新日缓存同批写入/清空, end 通常即 _enriched_cache_date;
        # 仅当首次刷新在写 latest 之前中断时缺失, 回退取日期列最大值
        return start, self._enriched_cache_date or cache["date"].max()

    def get_live_agg(self) -> pl.DataFrame:
        """返回盘中实时指标预计算聚合表。如无缓存则懒加载。

        live_agg 的核心列 _prev_consec_up/down (昨日连板数) 取自基准日 enriched。
        基准日由 _live_agg_baseline_date 决定: 盘中(today 有实时分区) 取上一交易日,
        非盘中(磁盘最新日 < today) 取该最新日本身。一旦跨日, 期望基准日会前移,
        旧缓存会把连板数整体少算一档, 故这里除首次懒加载外还要校验基准日是否仍
        符合当前预期, 不符则重建 (无需等盘后管道刷缓存)。

        性能: get_live_agg 被每轮实时行情调用 (expert 档 1s 一次)。跨日只在
        date.today() 翻天时发生, 故先用 today 做廉价的 fast-path (μs 级),
        仅当 today 变化时才查磁盘确认 (DuckDB 扫 132 万行约 100ms+) 并按需重建。
        """
        if self._live_agg_cache is None:
            if self._enriched_warming:
                # 后台预热中: 返回空表, 不触发同步重算 (同 get_enriched_latest 守卫)
                return pl.DataFrame()
            self._refresh_enriched()
            self._live_agg_check_date = cn_today()  # 刚建过, 当天不必再查磁盘
        else:
            today = cn_today()
            if self._live_agg_check_date != today:
                # today 翻天了 (次日开盘首次轮询): 校验基准日是否需要前移重建。
                # 同一天内多次调用直接跳过, 避免每轮都扫 parquet。
                self._live_agg_check_date = today
                disk_latest = self._latest_enriched_date_duckdb()
                if disk_latest is not None:
                    expected = self._live_agg_baseline_date(disk_latest)
                    if self._live_agg_cache_date != expected:
                        logger.info(
                            "live_agg 跨日失效, 重建: 缓存基准=%s, 期望基准=%s",
                            self._live_agg_cache_date,
                            expected,
                        )
                        self._refresh_enriched()
        if self._live_agg_cache is None:
            return pl.DataFrame()
        return self._live_agg_cache

    def get_instruments(self) -> pl.DataFrame:
        """返回缓存的 instruments DataFrame。如无缓存则懒加载。"""
        if self._instruments_cache is None:
            self._refresh_instruments()
        if self._instruments_cache is None:
            return pl.DataFrame()
        return self._instruments_cache

    def get_historical_shares(self) -> pl.DataFrame:
        """读取财务股本历史，并在文件更新后自动刷新缓存。"""
        path = self.store.data_dir / "financials" / "shares" / "part.parquet"
        mtime_ns = path.stat().st_mtime_ns if path.exists() else None
        if self._historical_shares_cache is None or mtime_ns != self._historical_shares_mtime_ns:
            from app.share_capital import load_share_history

            self._historical_shares_cache = load_share_history(self.store.data_dir)
            self._historical_shares_mtime_ns = mtime_ns
        return self._historical_shares_cache

    def get_hk_instruments(self) -> pl.DataFrame:
        """港股维表 (``instruments_hk``), mtime 失效缓存。缺失/损坏 → **空帧**。

        复用服务层的 :func:`hk_enriched_instruments` 而不是自己再读一遍 parquet:
        读时重算的换手率必须与 :func:`sync_hk_enriched` 落盘时用**同一份**维表口径,
        两处各读各的会在 float_shares 上静默漂移。

        空帧不猜默认股本 —— 猜出来的换手率「看起来对但错」(CONTRIBUTING §3);
        ``compute_all`` 在 instruments 为空时跳过涨跌停/换手率那一步, 存储列
        ``turnover_rate`` 原样保留, 即降级为「用落盘值」而不是「编一个值」。
        """
        from app.services.instrument_sync_hk import HK_INSTRUMENT_RELPATH
        from app.services.kline_sync_hk import hk_enriched_instruments

        path = self.store.data_dir / HK_INSTRUMENT_RELPATH
        mtime_ns = path.stat().st_mtime_ns if path.exists() else None
        if self._hk_instruments_cache is None or mtime_ns != self._hk_instruments_mtime_ns:
            self._hk_instruments_cache = hk_enriched_instruments(self.store.data_dir)
            self._hk_instruments_mtime_ns = mtime_ns
        return self._hk_instruments_cache

    def get_index_instruments(self) -> pl.DataFrame:
        """返回缓存的指数 instruments DataFrame。如无缓存则懒加载。"""
        if self._index_instruments_cache is None:
            self._refresh_index_instruments()
        if self._index_instruments_cache is None:
            return pl.DataFrame()
        return self._index_instruments_cache

    def get_etf_instruments(self) -> pl.DataFrame:
        """返回缓存的 ETF instruments DataFrame；兼容旧版 instruments_index 中的 ETF。"""
        if self._etf_instruments_cache is None:
            self._refresh_etf_instruments()
        if self._etf_instruments_cache is None:
            return pl.DataFrame()
        return self._etf_instruments_cache

    def get_instruments_asset(self, asset_type: str) -> pl.DataFrame:
        """按资产类型返回 instruments；老 stock 路径保持原样。"""
        if asset_type == "stock":
            return self.get_instruments()
        if asset_type == "index":
            df = self.get_index_instruments()
            if not df.is_empty() and "asset_type" in df.columns:
                return df.filter(pl.col("asset_type") != "etf")
            return df
        if asset_type == "etf":
            return self.get_etf_instruments()
        return pl.DataFrame()

    def get_index_symbol_set(self) -> set[str]:
        """返回已缓存指数 symbol 集合 (memo, 随 instruments 缓存失效)。"""
        if self._index_symbol_set_cache is None:
            df = self.get_index_instruments()
            if df.is_empty() or "symbol" not in df.columns:
                return set()
            self._index_symbol_set_cache = set(df["symbol"].cast(pl.Utf8).to_list())
        return self._index_symbol_set_cache

    def get_etf_symbol_set(self) -> set[str]:
        """返回已缓存 ETF symbol 集合 (memo, 随 instruments 缓存失效)。"""
        if self._etf_symbol_set_cache is None:
            df = self.get_etf_instruments()
            if df.is_empty() or "symbol" not in df.columns:
                return set()
            self._etf_symbol_set_cache = set(df["symbol"].cast(pl.Utf8).to_list())
        return self._etf_symbol_set_cache

    def resolve_asset_type(self, symbol: str) -> str:
        """按 symbol 判定资产类型: etf / index / stock(默认)。

        供 API 层对单标的查询做资产分流 (get_daily_asset 等)。
        ETF/指数集合为 memo, 每请求查询成本可忽略。
        """
        if symbol in self.get_etf_symbol_set():
            return "etf"
        if symbol in self.get_index_symbol_set():
            return "index"
        return "stock"

    def get_name_map(self, symbols: list[str] | None = None) -> dict[str, str]:
        """返回 {symbol: name} 映射, 合并股票 + ETF + 指数 instruments (股票优先去重)。

        自选列表/名称批查等场景的统一名称解析入口, 避免各调用方自行合并两份缓存。
        symbols 非 None 时只返回命中的条目。
        全量结果缓存在 _name_map_cache (随三份 instruments 维表刷新失效),
        避免每请求对 ~7000 行维表做 iter_rows 重建。
        """
        if self._name_map_cache is not None:
            if symbols is None:
                return dict(self._name_map_cache)
            wanted = set(symbols)
            return {s: n for s, n in self._name_map_cache.items() if s in wanted}
        # 只构建并缓存全量映射; symbols 过滤只作用于返回值。
        # 若把过滤后的结果写入缓存, 后续不同 symbols 的查询会命中残缺缓存,
        # 导致新加入自选的标的查不到名称。
        name_map: dict[str, str] = {}
        for df in (
            self.get_instruments(),
            self.get_etf_instruments(),
            self.get_instruments_asset("index"),
        ):
            if df.is_empty() or "symbol" not in df.columns or "name" not in df.columns:
                continue
            for symbol, name in df.select(["symbol", "name"]).iter_rows():
                name_map.setdefault(symbol, name)
        self._name_map_cache = name_map
        if symbols is None:
            return dict(name_map)
        wanted = set(symbols)
        return {s: n for s, n in name_map.items() if s in wanted}

    def enriched_latest_date(self) -> date | None:
        """返回缓存中的 enriched 最新日期。"""
        return self._enriched_cache_date

    # ================================================================
    # 热路径: Polars 查询 (Chart / Screener / Signals / Intraday)
    # ================================================================

    def get_daily(
        self,
        symbol: str,
        start: date,
        end: date,
        columns: list[str] | None = None,
        *,
        refresh_latest: bool = True,
    ) -> pl.DataFrame:
        """单股日K查询。refresh_latest=False 时只叠加已就绪的最新日快照。"""
        from datetime import timedelta
        self._assert_daily_usable(symbols=[symbol], end=end)

        # 优先复用预计算 enriched 历史缓存 (300 天全指标, 与回测引擎同源):
        # 个股对话框打开时本接口每个行情 tick 被调一次, 且 /minute 昨收与指标预热也带
        # columns 投影查询; 只要请求区间与列都在内存缓存覆盖内, 优先内存裁剪免整树扫描。
        df = pl.DataFrame()
        hist = self._enriched_history_cache
        if hist is not None and not hist.is_empty() and "date" in hist.columns:
            hist_min = self._enriched_history_start
            hist_max = hist["date"].max()
            if (
                hist_min is not None
                and hist_min <= start
                and hist_max >= start
                and (not columns or all(c in hist.columns for c in columns))
            ):
                df = hist.filter(
                    (pl.col("symbol") == symbol)
                    & (pl.col("date") >= start)
                    & (pl.col("date") <= end)
                )

        # 缓存未覆盖时的列投影快路径: 请求的列全是 parquet 直接存储的列 (如迷你蜡烛图/
        # 昨收/指标预热只要 OHLCV) → 分区裁剪 scan + 列下推直接返回, 跳过 warmup(150天)
        # 与 _compute_enriched_range 全套指标计算; 缺列时回退到下方完整计算路径。
        if df.is_empty() and columns and all(c in ENRICHED_STORAGE_SCHEMA for c in columns):
            scan_cols = list(columns) if "date" in columns else ["date", *columns]
            df = self._scan_daily_symbol(symbol, start, end, scan_cols)
            if not df.is_empty() and all(c in df.columns for c in scan_cols):
                cached, cache_date = self.get_enriched_latest(symbols=[symbol], end=end, refresh=refresh_latest)
                if (
                    cached is not None
                    and not cached.is_empty()
                    and cache_date
                    and start <= cache_date <= end
                ):
                    cached_part = self._filter_cached(cached, symbol, scan_cols)
                    if not cached_part.is_empty():
                        df = df.filter(pl.col("date") != cache_date)
                        common_cols = [c for c in df.columns if c in cached_part.columns]
                        df = pl.concat([df.select(common_cols), cached_part.select(common_cols)]).sort("date")
                return df.select(list(columns))
            df = pl.DataFrame()

        # 扩展范围用于指标预热 (MA60 需要 ~60 交易日 ≈ 120 日历日)
        warmup_start = start - timedelta(days=150)

        if df.is_empty():
            # 扫描14列 parquet
            df = self._scan_daily_symbol(symbol, warmup_start, end, None)
            if not df.is_empty():
                df = self._compute_enriched_range(df)
        if df.is_empty():
            return df

        # 尝试用缓存数据覆盖最新日 (盘中更准确)
        cached, cache_date = self.get_enriched_latest(symbols=[symbol], end=end, refresh=refresh_latest)
        if cached is not None and not cached.is_empty() and cache_date:
            if start <= cache_date <= end:
                cached_part = self._filter_cached(cached, symbol, None)
                if not cached_part.is_empty():
                    df = pl.concat([df.filter(pl.col("date") != cache_date), cached_part], how="diagonal_relaxed")

        # 裁剪到请求范围
        df = df.filter((pl.col("date") >= start) & (pl.col("date") <= end))

        if columns and not df.is_empty():
            existing = [c for c in columns if c in df.columns]
            df = df.select(existing)

        return df

    def get_daily_batch(
        self,
        symbols: list[str],
        start: date,
        end: date,
        columns: list[str] | None = None,
    ) -> pl.DataFrame:
        """批量日K查询。"""
        self._assert_daily_usable(symbols=symbols, end=end)
        cached, cache_date = self.get_enriched_latest(symbols=symbols, end=end)
        if cached is not None and not cached.is_empty() and cache_date:
            if start >= cache_date:
                return self._filter_cached_batch(cached, symbols, columns)

        # 复用 300 天预计算 enriched 历史缓存 (与单股 get_daily 同源同判据):
        # 自选迷你蜡烛窗口 (days≤60) 完全落在缓存内, 免整树 glob 扫描;
        # 覆盖不足 (窗口早于缓存起点 / symbol 不在缓存) 时回退扫描路径。
        df = pl.DataFrame()
        runtime_cols = set(columns or ()) - ENRICHED_STORAGE_SCHEMA.keys()
        hist = self._enriched_history_cache
        if (hist is not None and not hist.is_empty() and "date" in hist.columns
                and (not runtime_cols or not runtime_cols.isdisjoint(hist.columns))):
            hist_min = self._enriched_history_start
            hist_max = hist["date"].max()
            if hist_min is not None and hist_min <= start and hist_max >= start:
                df = hist.filter(
                    pl.col("symbol").is_in(symbols)
                    & (pl.col("date") >= start)
                    & (pl.col("date") <= end)
                )

        if df.is_empty():
            if not runtime_cols:
                return self._scan_daily_batch(symbols, start, end, columns)
            # 窄表不存异动信号。冷缓存按个股详情的预热窗口批量计算，保留用户信号定义。
            raw = self._scan_daily_batch(symbols, start - timedelta(days=150), end, None)
            df = self._compute_enriched_range(raw)
            if not df.is_empty():
                df = df.filter(pl.col("date").is_between(start, end))

        if columns and not df.is_empty():
            df = df.select(c for c in columns if c in df.columns)
        if cached is not None and not cached.is_empty() and cache_date and start <= cache_date <= end:
            latest = self._filter_cached_batch(cached, symbols, columns)
            if not latest.is_empty():
                if df.is_empty():
                    return latest
                # 只替换有报价的标的。盘中快照缺某个异动字段时仅当日留空。
                covered = (pl.col("date") == cache_date) & pl.col("symbol").is_in(latest["symbol"].to_list())
                df = pl.concat([df.filter(~covered), latest], how="diagonal_relaxed")
        return df if df.is_empty() else df.sort(["symbol", "date"])

    def get_backtest_raw_daily(self, symbols, start: date, end: date) -> pl.DataFrame:
        """Read original OHLC from the date partitions, never from enriched prices."""
        from tivelo_contracts.errors import TiveloError
        from tivelo_data.legacy.repository_files import date_partition_files

        table = self.store.data_dir / daily_dirname("stock")
        try:
            files = date_partition_files(table, start, end)
            if not files:
                raise ValueError("回测区间没有本地原始日 K，请先同步行情")
            query = pl.scan_parquet(
                sorted(files), glob=False, hive_partitioning=True, extra_columns="ignore",
                schema={"symbol": pl.String, "date": pl.Date,
                        **dict.fromkeys(("open", "high", "low", "close"), pl.Float64)},
                cast_options=pl.ScanCastOptions(float_cast="upcast", integer_cast="allow-float"),
            )
            if symbols:
                query = query.filter(pl.col("symbol").is_in(symbols))
            prices = guarded_collect(query.select(
                "symbol", pl.col("date").cast(pl.Date),
                *(pl.col(name).cast(pl.Float64).alias(f"raw_{name}")
                  for name in ("open", "high", "low", "close")),
            ))
            if files != date_partition_files(table, start, end):
                raise ValueError("回测期间原始日 K 已更新，请重新运行")
        except (TiveloError, OSError, pl.exceptions.PolarsError) as exc:
            raise ValueError("无法读取完整的原始日 K，请检查行情同步状态") from exc
        if prices.is_empty():
            raise ValueError("所选标的没有本地原始日 K，请先同步行情")
        return prices

    def get_index_daily(
        self,
        symbol: str,
        start: date,
        end: date,
        columns: list[str] | None = None,
    ) -> pl.DataFrame:
        """指数日K查询 — 从独立指数 enriched parquet 读取后即时计算通用指标。"""
        from datetime import timedelta
        self._assert_daily_usable("index", symbols=[symbol], end=end)

        # 快路径: 若请求的列全部是 parquet 直接存储的列 (如迷你蜡烛图只要 OHLCV),
        # 直接 scan + 列下推返回, 跳过 warmup(150天) 与 _compute_index_enriched_range 全套指标计算。
        # 试探 scan 仅读请求的列, 缺列时回退到下方完整计算路径 (代价仅一次轻量 scan)。
        if columns:
            df = self._scan_index_daily_symbol(symbol, start, end, columns)
            if not df.is_empty() and all(c in df.columns for c in columns):
                return df

        warmup_start = start - timedelta(days=150)
        df = self._scan_index_daily_symbol(symbol, warmup_start, end, None)
        if not df.is_empty():
            df = self._compute_index_enriched_range(df)
            df = df.filter((pl.col("date") >= start) & (pl.col("date") <= end))
        if columns and not df.is_empty():
            existing = [c for c in columns if c in df.columns]
            df = df.select(existing)
        return df

    def get_etf_daily(
        self,
        symbol: str,
        start: date,
        end: date,
        columns: list[str] | None = None,
    ) -> pl.DataFrame:
        """ETF 日K查询 — 优先读独立 ETF enriched，兼容旧版 index enriched 中的 ETF。"""
        from datetime import timedelta
        self._assert_daily_usable("etf", symbols=[symbol], end=end)

        # 快路径: 独立 ETF 数据 + 请求列全是 parquet 存储列 → 直接 scan 列下推, 跳过 warmup + compute。
        # 无独立 ETF 数据 (旧版存入 index enriched) 时 df 为空, 自然回退到下方完整路径。
        if columns:
            df = self._scan_etf_daily_symbol(symbol, start, end, columns)
            if not df.is_empty() and all(c in df.columns for c in columns):
                return df

        warmup_start = start - timedelta(days=150)
        df = self._scan_etf_daily_symbol(symbol, warmup_start, end, None)
        if df.is_empty():
            # 旧版 ETF 曾存入 kline_index_enriched；没有独立数据时回退读取。
            df = self._scan_index_daily_symbol(symbol, warmup_start, end, None)
        if not df.is_empty():
            df = self._compute_index_enriched_range(df)
            df = df.filter((pl.col("date") >= start) & (pl.col("date") <= end))
        if columns and not df.is_empty():
            existing = [c for c in columns if c in df.columns]
            df = df.select(existing)
        return df

    def get_hk_index_daily(
        self, symbol: str, start: date | None = None, end: date | None = None
    ) -> pl.DataFrame:
        """港股指数日K — 原始窄表 + 读时重算通用指标 (**升序**)。

        与 :meth:`get_index_daily` 同构: 左边界前扩 150 天预热, 使窗口首行的
        MA60/MACD 也有完整历史可算; 指标走通用链路 (无复权/换手/涨跌停等个股列)。
        读 ``kline_hk_index_daily`` 原始表而非 enriched 窄表: MA/MACD 本就不落存储
        (ENRICHED_STORAGE_COLS 契约), 且原始表每次同步必写, 不依赖 enriched 同轮产出。
        """
        from datetime import timedelta

        warmup_start = start - timedelta(days=150) if start is not None else None
        try:
            lf = scan_daily_parquet(
                parquet_glob(self.store.data_dir / "kline_hk_index_daily")
            ).filter(pl.col("symbol") == symbol)
            if warmup_start is not None:
                lf = lf.filter(pl.col("date") >= warmup_start)
            if end is not None:
                lf = lf.filter(pl.col("date") <= end)
            df = guarded_collect(lf.sort("date"), priority="interactive")
        except Exception as e:  # noqa: BLE001
            logger.debug("港股指数日K读取失败 (%s): %s", symbol, e)
            return pl.DataFrame()
        if df.is_empty():
            return df
        df = self._compute_index_enriched_range(df)
        if start is not None:
            df = df.filter(pl.col("date") >= start)
        return df

    def get_daily_asset(
        self,
        asset_type: str,
        symbol: str,
        start: date,
        end: date,
        columns: list[str] | None = None,
        *,
        refresh_latest: bool = True,
    ) -> pl.DataFrame:
        if asset_type == "stock":
            return self.get_daily(symbol, start, end, columns, refresh_latest=refresh_latest)
        if asset_type == "index":
            return self.get_index_daily(symbol, start, end, columns)
        if asset_type == "etf":
            return self.get_etf_daily(symbol, start, end, columns)
        return pl.DataFrame()

    def chart_history_version(
        self, timeframe: str, asset_type: str, symbol: str, start: date, end: date,
    ) -> tuple | None:
        """Version a bounded chart warmup without scanning historical quotes.

        Daily warmup follows the enriched generation. Minute warmup depends on
        minute partitions, factors and the raw-basis marker. Legacy symbol
        partitions remain readable through the uncached path.
        """
        from datetime import timedelta

        root = self.store.data_dir
        if timeframe == "daily":
            return str(root.resolve()), self.get_matrix_data_generation(asset_type)

        def stamp(path: Path):
            try:
                stat = path.stat()
                return str(path), stat.st_mtime_ns, stat.st_size
            except FileNotFoundError:
                return str(path), None

        try:
            base = self._minute_dir_for(asset_type)
            if (base / f"symbol={symbol}").exists():
                return None
            parts = tuple(
                stamp(base / f"date={(start + timedelta(days=i)).isoformat()}" / "part.parquet")
                for i in range((end - start).days + 1)
            )
            factors = root / ("adj_factor_etf" if asset_type == "etf" else "adj_factor")
            return (
                str(root.resolve()),
                minute_basis_is_raw(root),
                parts,
                tuple(stamp(path) for path in sorted(factors.glob("*.parquet"))),
            )
        except OSError as exc:
            logger.warning("分时指标预热版本不可用，跳过历史缓存: %s", exc.strerror or type(exc).__name__)
            return None

    def _minute_dir_for(self, asset_type: str) -> Path:
        return self.store.data_dir / ("kline_etf_minute" if asset_type == "etf" else "kline_minute")

    def _minute_glob_for(self, asset_type: str) -> str:
        return parquet_glob(self._minute_dir_for(asset_type))

    def _maybe_adjust_minute(self, df: pl.DataFrame, asset_type: str) -> pl.DataFrame:
        """原始基准标记开启时应用读取时复权投影 (services/minute_adjust 三层架构)。

        标记未开启 (存量未迁移) 原样返回, 行为与旧版逐字节一致; 投影异常也按原样
        返回 (fail-open, 与日K缺因子语义一致), 不让复权层破坏数据可用性。
        """
        if df.is_empty() or not minute_basis_is_raw(self.store.data_dir):
            return df
        try:
            return apply_minute_adjustment(df, self.store.data_dir, asset_type)
        except Exception as e:
            logger.warning("分钟复权投影失败, 按原始数据返回: %s", e)
            return df

    def _minute_partition_path(self, asset_type: str, trade_date: date) -> str | None:
        """单日分钟K分区文件路径; 不存在 (含存量未迁移的旧 symbol= 分区) 返回 None。"""
        path = self._minute_dir_for(asset_type) / f"date={trade_date.isoformat()}" / "part.parquet"
        return str(path) if path.exists() else None

    def get_minute(
        self,
        symbol: str,
        trade_date: date,
        asset_type: str = "stock",
    ) -> pl.DataFrame:
        """分钟K查询 — 优先直读当日分区文件 (免全树 footer IO), 分区缺失回退全树扫描。

        该查询在自选分时热路径上被每 tick、每客户端调用, 全树 glob 扫描成本随
        本地分钟历史线性增长; 单日数据按约定完整落在 date= 分区内, 谓词不变。
        """
        try:
            part = self._minute_partition_path(asset_type, trade_date)
            source = part if part is not None else self._minute_glob_for(asset_type)
            df = guarded_collect(
                pl.scan_parquet(source, glob=part is None)
                .filter((pl.col("symbol") == symbol) & (pl.col("datetime").dt.date() == trade_date))
                .sort("datetime")
            )
            return self._maybe_adjust_minute(df, asset_type)
        except Exception as e:  # noqa: BLE001
            logger.warning("分钟K查询失败: %s", e)
            return pl.DataFrame()

    def get_minute_batch(
        self,
        symbols: list[str],
        trade_date: date,
        asset_type: str = "stock",
    ) -> pl.DataFrame:
        """批量分钟K查询 — 多 symbol 一次 scan, 优先直读当日分区文件。

        用于自选列表分时图: 一次 predicate pushdown 读多只股票当日分钟K,
        避免逐只查询的 N 次 I/O; 单日直读避免全树扫描 (同 get_minute)。
        """
        if not symbols:
            return pl.DataFrame()
        try:
            part = self._minute_partition_path(asset_type, trade_date)
            source = part if part is not None else self._minute_glob_for(asset_type)
            df = guarded_collect(
                pl.scan_parquet(source, glob=part is None)
                .filter(
                    pl.col("symbol").is_in(symbols) & (pl.col("datetime").dt.date() == trade_date)
                )
                .sort(["symbol", "datetime"])
            )
            return self._maybe_adjust_minute(df, asset_type)
        except Exception as e:  # noqa: BLE001
            logger.warning("批量分钟K查询失败: %s", e)
            return pl.DataFrame()

    def get_minute_range(
        self,
        symbols: list[str],
        start: date,
        end: date,
        asset_type: str = "stock",
    ) -> pl.DataFrame:
        """多 symbol × 日期范围的分钟K查询 (分钟K精确回测用)。

        一次 scan_parquet + predicate pushdown 读多只股票在 [start, end] 内的所有分钟K。
        返回列: symbol, datetime, open, high, low, close, volume, amount。
        """
        if not symbols:
            return pl.DataFrame()
        try:
            parts = self._date_partition_files(self._minute_dir_for(asset_type), start, end)
            if parts is not None:
                if not parts:
                    return pl.DataFrame()
                lf = pl.scan_parquet(parts, glob=False)
            else:
                lf = pl.scan_parquet(self._minute_glob_for(asset_type))
            available = set(lf.collect_schema().names())
            select_cols = [
                c
                for c in ["symbol", "datetime", "open", "high", "low", "close", "volume", "amount"]
                if c in available
            ]
            df = guarded_collect(
                lf.select(select_cols)
                .filter(
                    pl.col("symbol").is_in(symbols)
                    & (pl.col("datetime").dt.date() >= start)
                    & (pl.col("datetime").dt.date() <= end)
                )
                .sort(["symbol", "datetime"]),
                streaming=True,
            )
            return self._maybe_adjust_minute(df, asset_type)
        except Exception as e:  # noqa: BLE001
            logger.warning("分钟K范围查询失败: %s", e)
            return pl.DataFrame()

    def get_minute_by_dates(
        self,
        symbols: list[str],
        dates: list[date],
        asset_type: str = "stock",
    ) -> pl.DataFrame:
        """按日期列表精确读取分钟K分区文件 (分钟K精确回测用)。

        与 get_minute_range 的区别: 后者扫描 [start, end] 区间全部日期的 parquet
        (触发日稀疏时会读大量无关日期 → 爆内存); 本方法只读 dates 里列出的日期
        对应的分区文件 (date=YYYY-MM-DD/part.parquet), 内存与回测区间长度解耦,
        只随触发日数量增长。

        缺失的日期分区直接跳过 (该日无分钟K数据)。
        返回列: symbol, datetime, open, high, low, close, volume, amount。
        """
        return self._maybe_adjust_minute(self._read_minute_dates(symbols, dates, asset_type), asset_type)

    def get_minute_for_backtest(self, symbols, dates, asset_type="stock") -> pl.DataFrame:
        """Return trade-date exchange prices for replay and fills."""
        from app.services.minute_adjust import legacy_minutes_at_trade_price

        raw_basis = minute_basis_is_raw(self.store.data_dir)
        frame = self._read_minute_dates(symbols, dates, asset_type)
        if not raw_basis and minute_basis_is_raw(self.store.data_dir):
            # Migration atomically replaced the partitions during our read.
            return self._read_minute_dates(symbols, dates, asset_type)
        if raw_basis:
            return frame
        return legacy_minutes_at_trade_price(frame, self.store.data_dir, asset_type)

    def _read_minute_dates(self, symbols, dates, asset_type) -> pl.DataFrame:
        if not symbols or not dates:
            return pl.DataFrame()
        base = self._minute_dir_for(asset_type)
        # 收集存在的分区文件路径, 避免对不存在的文件 scan 报错
        parts: list[str] = []
        for d in dates:
            path = base / f"date={d.isoformat()}" / "part.parquet"
            if path.exists():
                parts.append(str(path))
        if not parts:
            return pl.DataFrame()
        try:
            lf = pl.scan_parquet(parts, glob=False)
            available = set(lf.collect_schema().names())
            select_cols = [
                c
                for c in ["symbol", "datetime", "open", "high", "low", "close", "volume", "amount"]
                if c in available
            ]
            df = guarded_collect(
                lf.select(select_cols)
                .filter(pl.col("symbol").is_in(symbols))
                .sort(["symbol", "datetime"]),
                streaming=True,
            )
            return df
        except Exception as e:  # noqa: BLE001
            logger.warning("分钟K按日期查询失败: %s", e)
            return pl.DataFrame()

    # ================================================================
    # Polars 查询内部方法
    # ================================================================

    def _compute_enriched_range(self, df: pl.DataFrame) -> pl.DataFrame:
        """对14列enriched数据即时计算完整指标+信号。输入应含足够预热行数。"""
        from app.indicators.pipeline import (
            compute_indicators,
            compute_limit_signals,
            compute_signals,
            filter_halt_days,
        )

        if df.is_empty() or df.height < 2:
            return df
        # 兜底过滤历史脏数据中的停牌日 (close 可能被填充为前收盘价)
        df = filter_halt_days(df)
        if df.is_empty() or df.height < 2:
            return df
        try:
            df = compute_indicators(df)
            df = compute_signals(df)
            instruments = self.get_instruments()
            df = compute_limit_signals(
                df,
                instruments,
                historical_shares=self.get_historical_shares(),
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("on-demand compute failed: %s", e)
        return df

    def _compute_index_enriched_range(self, df: pl.DataFrame) -> pl.DataFrame:
        """指数只计算通用技术指标和通用信号，跳过涨跌停/股本/市值逻辑。"""
        from app.indicators.pipeline import compute_indicators, compute_signals

        if df.is_empty() or df.height < 2:
            return df
        try:
            df = compute_indicators(df)
            df = compute_signals(df)
        except Exception as e:  # noqa: BLE001
            logger.warning("index on-demand compute failed: %s", e)
        return df

    def _scan_hk_enriched_symbol(self, symbol: str, start: date, end: date) -> pl.DataFrame:
        """扫 ``kline_hk_enriched`` 单标的 → **14 列存储窄表** (指标读时重算)。

        与 :meth:`_scan_daily_symbol` 同构, 只差 glob。``scan_enriched_parquet`` 钉了
        ``ENRICHED_STORAGE_SCHEMA``, 所以返回列集是稳定的, 不会因某次落盘多带一列
        而让下游 schema 漂移。
        """
        try:
            lf = (
                scan_enriched_parquet(
                    self._hk_enriched_glob,
                    cast_options=pl.ScanCastOptions(integer_cast="allow-float"),
                )
                .filter(
                    (pl.col("symbol") == symbol)
                    & (pl.col("date") >= start)
                    & (pl.col("date") <= end)
                )
                .sort("date")
            )
            return guarded_collect(lf)
        except Exception as e:  # noqa: BLE001
            # glob 无匹配文件 = 从未同步过港股 enriched, 是正常状态而非故障 (与
            # api.hk 里 kline_hk_daily / kline_hk_index_daily 的查询失败同口径)。
            # 返回空帧由调用方如实报「无数据」, 不抛 500。
            logger.debug("港股 enriched 扫描失败 (可能尚未同步): %s", e)
            return pl.DataFrame()

    def _compute_hk_enriched_range(self, df: pl.DataFrame) -> pl.DataFrame:
        """港股 enriched 窄表 → 全套指标。与 :meth:`_compute_enriched_range` 同构。

        🔴 两处差别都是**市场差异住在数据里**而不是分支里 (架构守卫):
        ① 维表取 ``instruments_hk`` 而非 ``instruments``;
        ② ``market=Market.HK`` → 换手率的 volume 单位系数按「股」(A 股是「手」,
           差 100 倍), 且港股 ``has_price_limit=False`` → 限价列恒 null、大涨大跌
           都不记连板 (见 ``compute_limit_signals`` docstring)。
        ``historical_shares`` 恒 None: 港股没有财务股本历史链路, 换手率用维表当期
        ``float_shares`` —— 与 :func:`sync_hk_enriched` 落盘时完全同口径。
        """
        from app.indicators.pipeline import compute_all, filter_halt_days

        if df.is_empty() or df.height < 2:
            return df
        # 兜底过滤停牌日: 落盘前 compute_enriched 已滤过, 这里防历史脏数据。
        df = filter_halt_days(df)
        if df.is_empty() or df.height < 2:
            return df
        try:
            df = compute_all(
                df,
                self.get_hk_instruments(),
                historical_shares=None,
                market=Market.HK,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("港股 enriched 读时重算失败: %s", e)
        return df

    def get_hk_daily(self, symbol: str, start: date, end: date) -> pl.DataFrame:
        """单只港股日K (前复权 OHLC + 全套指标), 按 date **升序**。

        🔴 **只读 ``kline_hk_enriched``, 绝不回退 ``kline_hk_daily``**: 原始价没有
        前复权, 跨除净日的 MA/MACD 会失真, 而图表上看不出任何异常 —— 正是
        CONTRIBUTING §3 的「看起来对但错」。enriched 为空就返回空帧, 由 API 层如实
        报「未生成」(并用 :meth:`hk_daily_row_count` 归因), 而不是拿原始价充数。
        原始价并没有丢: 每行都带 ``raw_close`` / ``raw_high`` / ``raw_low``。

        与 A 股 :meth:`get_daily` 的差异 (刻意的, 见 ``services/kline_sync_hk`` 模块
        docstring): 无实时蜡烛注入、无 enriched_latest 缓存、无 daily_bootstrap
        补齐 —— 港股没有实时行情链路, 只有显式同步落盘的数据, 编不出「最新一根」。

        指标需要预热 (MA60 ≈ 60 交易日 ≈ 150 日历日), 故扫描窗口左端外扩 150 天,
        重算后再裁回 ``[start, end]`` —— 与 A 股同款, 否则区间头 60 根均线全空。
        """
        from datetime import timedelta

        df = self._scan_hk_enriched_symbol(
            symbol, start - timedelta(days=_HK_ENRICHED_WARMUP_DAYS), end
        )
        if df.is_empty():
            return df
        df = self._compute_hk_enriched_range(df)
        return (
            df.filter((pl.col("date") >= start) & (pl.col("date") <= end))
            .sort("date")
        )

    def hk_daily_row_count(self, symbol: str) -> int:
        """``kline_hk_daily`` 里该标的的行数 (0 = 从未同步过原始日K)。

        **只用于空态归因**: enriched 为空时区分「日K都没有」与「日K有但 enriched
        没算出来 / 被复权因子完整性凭据闸门拒算」—— 两者给用户的动作完全不同
        (前者去同步日K, 后者去重算 enriched)。不参与任何数值计算。

        走 polars 而不是 ``SELECT count(*)``: 只投影 ``symbol`` 一列 + 谓词下推,
        不必让 DuckDB 扫全表所有列。
        """
        try:
            lf = scan_daily_parquet(self._hk_daily_glob).filter(pl.col("symbol") == symbol)
            return int(guarded_collect(lf.select(pl.len())).item())
        except Exception as e:  # noqa: BLE001
            logger.debug("港股原始日K计数失败 (可能尚未同步): %s", e)
            return 0

    def _refresh_hk_enriched(self) -> None:
        """扫 ``kline_hk_enriched`` → **最新日全量快照** (每标的一行, 含全套指标)。

        与 :meth:`_refresh_index_enriched` 同构 (枚举日分区 → 读最新日 → scan 预热窗
        重算指标 → filter 回最新日), 两处差别都是**市场差异住在数据里**而不是分支里:
        ① 目录经 :func:`enriched_dirname` 查 ``_DIRNAMES`` 得出, 不写字面量;
        ② 指标重算走 :meth:`_compute_hk_enriched_range` (维表 ``instruments_hk`` +
        ``market=Market.HK`` → 换手率 volume 单位按「股」、限价列恒 null)。

        磁盘只有 14 列存储窄表, 所以**必须** scan 预热窗重算 —— 直接读最新日分区
        会得到一张没有任何指标列的表, 自选/监控规则无列可评估。

        失败一律降级为「缓存置空」而不抛: 港股 enriched 从未同步过是正常状态
        (与 :meth:`_scan_hk_enriched_symbol` 同口径), 由调用方如实报「无数据」。
        """
        try:
            enriched_dir = self.store.data_dir / enriched_dirname("stock", market=Market.HK)
            dates = (
                sorted(
                    p.name[len("date="):]
                    for p in enriched_dir.glob("date=*")
                    if p.is_dir() and p.name.startswith("date=")
                )
                if enriched_dir.exists()
                else []
            )
            if not dates:
                self._hk_enriched_cache = None
                self._hk_enriched_cache_date = None
                return
            latest = date.fromisoformat(dates[-1])
            df_latest = pl.read_parquet(enriched_dir / f"date={dates[-1]}" / "part.parquet")
            if df_latest.is_empty():
                self._hk_enriched_cache = None
                self._hk_enriched_cache_date = None
                return

            df_hist = guarded_collect(
                scan_enriched_parquet(
                    self._hk_enriched_glob,
                    cast_options=pl.ScanCastOptions(integer_cast="allow-float"),
                )
                .filter(pl.col("date") >= latest - timedelta(days=_HK_ENRICHED_WARMUP_DAYS))
                .sort(["symbol", "date"]),
                priority="background",
            )
            if df_hist.is_empty():
                self._hk_enriched_cache = None
                self._hk_enriched_cache_date = None
                return
            df_full = self._compute_hk_enriched_range(df_hist)
            self._hk_enriched_cache = df_full.filter(pl.col("date") == latest).sort(["symbol"])
            self._hk_enriched_cache_date = latest
        except Exception as e:  # noqa: BLE001
            logger.debug("港股 enriched 最新日缓存刷新跳过: %s", e)
            self._hk_enriched_cache = None
            self._hk_enriched_cache_date = None

    def get_hk_enriched_latest(
        self, *, symbols: Sequence[str] | None = None, refresh: bool = True
    ) -> tuple[pl.DataFrame, date | None]:
        """港股 enriched **最新日全量快照** + 该日日期。缓存冷时懒加载。

        这是 :meth:`get_enriched_latest` 的港股对位物 —— 自选/监控这类「每标的一行」
        的消费方需要它; 此前港股只有逐标的的 :meth:`get_hk_daily`, 拿最新日全量
        只能 N 次单标的 scan + N 次重算。

        ``refresh=False``: 缓存冷时**不**触发同步重建, 直接返回空表。供行情轮询
        这类热路径使用 (与 :meth:`get_enriched_latest_asset` 的 ``refresh`` 同语义),
        避免在 tick 线程上做 scan+compute 阻塞 A 股行情。

        ⚠️ 刻意**不**调 :meth:`_assert_daily_usable`: ``daily_health.assert_usable``
        只有 ``asset_type`` 维、没有 market 维, 拿它闸港股会去读 A 股的完整性凭据。
        港股的空态归因走 :meth:`hk_daily_row_count`。

        🔴 返回的帧**只含港股行**, 且与 A 股缓存物理隔离 (见 ``_hk_enriched_cache``
        声明处注释): 混表会让 A 股消费方静默读到港股行。
        """
        if self._hk_enriched_cache is None:
            if not refresh:
                return pl.DataFrame(), self._hk_enriched_cache_date
            self._refresh_hk_enriched()
        if self._hk_enriched_cache is None:
            return pl.DataFrame(), self._hk_enriched_cache_date
        frame = self._hk_enriched_cache
        if symbols is not None:
            frame = frame.filter(pl.col("symbol").is_in(list(symbols)))
        return frame, self._hk_enriched_cache_date

    def get_hk_enriched_range(
        self,
        start: date,
        end: date,
        symbols: list[str] | None = None,
        columns: list[str] | None = None,
    ) -> pl.DataFrame | None:
        """港股 enriched **批量区间**读取 → 只含**已落盘的存储列**, 按 symbol/date 升序。

        这是 A 股 :meth:`get_enriched_range` 的港股对位物, 供「一次拿多只标的一段
        历史」的消费方 (如自选「加入后涨跌幅」的基准价) 使用, 避免逐标的 N 次 scan。

        🔴 与 :meth:`get_hk_daily` 的本质区别: **绝不重算指标**。磁盘只有
        ``ENRICHED_STORAGE_SCHEMA`` 那 14 列窄表, 所以本方法只能用于价格/量额等
        存储列 (``close`` 是前复权收盘价, 已落盘), **不能**用于 MA/MACD 等指标列 ——
        那些列不在磁盘上, 会被直接剔除 (请求的全是指标列时整体返回 None), 不会悄悄
        补一列 null 冒充「算过了」。
        需要指标请走 :meth:`get_hk_daily` (单标的, 带预热窗重算)。

        窗口超过 ``_HK_ENRICHED_RANGE_MAX_DAYS`` 天、目录不存在/为空、扫描异常、
        请求列全非存储列 → 一律 None (fail-closed, 与 :meth:`get_enriched_range`
        的「全有或全无」语义对齐), 由调用方如实降级。

        结果按 ``(start, end, symbols, columns)`` 做**单条目**缓存 (None 也缓存):
        本方法在行情 tick 热路径上被反复调用, 每拍重扫会成为磁盘 IO 热点。
        失效挂在 :meth:`invalidate_hk_enriched` (落盘/刷新缓存时统一调)。

        ⚠️ 刻意**不**调 :meth:`_assert_daily_usable`: 理由同
        :meth:`get_hk_enriched_latest` —— 那份完整性凭据只有 asset_type 维、没有
        market 维, 拿它闸港股会去读 A 股的凭据。
        """
        if (end - start).days > _HK_ENRICHED_RANGE_MAX_DAYS:
            return None
        keep = (
            [c for c in dict.fromkeys(columns) if c in ENRICHED_STORAGE_SCHEMA]
            if columns else None
        )
        if keep is not None and not keep:
            return None
        key = (start, end, tuple(symbols or ()), tuple(columns or ()))
        snapshot = self._hk_enriched_range_snapshot
        if snapshot is not None and snapshot[0] == key:
            return snapshot[1]

        df: pl.DataFrame | None = None
        try:
            lf = (
                scan_enriched_parquet(
                    self._hk_enriched_glob,
                    cast_options=pl.ScanCastOptions(integer_cast="allow-float"),
                )
                .filter((pl.col("date") >= start) & (pl.col("date") <= end))
            )
            if symbols is not None:
                lf = lf.filter(pl.col("symbol").is_in(list(symbols)))
            if keep:
                lf = lf.select(keep)
            collected = guarded_collect(lf.sort(["symbol", "date"]), priority="background")
            df = None if collected.is_empty() else collected
        except Exception as e:  # noqa: BLE001
            # glob 无匹配文件 = 从未同步过港股 enriched, 是正常状态而非故障
            # (与 :meth:`_scan_hk_enriched_symbol` 同口径)。
            logger.debug("港股 enriched 区间扫描失败 (可能尚未同步): %s", e)
        self._hk_enriched_range_snapshot = (key, df)
        return df

    def invalidate_hk_enriched(self) -> None:
        """失效港股 enriched 最新日快照与批量区间缓存; 下次读取按新落盘数据懒加载。

        与 ETF/指数同款「只失效不重建」: 没有港股自选的用户不该在同步管道后
        白付一次全量 scan+compute。
        """
        self._hk_enriched_cache = None
        self._hk_enriched_cache_date = None
        self._hk_enriched_range_snapshot = None

    def _filter_cached(
        self, cached: pl.DataFrame, symbol: str, columns: list[str] | None
    ) -> pl.DataFrame:
        df = cached.filter(pl.col("symbol") == symbol)
        if columns and not df.is_empty():
            existing = [c for c in columns if c in df.columns]
            df = df.select(existing)
        return df

    def _filter_cached_batch(
        self, cached: pl.DataFrame, symbols: list[str], columns: list[str] | None
    ) -> pl.DataFrame:
        df = cached.filter(pl.col("symbol").is_in(symbols))
        if columns and not df.is_empty():
            existing = [c for c in columns if c in df.columns]
            df = df.select(existing)
        return df.sort(["symbol", "date"])

    @staticmethod
    def _date_partition_files(directory: Path | None, start: date, end: date) -> list[str] | None:
        """列出目录内落在 [start, end] 的 date=YYYY-MM-DD 分区 parquet 文件。

        返回 None 表示目录不存在或含非 date= 旧布局 (如 symbol= 分区/根平铺 parquet)，
        调用方回退到全树 glob 扫描。返回空列表表示纯按日分区目录在该区间内无文件。
        """
        if directory is None or not directory.exists():
            return None
        start_s = start.isoformat()
        end_s = end.isoformat()
        matched_dirs: list[tuple[str, str]] = []
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    name = entry.name
                    if name.startswith("."):
                        continue
                    if entry.is_dir():
                        if not name.startswith("date="):
                            return None
                        day_str = name[5:]
                        if len(day_str) != 10 or day_str[4] != "-" or day_str[7] != "-":
                            return None
                        if start_s <= day_str <= end_s:
                            matched_dirs.append((day_str, entry.path))
                    elif name.endswith(".parquet"):
                        return None
        except OSError:
            return None
        matched_dirs.sort(key=lambda item: item[0])
        files: list[str] = []
        for _, part_dir in matched_dirs:
            try:
                with os.scandir(part_dir) as sub:
                    part_files = [
                        f.path for f in sub
                        if f.name.endswith(".parquet") and f.is_file()
                    ]
                part_files.sort()
                files.extend(part_files)
            except OSError:
                return None
        return files

    def _enriched_source_for_range(self, dirname: str, fallback_glob: str, start: date, end: date) -> tuple[str | list[str], bool] | None:
        """为按日分区 enriched 表解析 [start, end] 的扫描源 (source, use_glob)。

        返回 None 表示区间内无分区文件，调用方直接返回空表。
        """
        store = getattr(self, "store", None)
        data_dir = getattr(store, "data_dir", None)
        if data_dir is not None:
            files = self._date_partition_files(data_dir / dirname, start, end)
            if files is not None:
                if not files:
                    return None
                return files, False
        return fallback_glob, True

    def _scan_daily_symbol(self, symbol: str, start: date, end: date, columns: list[str] | None) -> pl.DataFrame:
        try:
            existing: list[str] | None = None
            if columns:
                existing = [c for c in columns if c in ENRICHED_STORAGE_SCHEMA]
                if not existing:
                    return pl.DataFrame()
            resolved = self._enriched_source_for_range("kline_daily_enriched", self._enriched_glob, start, end)
            if resolved is None:
                return pl.DataFrame()
            source, use_glob = resolved
            lf = scan_enriched_parquet(
                source,
                glob=use_glob,
                hive_partitioning=True,
                cast_options=pl.ScanCastOptions(integer_cast="allow-float"),
            ).filter(
                (pl.col("symbol") == symbol)
                & (pl.col("date") >= start)
                & (pl.col("date") <= end)
            ).sort("date")
            if existing:
                lf = lf.select(existing)
            return guarded_collect(lf)
        except Exception as e:  # noqa: BLE001
            logger.warning("日K查询失败: %s", e)
            return pl.DataFrame()

    def _scan_daily_batch(
        self, symbols: list[str], start: date, end: date, columns: list[str] | None
    ) -> pl.DataFrame:
        try:
            existing: list[str] | None = None
            if columns:
                existing = [c for c in columns if c in ENRICHED_STORAGE_SCHEMA]
                if not existing:
                    return pl.DataFrame()
            resolved = self._enriched_source_for_range("kline_daily_enriched", self._enriched_glob, start, end)
            if resolved is None:
                return pl.DataFrame()
            source, use_glob = resolved
            lf = scan_enriched_parquet(
                source,
                glob=use_glob,
                hive_partitioning=True,
                cast_options=pl.ScanCastOptions(integer_cast="allow-float"),
            ).filter(
                (pl.col("symbol").is_in(symbols))
                & (pl.col("date") >= start)
                & (pl.col("date") <= end)
            ).sort(["symbol", "date"])
            if existing:
                lf = lf.select(existing)
            return guarded_collect(lf)
        except Exception as e:  # noqa: BLE001
            logger.warning("日K批量查询失败: %s", e)
            return pl.DataFrame()

    def _scan_index_daily_symbol(
        self, symbol: str, start: date, end: date, columns: list[str] | None
    ) -> pl.DataFrame:
        try:
            existing: list[str] | None = None
            if columns:
                existing = [c for c in columns if c in ENRICHED_STORAGE_SCHEMA]
                if not existing:
                    return pl.DataFrame()
            resolved = self._enriched_source_for_range("kline_index_enriched", self._index_enriched_glob, start, end)
            if resolved is None:
                return pl.DataFrame()
            source, use_glob = resolved
            lf = scan_enriched_parquet(
                source,
                glob=use_glob,
                hive_partitioning=True,
                cast_options=pl.ScanCastOptions(integer_cast="allow-float"),
            ).filter(
                (pl.col("symbol") == symbol)
                & (pl.col("date") >= start)
                & (pl.col("date") <= end)
            ).sort("date")
            if existing:
                lf = lf.select(existing)
            return guarded_collect(lf)
        except Exception as e:  # noqa: BLE001
            logger.warning("指数日K查询失败: %s", e)
            return pl.DataFrame()

    def _scan_etf_daily_symbol(
        self, symbol: str, start: date, end: date, columns: list[str] | None
    ) -> pl.DataFrame:
        try:
            existing: list[str] | None = None
            if columns:
                existing = [c for c in columns if c in ENRICHED_STORAGE_SCHEMA]
                if not existing:
                    return pl.DataFrame()
            resolved = self._enriched_source_for_range("kline_etf_enriched", self._etf_enriched_glob, start, end)
            if resolved is None:
                return pl.DataFrame()
            source, use_glob = resolved
            lf = scan_enriched_parquet(
                source,
                glob=use_glob,
                hive_partitioning=True,
                cast_options=pl.ScanCastOptions(integer_cast="allow-float"),
            ).filter(
                (pl.col("symbol") == symbol)
                & (pl.col("date") >= start)
                & (pl.col("date") <= end)
            ).sort("date")
            if existing:
                lf = lf.select(existing)
            return guarded_collect(lf)
        except Exception as e:  # noqa: BLE001
            logger.debug("ETF 日K查询跳过: %s", e)
            return pl.DataFrame()

    def _merge_cached_and_scan(
        self,
        cached: pl.DataFrame,
        cache_date: date,
        symbol: str,
        start: date,
        end: date,
        columns: list[str] | None,
    ) -> pl.DataFrame:
        """合并缓存部分 + scan 历史部分。

        历史部分用 strict < cache_date, 避免与缓存重复。
        两部分 schema 可能不一致 (增量 vs 全量), concat 前对齐列。
        """
        hist = self._scan_daily_symbol(symbol, start, cache_date, columns)
        cached_part = self._filter_cached(cached, symbol, columns)
        if hist.is_empty():
            return cached_part
        if cached_part.is_empty():
            return hist
        # 去重: 历史部分可能包含 cache_date, 去掉后再合并
        hist = hist.filter(pl.col("date") < cache_date)
        # 对齐列: 取交集, 统一类型
        common_cols = [c for c in hist.columns if c in cached_part.columns]
        hist = hist.select(common_cols)
        cached_part = cached_part.select(common_cols)
        # 统一类型: 历史可能是 Float64, 缓存可能是 Int64, 统一为 cast
        for c in common_cols:
            if hist[c].dtype != cached_part[c].dtype:
                # 统一到更宽的类型
                target = hist[c].dtype if hist.height > cached_part.height else cached_part[c].dtype
                hist = hist.with_columns(pl.col(c).cast(target))
                cached_part = cached_part.with_columns(pl.col(c).cast(target))
        return pl.concat([hist, cached_part])

    # ================================================================
    # DuckDB 查询 (冷路径: 统计/元数据/自定义SQL)
    # ================================================================

    @staticmethod
    def _scan_date_partition_dirs(directory: Path | None) -> list[tuple[date, str]] | None:
        """返回纯按日分区目录内所有 (date, dir_path) 列表(降序); 遇非 date= 旧布局返回 None。"""
        if directory is None or not directory.exists():
            return None
        days: list[tuple[date, str]] = []
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    name = entry.name
                    if name.startswith("."):
                        continue
                    if entry.is_dir():
                        if not name.startswith("date="):
                            return None
                        try:
                            day = date.fromisoformat(name[5:])
                        except ValueError:
                            return None
                        days.append((day, entry.path))
                    elif name.endswith(".parquet"):
                        return None
        except OSError:
            return None
        days.sort(key=lambda item: item[0], reverse=True)
        return days

    def latest_minute_date(self, symbol: str, asset_type: str = "stock") -> date | None:
        # 优先按最新日期目录倒序探查最近 5 个分区 (活跃股首分区即命中, ~2ms);
        # 长期停牌/旧 symbol= 布局回退 DuckDB 视图扫描。
        store = getattr(self, "store", None)
        if getattr(store, "data_dir", None) is not None:
            dirs = self._scan_date_partition_dirs(self._minute_dir_for(asset_type))
            if dirs is not None:
                if not dirs:
                    return None
                for day, part_dir in dirs[:5]:
                    try:
                        with os.scandir(part_dir) as sub:
                            parts = [f.path for f in sub if f.name.endswith(".parquet") and f.is_file()]
                        if not parts:
                            continue
                        hit = guarded_collect(
                            pl.scan_parquet(parts, glob=False)
                            .select("symbol")
                            .filter(pl.col("symbol") == symbol)
                            .limit(1)
                        )
                        if not hit.is_empty():
                            return day
                    except Exception:  # noqa: BLE001
                        break

        # 注意: 必须走 execute_one (cursor+close)。直连 self.db.execute(...).fetchone()
        # 的未消费结果集会把首个分区 parquet 的句柄钉在共享连接上, Windows 下阻塞
        # 同步写入的 os.replace → 个股分时"补齐数据"500。
        table = "kline_etf_minute" if asset_type == "etf" else "kline_minute"
        try:
            row = self.execute_one(
                f"SELECT max(CAST(datetime AS DATE)) FROM {table} WHERE symbol = ?",
                [symbol],
            )
            if row and row[0]:
                return row[0] if isinstance(row[0], date) else date.fromisoformat(str(row[0]))
        except duckdb.CatalogException:
            pass
        return None

    def latest_minute_date_global(self) -> date | None:
        """全市场最近分钟K日期 (不分 symbol)。用于非交易日回退到上一交易日。"""
        try:
            row = self.execute_one(
                "SELECT max(CAST(datetime AS DATE)) FROM kline_minute",
            )
            if row and row[0]:
                return row[0] if isinstance(row[0], date) else date.fromisoformat(str(row[0]))
        except Exception:  # noqa: BLE001
            return None

    def earliest_daily_date(self) -> date | None:
        """本地日K数据的最早日期。"""
        try:
            res = self.execute_one(
                "SELECT min(date) FROM kline_daily",
            )
            if res and res[0]:
                d = res[0]
                return d if isinstance(d, date) else date.fromisoformat(str(d))
        except Exception:  # noqa: BLE001
            return None
        return None

    def earliest_minute_date(self) -> date | None:
        """本地分钟K数据的最早日期。"""
        try:
            res = self.execute_one(
                "SELECT min(CAST(datetime AS DATE)) FROM kline_minute",
            )
            if res and res[0]:
                d = res[0]
                return d if isinstance(d, date) else date.fromisoformat(str(d))
        except Exception:  # noqa: BLE001
            return None
        return None

    def list_minute_dates(self, start: date, end: date, asset_type: str = "stock") -> list[date]:
        """枚举 [start, end] 内存在的分钟K分区日 (目录名直读, 零 parquet 扫描)。

        分钟回测按交易日精确对日: 缺分区的日子由调用方显式跳过,
        不做"回退最近分区" (那是实盘策略的语义, 回放会串日)。
        """
        dirname = "kline_minute" if asset_type == "stock" else f"kline_{asset_type}_minute"
        minute_dir = self.store.data_dir / dirname
        if not minute_dir.exists():
            return []
        out: list[date] = []
        for entry in minute_dir.iterdir():
            if not (entry.is_dir() and entry.name.startswith("date=")):
                continue
            try:
                day = date.fromisoformat(entry.name[5:])
            except ValueError:
                continue
            if start <= day <= end:
                out.append(day)
        out.sort()
        return out

    def latest_daily_date(self) -> date | None:
        """本地日K数据的最新日期。"""
        store = getattr(self, "store", None)
        data_dir = getattr(store, "data_dir", None)
        if data_dir is not None:
            dirs = self._scan_date_partition_dirs(data_dir / "kline_daily")
            if dirs is not None:
                import pyarrow.parquet as pq

                for day, part_dir in dirs:
                    try:
                        with os.scandir(part_dir) as sub:
                            part_paths = [f.path for f in sub if f.name.endswith(".parquet") and f.is_file()]
                        if any(pq.read_metadata(p).num_rows > 0 for p in part_paths):
                            return day
                    except Exception:  # noqa: BLE001
                        break
                return None
        try:
            res = self.execute_one(
                "SELECT max(date) FROM kline_daily",
            )
            if res and res[0]:
                d = res[0]
                return d if isinstance(d, date) else date.fromisoformat(str(d))
        except Exception:  # noqa: BLE001
            return None
        return None

    def latest_enriched_date(self, asset_type: str = "stock") -> date | None:
        """Return the newest partition available to matrix-native consumers."""
        dirname = enriched_dirname(asset_type)
        root = self.store.data_dir / dirname
        latest: date | None = None
        if not root.exists():
            return None
        for partition in root.glob("date=*"):
            try:
                value = date.fromisoformat(partition.name.removeprefix("date="))
            except ValueError:
                continue
            if latest is None or value > latest:
                latest = value
        return latest

    def get_matrix_data_generation(self, asset_type: str = "stock") -> str:
        """Return the stable generation for managed enriched readers."""
        return get_enriched_generation(self.store.data_dir, asset_type)

    def get_enriched_generation_snapshot(self, asset_type: str = "stock") -> EnrichedGenerationSnapshot:
        return get_enriched_generation_snapshot(self.store.data_dir, asset_type)

    def _bump_matrix_data_generation(self, asset_type: str) -> str:
        return bump_enriched_generation(self.store.data_dir, asset_type)

    def symbols_lagging(self, reference_date: date, min_gap_days: int = 3) -> list[str]:
        """返回日K覆盖落后的标的: 其最新 bar 早于 reference_date - min_gap_days。

        全局 max(date) 只要有一只票有今日数据就成立, 会掩盖停牌/复牌/一直拉失败而
        掉队的个股缺口。此方法按 symbol 聚合最新日期, 找出掉队者。只读, 不改数据。
        """
        from datetime import timedelta

        try:
            cutoff = reference_date - timedelta(days=min_gap_days)
            rows = self.execute_all(
                "SELECT symbol, max(date) AS mx FROM kline_daily "
                "GROUP BY symbol HAVING max(date) < ? ORDER BY mx",
                [cutoff],
            )
            return [r[0] for r in rows if r and r[0]]
        except Exception:
            return []

    def _latest_enriched_date_duckdb(self) -> date | None:
        try:
            res = self.execute_one(
                "SELECT max(date) FROM kline_enriched",
            )
            if res and res[0]:
                d = res[0]
                return d if isinstance(d, date) else date.fromisoformat(str(d))
        except Exception:  # noqa: BLE001
            return None
        return None

    # ================================================================
    # 写入 (Pipeline / Sync)
    # ================================================================

    def append_daily(self, df: pl.DataFrame) -> None:
        """按日分区写入日K数据 (merge-upsert)。"""
        if df.is_empty():
            return
        self._write_daily_partition(df, "kline_daily")

    def append_enriched(self, df: pl.DataFrame) -> None:
        """按日分区写入 enriched 数据 (merge-upsert)。磁盘仅写入 14 列存储列。"""
        if df.is_empty():
            return
        from app.indicators.pipeline import ENRICHED_STORAGE_COLS

        storage_cols = [c for c in ENRICHED_STORAGE_COLS if c in df.columns]
        df_storage = df.select(storage_cols)
        self._write_daily_partition(df_storage, "kline_daily_enriched")

    def append_index_daily(self, df: pl.DataFrame) -> None:
        """按日分区写入指数日K数据 (merge-upsert)。"""
        if df.is_empty():
            return
        self._write_daily_partition(df, "kline_index_daily")

    def append_index_enriched(self, df: pl.DataFrame) -> None:
        """按日分区写入指数 enriched 数据。磁盘仅写入通用基础行情窄表。"""
        if df.is_empty():
            return
        from app.indicators.pipeline import ENRICHED_STORAGE_COLS

        storage_cols = [c for c in ENRICHED_STORAGE_COLS if c in df.columns]
        df_storage = df.select(storage_cols)
        self._write_daily_partition(df_storage, "kline_index_enriched")

    def append_etf_daily(self, df: pl.DataFrame) -> None:
        """按日分区写入 ETF 日K数据 (merge-upsert)。"""
        if df.is_empty():
            return
        self._write_daily_partition(df, "kline_etf_daily")

    def append_etf_enriched(self, df: pl.DataFrame) -> None:
        """按日分区写入 ETF enriched 数据。磁盘仅写入基础行情窄表。"""
        if df.is_empty():
            return
        from app.indicators.pipeline import ENRICHED_STORAGE_COLS

        storage_cols = [c for c in ENRICHED_STORAGE_COLS if c in df.columns]
        df_storage = df.select(storage_cols)
        self._write_daily_partition(df_storage, "kline_etf_enriched")

    def append_hk_daily(self, df: pl.DataFrame) -> None:
        """按日分区写入**港股**日K数据 (merge-upsert) → ``kline_hk_daily/``。

        目录名经 :func:`daily_dirname` 取, 不写字面量 —— 「港股落哪个目录」只允许
        有 ``_DIRNAMES`` 一处定义。
        """
        if df.is_empty():
            return
        self._write_daily_partition(df, daily_dirname("stock", market=Market.HK))

    def append_hk_enriched(self, df: pl.DataFrame) -> None:
        """按日分区写入**港股** enriched 数据 → ``kline_hk_enriched/``。

        与 A 股同款: 磁盘仅写 ``ENRICHED_STORAGE_COLS`` 窄表, 其余列读时重算。
        """
        if df.is_empty():
            return
        from app.indicators.pipeline import ENRICHED_STORAGE_COLS

        storage_cols = [c for c in ENRICHED_STORAGE_COLS if c in df.columns]
        df_storage = df.select(storage_cols)
        self._write_daily_partition(df_storage, enriched_dirname("stock", market=Market.HK))
        # 落盘即失效最新日快照: 否则同步完自选仍读旧缓存 (与 save_index_instruments
        # 写完即失效维表缓存同一纪律)。
        self.invalidate_hk_enriched()

    def append_hk_index_enriched(self, df: pl.DataFrame) -> None:
        """按日分区写入**港股指数** enriched → ``kline_hk_index_enriched/``。

        与 :meth:`append_hk_enriched` 同款: 磁盘仅写 ``ENRICHED_STORAGE_COLS`` 窄表,
        其余列读时重算。目录名经 :func:`enriched_dirname` 查 ``_DIRNAMES`` 得出,
        不写字面量。

        ⚠️ 港股指数 enriched **必须**由 ``compute_enriched(..., market=Market.HK)``
        产出后再传进来 (换手率 volume 单位系数按市场取值)。指数无流通股本,
        调用方应传 ``instruments=None`` → 不产换手率/涨跌停信号列。
        """
        if df.is_empty():
            return
        from app.indicators.pipeline import ENRICHED_STORAGE_COLS

        storage_cols = [c for c in ENRICHED_STORAGE_COLS if c in df.columns]
        df_storage = df.select(storage_cols)
        self._write_daily_partition(df_storage, enriched_dirname("index", market=Market.HK))

    def append_daily_asset(
        self, asset_type: str, df: pl.DataFrame, *, market: object = Market.CN
    ) -> None:
        """按 (资产类型, 市场) 写入日K。

        **刻意不写 ``if market == HK`` 分支** —— 目录名全部经 :func:`daily_dirname`
        从 ``_DIRNAMES`` 查表得出 (``tests/test_market_architecture_guard.py`` 会拦
        市场字面量分支)。市场差异住在查表里, 不住在控制流里: 分支会漏, 表不会。

        ``market`` 仅关键字且默认 CN → 存量调用方零改动, A 股目录名逐字不变
        (stock→kline_daily / index→kline_index_daily / etf→kline_etf_daily)。
        港股 ETF 等未登记组合由 ``daily_dirname`` 抛 KeyError/ValueError, 不静默回退。
        """
        if df.is_empty():
            return
        self._write_daily_partition(df, daily_dirname(asset_type, market=market))

    def replace_daily_rows(
        self, asset_type: str, day: date, incoming: pl.DataFrame, *,
        symbols: list[str] | None, backup_dir: Path, remove_symbols: list[str] | None = None,
    ) -> None:
        """修正一个日期的指定股票; symbols=None 仅用于无法读取的整日分区。

        备份与写入在同一仓库写锁内, 失败保留备份。其他日期不参与改写。
        """
        import shutil

        part = self.store.data_dir / daily_dirname(asset_type) / f"date={day}"
        self._validate_repair_path(part)
        self._validate_repair_path(backup_dir)
        removals = set(remove_symbols or [])
        if ((incoming.is_empty() and not removals)
                or not {"symbol", "date"}.issubset(incoming.columns)
                or incoming.filter(pl.col("date") != day).height):
            raise ValueError("修补日K为空或日期与目标分区不符")
        received = set(incoming["symbol"].to_list())
        if symbols is not None and not (received | removals).issubset(symbols):
            raise ValueError("修补日K超出目标股票范围")
        if received & removals:
            raise ValueError("修补和清理的股票不能重叠")
        if symbols is not None and set(symbols) != received | removals:
            raise ValueError("修补日K不完整, 不能丢弃尚未获取的股票")
        paths = sorted(part.glob("*.parquet"))
        fingerprints = {p: self._partition_fingerprint(p) for p in paths}
        if removals - self.daily_repair_nontrading_symbols(asset_type, day, sorted(removals)):
            raise ValueError("无法确认待清理记录为非交易记录, 原数据保持不变")
        base = pl.DataFrame()
        if symbols is not None and paths:
            base = pl.concat([pl.read_parquet(p, glob=False) for p in paths], how="diagonal_relaxed")
            base = base.filter(~pl.col("symbol").is_in(symbols))
        merged = pl.concat([base, incoming], how="diagonal_relaxed").unique(
            subset=["symbol", "date"], keep="last",
        ).sort(["symbol", "date"])
        if merged.is_empty():
            raise ValueError("清理后整日日K为空, 需要完整日K数据, 原数据保持不变")
        with self._write_lock:
            if {p: self._partition_fingerprint(p) for p in part.glob("*.parquet")} != fingerprints:
                raise ValueError("日K在修补期间发生变化, 请重新自检")
            backup_dir.mkdir(parents=True, exist_ok=True)
            for path in paths:
                self._validate_repair_path(path)
                shutil.copy2(path, backup_dir / path.name)
            part.mkdir(parents=True, exist_ok=True)
            out = part / "part.parquet"
            self._atomic_write_parquet(merged, out)
            for path in paths:
                if path != out:
                    path.unlink()

    def validate_daily_repair_target(self, asset_type: str, day: date) -> None:
        self._validate_repair_path(self.store.data_dir / daily_dirname(asset_type) / f"date={day}")

    def daily_repair_nontrading_symbols(self, asset_type: str, day: date, symbols: list[str]) -> set[str]:
        """仅确认本地已有的上市前、零成交及旧日快照遗留, 不从源的空返回推断停牌。

        零成交判据沿用 filter_halt_days; 重复行必须全部有依据, 防止删掉同股真实成交。
        指数的零成交量可能是源缺字段, 不套用股票/ETF 的清理规则。
        """
        if not symbols or asset_type not in {"stock", "etf"}:
            return set()
        part = self.store.data_dir / daily_dirname(asset_type) / f"date={day}"
        self._validate_repair_path(part)
        frames = []
        for path in sorted(part.glob("*.parquet")):
            self._validate_repair_path(path)
            scan = pl.scan_parquet(path, glob=False)
            columns = set(scan.collect_schema().names())
            if "symbol" not in columns:
                return set()
            frames.append(scan.filter(pl.col("symbol").is_in(symbols)).select(
                [c for c in ("symbol", "volume", "amount", "quote_ts") if c in columns],
            ).collect())
        if not frames:
            return set()
        rows = pl.concat(frames, how="diagonal_relaxed")
        eligible = pl.lit(False)
        if {"volume", "amount"}.issubset(rows.columns):
            eligible = eligible | ((pl.col("volume").cast(pl.Float64, strict=False) == 0)
                                   & (pl.col("amount").cast(pl.Float64, strict=False) == 0))
        if "quote_ts" in rows.columns:
            start_ms = int(datetime.combine(day, dt_time.min, tzinfo=CN_TZ).timestamp() * 1000)
            ts = pl.col("quote_ts").cast(pl.Int64, strict=False)
            eligible = eligible | ((ts > 0) & (ts < start_ms))
        instruments = self.get_instruments_asset(asset_type)
        if {"symbol", "listing_date"}.issubset(instruments.columns):
            prelisting = instruments.filter(
                pl.col("listing_date").cast(pl.Date, strict=False) > day,
            )["symbol"].to_list()
            eligible = eligible | pl.col("symbol").is_in(prelisting)
        confirmed = rows.group_by("symbol").agg(eligible.fill_null(False).all().alias("nontrading"))
        return set(confirmed.filter(pl.col("nontrading"))["symbol"].to_list())

    def daily_repair_files(self, asset_type: str, *, market: object = Market.CN) -> list[Path]:
        """重算原始历史前验证全部输入路径, 不沿目录或文件链接读取。

        ``market`` 只用于经 :func:`daily_dirname` 查目录名 (港股 → ``kline_hk_daily``),
        不引入市场字面量分支 —— 差异住在 ``_DIRNAMES`` 表里。
        """
        base = self.store.data_dir / daily_dirname(asset_type, market=market)
        self._validate_repair_path(base)
        paths = sorted(base.glob("date=*/*.parquet"))
        for path in paths:
            self._validate_repair_path(path)
        return paths

    def daily_repair_universe(self, asset_type: str, day: date) -> tuple[list[str], set[str]]:
        """整日回补清单含当前维表和最近前/后完整分区, 保留历史退市标的。

        另返回当日尚可读取的标的: 上游若遗漏这些行, 不能因替换损坏分片把它们丢掉。
        """
        base = self.store.data_dir / daily_dirname(asset_type)

        def read_symbols(part: Path) -> tuple[set[str], bool]:
            paths = list(part.glob("*.parquet"))
            symbols: set[str] = set()
            complete = bool(paths)
            for path in paths:
                self._validate_repair_path(path)
                try:
                    symbols.update(pl.read_parquet(path, glob=False, columns=["symbol"])["symbol"].drop_nulls().to_list())
                except (OSError, pl.exceptions.PolarsError):
                    complete = False
            return symbols, complete

        known, complete = read_symbols(base / f"date={day}")
        instruments = self.get_instruments_asset(asset_type)
        pool = set(instruments["symbol"].drop_nulls().to_list()) if not instruments.is_empty() and "symbol" in instruments.columns else set()
        parts = []
        for part in base.glob("date=*"):
            try:
                value = date.fromisoformat(part.name[5:])
                if value != day:
                    parts.append((value, part))
            except ValueError:
                continue
        for before in (True, False):
            ordered = sorted((p for p in parts if (p[0] < day) == before),
                             key=lambda item: abs((item[0] - day).days))
            for _, part in ordered:
                values, readable = read_symbols(part)
                if values and readable:
                    pool.update(values)
                    break
        if not (pool | known) or (not pool and not complete):
            raise ValueError("无法确定整日回补的标的清单, 请先同步对应资产的维表")
        return sorted(pool | known), known

    def _validate_repair_path(self, path: Path) -> None:
        root = self.store.data_dir.resolve()
        relative = path.relative_to(self.store.data_dir)
        candidate = self.store.data_dir
        for name in relative.parts:
            candidate /= name
            if candidate.is_symlink():
                raise ValueError("日K目录包含链接, 请手动检查目录后再修补")
        if not path.resolve().is_relative_to(root):
            raise ValueError("修补目标位于数据目录以外")

    def replace_enriched_rows(
        self, asset_type: str, frame: pl.DataFrame, *, start: date,
        symbols: list[str], publication: EnrichedPublication,
    ) -> int:
        """发布受影响股票从 start 起的基础指标, 保留同分区其他股票。

        同时处理停牌过滤后消失的旧行, 避免仅 upsert 留下旧的错误状态。
        调用方负责一次逻辑重算的 publication.commit()。
        """
        base = self.store.data_dir / enriched_dirname(asset_type)
        dates = {date.fromisoformat(p.name[5:]) for p in base.glob("date=*") if p.is_dir()}
        if not frame.is_empty():
            dates.update(frame["date"].to_list())
        written = 0
        for day in sorted(d for d in dates if d >= start):
            part = base / f"date={day}"
            self._validate_repair_path(part)
            paths = sorted(part.glob("*.parquet"))
            for path in paths:
                self._validate_repair_path(path)
            fingerprints = {p: self._partition_fingerprint(p) for p in paths}
            existing = (pl.concat([pl.read_parquet(p, glob=False) for p in paths], how="diagonal_relaxed")
                        if paths else pl.DataFrame())
            keep = existing.filter(~pl.col("symbol").is_in(symbols)) if not existing.is_empty() else existing
            incoming = frame.filter(pl.col("date") == day) if not frame.is_empty() else frame
            merged = pl.concat([keep, incoming], how="diagonal_relaxed").sort(["symbol", "date"])
            if merged.equals(existing) and len(paths) <= 1:
                continue
            with self._write_lock:
                if {p: self._partition_fingerprint(p) for p in part.glob("*.parquet")} != fingerprints:
                    raise ValueError("指标数据在修补期间发生变化, 请重新执行修补")
                publication.write_parquet(merged, part / "part.parquet")
                for path in paths:
                    if path.name != "part.parquet":
                        path.unlink()
            written += incoming.height
        return written

    def invalidate_enriched_asset(self, asset_type: str) -> None:
        """只失效本次资产的运行时快照; 下次读取按新版本懒加载。"""
        if asset_type == "stock":
            for name in ("_enriched_cache", "_enriched_cache_date", "_enriched_history_cache",
                         "_enriched_history_start", "_enriched_history_generation", "_enriched_history_snapshot", "_live_agg_cache",
                         "_live_agg_cache_date", "_live_agg_check_date"):
                setattr(self, name, None)
        elif asset_type in {"etf", "index"}:
            for suffix in ("enriched_cache", "enriched_cache_date", "live_agg_cache", "live_agg_cache_date"):
                setattr(self, f"_{asset_type}_{suffix}", None)

    def append_enriched_asset(self, asset_type: str, df: pl.DataFrame) -> None:
        """按资产类型写入 enriched；stock/index 保持旧目录兼容。"""
        if asset_type == "stock":
            self.append_enriched(df)
        elif asset_type == "index":
            self.append_index_enriched(df)
        elif asset_type == "etf":
            self.append_etf_enriched(df)

    def save_index_instruments(self, df: pl.DataFrame) -> None:
        """保存指数标的维表。"""
        if df.is_empty() or "symbol" not in df.columns:
            return
        out = self.store.data_dir / "instruments_index" / "instruments_index.parquet"
        out.parent.mkdir(parents=True, exist_ok=True)
        self._atomic_write_parquet(df.unique(subset=["symbol"], keep="last").sort("symbol"), out)
        self._index_instruments_cache = None
        self._etf_instruments_cache = None
        self._name_map_cache = None
        self._refresh_index_instruments()

    def save_etf_instruments(self, df: pl.DataFrame) -> None:
        """保存 ETF 标的维表到独立目录。"""
        if df.is_empty() or "symbol" not in df.columns:
            return
        if "asset_type" not in df.columns:
            df = df.with_columns(pl.lit("etf").alias("asset_type"))
        out = self.store.data_dir / "instruments_etf" / "instruments_etf.parquet"
        out.parent.mkdir(parents=True, exist_ok=True)
        self._atomic_write_parquet(df.unique(subset=["symbol"], keep="last").sort("symbol"), out)
        self._etf_instruments_cache = None
        self._name_map_cache = None
        self._refresh_etf_instruments()

    def refresh_index_views(self) -> None:
        """刷新指数相关 DuckDB 视图。"""
        d = self.store.data_dir
        for name, path in {
            "kline_index_daily": parquet_glob(d / "kline_index_daily"),
            "kline_index_enriched": parquet_glob(d / "kline_index_enriched"),
            "kline_etf_daily": parquet_glob(d / "kline_etf_daily"),
            "kline_etf_enriched": parquet_glob(d / "kline_etf_enriched"),
            "instruments_index": parquet_glob(d / "instruments_index"),
            "instruments_etf": parquet_glob(d / "instruments_etf"),
        }.items():
            self.refresh_view(name, path)
        with self._ddl_lock:
            cursor = self._new_cursor()
            try:
                self.store._register_unified_views(cursor)
            finally:
                cursor.close()

    def refresh_hk_index_views(self) -> None:
        """刷新**港股指数**两张 DuckDB 视图 (日K + enriched)。

        刻意**不**重挂 unified 视图: unified 是 A 股跨资产口径, 港股按方案 §4 闸3
        与 A 股物理/逻辑双隔离, 不参与 UNION。因此这里只刷自己那两张。

        目录名经 :func:`daily_dirname` / :func:`enriched_dirname` 查 ``_DIRNAMES``,
        不写字面量 (与 :meth:`refresh_index_views` 的内联 glob 不同 —— 那份是存量,
        不顺手重构; 新增的一律走查表)。港股「视图名 == 目录名」是既有约定
        (见 ``DataStore._register_views`` 港股段注释: A 股有 kline_daily_enriched→
        kline_enriched 的历史改名特例, 港股刻意不沿用), 故名字与路径同源。
        """
        for sub in (
            daily_dirname("index", market=Market.HK),
            enriched_dirname("index", market=Market.HK),
        ):
            # 走 parquet_glob 而非 f-string 拼 glob: 上游 55fbc05a 修的就是路径含
            # glob 特殊字符 / Windows 大小写折叠时字面拼接会匹配不到文件的问题。
            self.refresh_view(sub, parquet_glob(self.store.data_dir / sub))

    def rebuild_views(self) -> None:
        """重建全部 16 张 parquet 视图并重挂 unified 视图 —— 唯一权威实现。

        原先 daily_pipeline._refresh_views(盘后管道) 与 /api/data/clear(清库) 各自
        内联了同一份视图重建 SQL, 清库那份还漏了几张视图导致漂移。此处收敛为单一入口:
        覆盖全部 17 张视图 (二者的超集), 空目录 (清库后) 也能安全重挂。

        ⚠️ 新增数据目录时**必须同时**改这里和 :meth:`DataStore._register_views`。
        只改启动那份的后果是: 视图在启动时存在, 但盘后管道跑完不刷新 → 读到旧数据,
        即 CONTRIBUTING §「写入后存在已知缓存不一致」的拒收情形。港股六张视图
        (instruments_hk / kline_hk_daily / kline_hk_enriched / kline_hk_index_daily /
        kline_hk_index_enriched / adj_factor_hk) 已按此登记。
        """
        d = self.store.data_dir
        views = {
            "kline_daily": parquet_glob(d / "kline_daily"),
            "kline_enriched": parquet_glob(d / "kline_daily_enriched"),
            "kline_index_daily": parquet_glob(d / "kline_index_daily"),
            "kline_index_enriched": parquet_glob(d / "kline_index_enriched"),
            "kline_etf_daily": parquet_glob(d / "kline_etf_daily"),
            "kline_etf_enriched": parquet_glob(d / "kline_etf_enriched"),
            "kline_etf_minute": parquet_glob(d / "kline_etf_minute"),
            "kline_minute": parquet_glob(d / "kline_minute"),
            "adj_factor": parquet_glob(d / "adj_factor"),
            "adj_factor_etf": parquet_glob(d / "adj_factor_etf"),
            "instruments": parquet_glob(d / "instruments"),
            "instruments_index": parquet_glob(d / "instruments_index"),
            "instruments_etf": parquet_glob(d / "instruments_etf"),
            # ---- 港股 (独立视图, 不与 A 股 UNION; 方案 §4 闸3) ----
            "instruments_hk": parquet_glob(d / "instruments_hk"),
            "kline_hk_daily": parquet_glob(d / "kline_hk_daily"),
            "kline_hk_enriched": parquet_glob(d / "kline_hk_enriched"),
            "kline_hk_index_daily": parquet_glob(d / "kline_hk_index_daily"),
            "kline_hk_index_enriched": parquet_glob(d / "kline_hk_index_enriched"),
            "adj_factor_hk": parquet_glob(d / "adj_factor_hk"),
        }
        for name, path in views.items():
            self.refresh_view(name, path)
        with self._ddl_lock:
            cursor = self._new_cursor()
            try:
                self.store._register_unified_views(cursor)
            finally:
                cursor.close()

    @staticmethod
    def _atomic_write_parquet(df: pl.DataFrame, out: Path) -> None:
        """先写临时文件再原子替换, 避免进程中断留下损坏的 parquet。

        直接 write_parquet(out) 在进程被 kill (dev.sh 清端口用 kill -9)
        或断电时会留下半截文件, 之后 scan_parquet glob 整条链路报错。
        临时文件后缀 .tmp 不匹配 *.parquet glob, 不会被扫描误读。
        Windows 下目标正被并发读取时由 replace_with_retry 短退避穿过。
        """
        tmp = out.with_name(out.name + ".tmp")
        df.write_parquet(tmp)
        replace_with_retry(tmp, out)

    def _write_daily_partition(self, df: pl.DataFrame, table: str) -> None:
        """按 date 分区写入 parquet，每个日期一个文件，支持 merge-upsert。"""
        base = self.store.data_dir / table
        generation_asset = {
            "kline_daily_enriched": "stock",
            "kline_etf_enriched": "etf",
        }.get(table)
        # recover=True: 外部进程残留的僵死 publishing 标记不应阻塞实时/管道
        # enriched 落盘, 首次写入即接管自愈; 活进程的发布仍会抛错保护竞态。
        publication = (
            EnrichedPublication(self.store.data_dir, generation_asset, recover=True)
            if generation_asset is not None
            else None
        )
        for date_df in df.partition_by("date"):
            dt = date_df["date"][0]
            ds = dt.isoformat() if hasattr(dt, "isoformat") else str(dt)
            out = base / f"date={ds}" / "part.parquet"
            out.parent.mkdir(parents=True, exist_ok=True)
            self._optimistic_upsert_partition(out, date_df, publication)

    @staticmethod
    def _partition_fingerprint(path: Path) -> tuple[int, int] | None:
        """分区文件的修改指纹 (mtime_ns, size); 不存在返回 None。"""
        try:
            st = path.stat()
        except FileNotFoundError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def _optimistic_upsert_partition(
        self,
        out: Path,
        incoming: pl.DataFrame,
        publication: EnrichedPublication | None,
        *,
        retries: int = 3,
    ) -> None:
        """单分区 merge-upsert: polars 读/合并/排序在 _write_lock 外, 锁内只做
        指纹校验 + 原子替换 + commit。

        背景: polars 并发执行存在死锁风险 (见 app.polars_guard), 重活若在
        _write_lock 内悬死, 全局写锁被永久持有, 所有写路径排队冻结。乐观模式
        把读/算移出锁外; 锁内用指纹确认基底未被其他写入者改动, 失配则重试,
        重试耗尽退回锁内直读直写 (正确性优先, 牺牲隔离性)。
        """

        def _merge(existing: pl.DataFrame) -> pl.DataFrame:
            if existing.is_empty():
                return incoming.sort(["symbol", "date"])
            return (
                pl.concat([existing, incoming], how="diagonal_relaxed")
                .unique(subset=["symbol", "date"], keep="last")
                .sort(["symbol", "date"])
            )

        for _ in range(retries):
            existing = pl.read_parquet(out, glob=False) if out.exists() else pl.DataFrame()
            base_fp = self._partition_fingerprint(out)
            merged = _merge(existing)
            with self._write_lock:
                if self._partition_fingerprint(out) != base_fp:
                    continue  # 基底被并发写入者改过, 出锁重读重算
                self._write_partition_locked(out, merged, existing, publication)
            return
        # 乐观重试耗尽 (罕见: 高频并发写同一分区): 退回锁内全量模式保证正确性
        with self._write_lock:
            existing = pl.read_parquet(out, glob=False) if out.exists() else pl.DataFrame()
            self._write_partition_locked(out, _merge(existing), existing, publication)

    def _write_partition_locked(
        self,
        out: Path,
        merged: pl.DataFrame,
        existing: pl.DataFrame,
        publication: EnrichedPublication | None,
    ) -> None:
        """锁内的纯文件阶段: 无变化跳过; 否则原子替换 + 提交 generation。"""
        if not existing.is_empty() and existing.equals(merged):
            if publication is not None:
                publication.commit()  # 未写入时为无害空提交
            return
        if publication is None:
            self._atomic_write_parquet(merged, out)
        else:
            # 写/提交失败必须结束发布会话, 否则一次瞬时失败会把 publishing
            # 标记挂到心跳超时, 期间所有读写都报"正在发布"。abandon 按是否
            # 已有分区落盘决定: 未写入 → 恢复 ready; 已写入 → 保持 fail-closed
            # (磁盘可能已换新内容, 不能沿用旧 generation 放行缓存)。
            try:
                publication.write_parquet(merged, out)
                publication.commit()
            except BaseException:
                publication.abandon()
                raise

    def merge_live_daily_asset(self, asset_type: str, df: pl.DataFrame) -> None:
        """按 symbol 合并当天指定资产日K分区。用于少量自选实时，不覆盖全市场。"""
        if df.is_empty() or "date" not in df.columns:
            return
        table = {
            "stock": "kline_daily",
            "index": "kline_index_daily",
            "etf": "kline_etf_daily",
        }.get(asset_type)
        if not table:
            return
        base = self.store.data_dir / table
        dt = df["date"][0]
        ds = dt.isoformat() if hasattr(dt, "isoformat") else str(dt)
        out = base / f"date={ds}" / "part.parquet"
        out.parent.mkdir(parents=True, exist_ok=True)
        self._optimistic_upsert_partition(out, df, None)

    def _with_instrument_metadata(self, asset_type: str, df: pl.DataFrame) -> pl.DataFrame:
        """补齐实时内存缓存所需的维表字段；这些字段不会写入 enriched 分区。"""
        if asset_type not in {"stock", "etf"} or df.is_empty():
            return df
        instruments = self.get_instruments_asset(asset_type)
        if instruments.is_empty() or "symbol" not in instruments.columns:
            return df
        metadata_cols = [
            c
            for c in ("name", "total_shares", "float_shares")
            if c in instruments.columns and c not in df.columns
        ]
        if not metadata_cols:
            return df
        metadata = instruments.select(["symbol", *metadata_cols]).unique(
            subset=["symbol"],
            keep="last",
        )
        return df.join(metadata, on="symbol", how="left")

    def merge_live_enriched_asset(self, asset_type: str, df: pl.DataFrame) -> None:
        """按 symbol 合并当天 enriched 分区和内存缓存。用于少量自选实时。"""
        if df.is_empty() or "date" not in df.columns:
            return
        dt = df["date"][0]
        if asset_type == "stock":
            table = "kline_daily_enriched"
            existing_cache = (
                self._enriched_cache if self._enriched_cache_date == dt else pl.DataFrame()
            )
        elif asset_type == "etf":
            table = "kline_etf_enriched"
            existing_cache = (
                self._etf_enriched_cache if self._etf_enriched_cache_date == dt else pl.DataFrame()
            )
        elif asset_type == "index":
            table = "kline_index_enriched"
            existing_cache = (
                self._index_enriched_cache
                if self._index_enriched_cache_date == dt
                else pl.DataFrame()
            )
        else:
            return

        cache_df = self._with_instrument_metadata(asset_type, df)
        merged_cache = cache_df
        if existing_cache is not None and not existing_cache.is_empty():
            merged_cache = pl.concat([existing_cache, cache_df], how="diagonal_relaxed").unique(
                subset=["symbol", "date"], keep="last"
            )
        merged_cache = merged_cache.sort(["symbol"])

        from app.indicators.pipeline import ENRICHED_STORAGE_COLS

        storage_cols = [c for c in ENRICHED_STORAGE_COLS if c in df.columns]
        df_storage = df.select(storage_cols).sort(["symbol"])
        base = self.store.data_dir / table
        ds = dt.isoformat() if hasattr(dt, "isoformat") else str(dt)
        out = base / f"date={ds}" / "part.parquet"
        out.parent.mkdir(parents=True, exist_ok=True)
        publication = (
            EnrichedPublication(self.store.data_dir, asset_type, recover=True)
            if asset_type in {"stock", "etf"}
            else None
        )
        self._optimistic_upsert_partition(out, df_storage, publication)

        if asset_type == "stock":
            self._enriched_cache = merged_cache
            self._enriched_cache_date = dt
        elif asset_type == "etf":
            self._etf_enriched_cache = merged_cache
            self._etf_enriched_cache_date = dt
        elif asset_type == "index":
            self._index_enriched_cache = merged_cache
            self._index_enriched_cache_date = dt

    def flush_live_daily(self, df: pl.DataFrame) -> None:
        """覆写当天 kline_daily 分区 (实时行情落盘, 非merge)。"""
        if df.is_empty() or "date" not in df.columns:
            return
        self.flush_live_daily_asset("stock", df)

    def flush_live_daily_asset(self, asset_type: str, df: pl.DataFrame) -> None:
        """覆写当天指定资产日K分区 (实时行情落盘, 非merge)。"""
        if df.is_empty() or "date" not in df.columns:
            return
        table = {
            "stock": "kline_daily",
            "index": "kline_index_daily",
            "etf": "kline_etf_daily",
        }.get(asset_type)
        if not table:
            return
        base = self.store.data_dir / table
        dt = df["date"][0]
        ds = dt.isoformat() if hasattr(dt, "isoformat") else str(dt)
        out = base / f"date={ds}" / "part.parquet"
        out.parent.mkdir(parents=True, exist_ok=True)
        # 覆写语义: 排序在锁外, 锁内只做原子替换。
        df_sorted = df.sort(["symbol", "date"])
        with self._write_lock:
            self._atomic_write_parquet(df_sorted, out)

    def flush_live_enriched(self, df: pl.DataFrame) -> None:
        """覆写当天 kline_daily_enriched 分区 (实时 enriched 落盘, 非merge)。

        内存缓存保留完整指标列供各服务使用，磁盘仅写入 14 列存储列。
        """
        self.flush_live_enriched_asset("stock", df)

    def flush_live_enriched_asset(self, asset_type: str, df: pl.DataFrame) -> None:
        """覆写当天指定资产 enriched 分区 (实时 enriched 落盘, 非merge)。"""
        if df.is_empty() or "date" not in df.columns:
            return
        dt = df["date"][0]
        cache_df = self._with_instrument_metadata(asset_type, df).sort(["symbol"])
        if asset_type == "stock":
            table = "kline_daily_enriched"
        elif asset_type == "etf":
            table = "kline_etf_enriched"
        elif asset_type == "index":
            table = "kline_index_enriched"
        else:
            return

        from app.indicators.pipeline import ENRICHED_STORAGE_COLS

        storage_cols = [c for c in ENRICHED_STORAGE_COLS if c in df.columns]
        df_storage = df.select(storage_cols).sort(["symbol"])
        base = self.store.data_dir / table
        ds = dt.isoformat() if hasattr(dt, "isoformat") else str(dt)
        out = base / f"date={ds}" / "part.parquet"
        out.parent.mkdir(parents=True, exist_ok=True)
        publication = (
            EnrichedPublication(self.store.data_dir, asset_type, recover=True)
            if asset_type in {"stock", "etf"}
            else None
        )
        # 覆写语义: 读旧内容只为跳过无变化的写, 读在锁外 (误判最多造成一次
        # 冗余覆写, 不影响正确性); 锁内只做替换 + commit。
        existing = pl.read_parquet(out, glob=False) if out.exists() else pl.DataFrame()
        with self._write_lock:
            self._write_partition_locked(out, df_storage, existing, publication)

        if asset_type == "stock":
            self._enriched_cache = cache_df
            self._enriched_cache_date = dt
        elif asset_type == "etf":
            self._etf_enriched_cache = cache_df
            self._etf_enriched_cache_date = dt
        elif asset_type == "index":
            self._index_enriched_cache = cache_df
            self._index_enriched_cache_date = dt
