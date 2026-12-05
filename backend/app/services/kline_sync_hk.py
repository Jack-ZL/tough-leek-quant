"""港股日K同步 → ``data/kline_hk_daily/``, 及复权因子 → ``data/adj_factor_hk/``。

与 A 股 :mod:`app.services.kline_sync` **物理与代码双隔离** (方案 §4 闸3):
A 股那条链路深度耦合能力路由/偏好档位/TickFlow 补齐, 港股按用户决策是「行情/K线
直连数据源」, **不走偏好路由**。硬塞进 ``sync_and_persist_daily_batch`` 会让两个
市场的失败互相连累, 且 A 股那条是关键路径。
(原决策原文是「直连东财」; 2026-11 东财 push2 集群对本机 IP 级封禁后, **日K行情**
已换源到腾讯 ifzq, 但「不走偏好路由」这一条不变 —— 换的是源, 不是架构。)

复用的是**纯函数**部分, 这些与路由无关:
- ``tencent.hk_kline.*``     港股单标的日K (🔴 2026-11 起由东财 push2his **换源**到
  腾讯 ifzq —— push2 集群对本机 IP 级封禁, 详见该模块 docstring)
- ``kline_sync._normalize_daily`` 规范化 + 停牌日过滤 + canonical 列裁剪
- ``repo.append_hk_daily``   按日分区 merge-upsert 落库
- ``hk_dividend.*``          F10 分红事件 → 复权因子 (港股无 TickFlow 因子源)。
  🔴 这条**仍是东财且不需要换源**: 它走 ``datacenter-web`` 主机, 与被封的 ``push2``
  集群不同主机, 2026-11 实测可用。
- ``kline_sync._merge_adj_factor_store`` 因子库 merge-upsert, 与 A 股**同一个函数**

⚠️ **成交量单位**: 港股东财原生单位是「股」, A 股是「手」。腾讯日K同为「股」
(交叉验证见 :mod:`app.plugins.tencent.hk_kline`)。本模块按原样落库
(不做单位换算), 下游经 :func:`app.market.shares_per_volume_unit` 换算。落库前
必须确认 enriched 生成走 ``market=Market.HK``, 否则换手率高 100 倍 ——
见 ``docs/hk-market-plan.md`` §3.1.2。

⚠️ **腾讯日K无成交额列** ⇒ 落库帧不含 ``amount`` (上游 6 列端点不提供, 自己造一个
就是编造数据)。全链路 ``amount`` 均为可选列, 缺它是安全的; 补回的可行路径与代价已
探明并记录在 :mod:`app.plugins.tencent.hk_kline` 的「刻意不做」段, 勿重复调研。
"""
from __future__ import annotations

import json
import logging
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

import polars as pl

from app.market import Market, SymbolMarketMismatchError
from app.plugins.eastmoney import hk_dividend
from app.plugins.eastmoney.client import EastmoneyClient, EastmoneyError
from app.plugins.tencent import hk_kline
from app.plugins.tencent.client import TencentClient, TencentError
from app.services.fs_utils import atomic_write_text
from app.services.instrument_sync_hk import HK_INSTRUMENT_RELPATH
from app.services.kline_sync import _merge_adj_factor_store, _normalize_daily

logger = logging.getLogger(__name__)

#: 全量回填起点。与 A 股 ``provider._KLINE_BEG_DEFAULT`` 同值, 但**不 import**:
#: 两个市场的「全量」语义各自独立, 共用常量会让一处改动静默波及另一处。
#: 🔴 早于此日的历史**刻意不回填** (与换源前的东财路径同窗口 —— 不在换源改动里
#: 顺带改数据口径): 少数 1990 年前上市的老股 (汇丰 1972 等) 因此只有 1990 起的序列。
HK_KLINE_BEG_DEFAULT = date(1990, 1, 1)


def hk_daily_universe(
    data_dir: Path, *, include_cny_counter: bool = False
) -> list[str]:
    """从 ``instruments_hk`` 读出港股日K的标的清单。

    默认**排除人民币柜台** (``is_cny_counter``): 同一公司的两个柜台是同一份基本面,
    双份拉取会把请求数翻倍 (直接加剧东财 IP 封禁风险), 且全市场统计会重复计一家公司。
    维表里两个代码都保留 (用户决策), 只是行情默认只拉港币柜台。

    维表缺失/为空时返回 ``[]`` —— 调用方据此跳过, 不去猜一个 universe。
    """
    path = data_dir / HK_INSTRUMENT_RELPATH
    if not path.exists():
        logger.warning("港股维表不存在 (%s), 跳过日K同步", path)
        return []
    try:
        df = pl.read_parquet(path)
    except Exception as e:  # noqa: BLE001
        logger.warning("港股维表读取失败, 跳过日K同步: %s", e)
        return []
    if df.is_empty() or "symbol" not in df.columns:
        return []
    if not include_cny_counter and "is_cny_counter" in df.columns:
        df = df.filter(~pl.col("is_cny_counter").fill_null(False))
    return sorted(s for s in df["symbol"].drop_nulls().unique().to_list() if s)


def iter_hk_daily_frames(
    client: TencentClient,
    symbols: Sequence[str],
    *,
    beg: date | None = HK_KLINE_BEG_DEFAULT,
    end: date | None = None,
    beg_by_symbol: Mapping[str, date] | None = None,
) -> Iterator[pl.DataFrame]:
    """逐标的拉港股日K, 一标的一帧流式产出 (供调用方逐批落盘, 控制峰值内存)。

    单标的软失败 (记 warning + 跳过): 港股有长期停牌/已退市标的, 腾讯对其返回
    0 行, 一只失败不该中断整轮同步。限速/熔断/重试由 :class:`TencentClient` 自己
    持有 (令牌桶 + 熔断器按主机分桶), 此处不叠加 sleep。

    🔴 **落库必须是原始价 (不复权)**。换源前这条靠一个 ``fqt=0`` 入参守卫, 现在是
    **结构性**保证: :mod:`app.plugins.tencent.hk_kline` 只调 ``kline/kline``
    (不复权端点), 从不调 ``hkfqkline`` (等差复权, 反推不出乘性因子)。故 ``fqt``
    入参已删除而非留成惰性参数 —— 没有生产调用方传它, 留着只会让人以为还能调。
    由 ``test_uses_raw_endpoint_never_hkfqkline`` 钉死。

    ``beg_by_symbol`` 给每标的**各自**的起点 (增量同步用, 见
    :func:`hk_daily_latest_dates`); 未列出的标的回落到 ``beg``。某标的起点晚于
    ``end`` 时直接跳过, 不发必然为空的请求。

    ⚠️ 产出帧**不含 ``amount`` 列** (腾讯 6 列端点不提供成交额), 见模块 docstring。
    """
    for symbol in symbols:
        sym_beg = beg_by_symbol.get(symbol, beg) if beg_by_symbol is not None else beg
        if sym_beg is not None and end is not None and sym_beg > end:
            continue  # 该标的已是最新, 不发必然为空的请求
        try:
            rows = hk_kline.fetch_hk_kline_rows(client, symbol, beg=sym_beg, end=end)
        except TencentError as e:
            logger.warning("港股日K %s 拉取失败, 跳过: %s", symbol, e)
            continue
        except SymbolMarketMismatchError as e:
            # 维表里混进了非港股 symbol (脏数据/上游改口径)。跳过而非中断:
            # 一只脏数据不该让整轮同步失败, 但必须记 warning 让人能发现。
            # 与网络失败分开告警: 脏数据是永久性的, 下一轮不会自愈。
            logger.warning("港股日K %s 非港股 symbol, 跳过: %s", symbol, e)
            continue
        if not rows:
            logger.debug("港股日K %s 返回 0 行 (可能长期停牌/退市, 或区间内无交易日)", symbol)
            continue
        df = hk_kline.parse_hk_kline_rows(symbol, rows)
        if df.is_empty():
            logger.warning("港股日K %s 返回 %d 行但全部无法解析", symbol, len(rows))
            continue
        df = _normalize_daily(df, default_symbol=symbol)
        if not df.is_empty():
            yield df


def latest_hk_daily_date(repo) -> date | None:
    """已落库港股日K的最大交易日; 无数据返回 None (供增量同步定起点)。"""
    try:
        row = repo.execute_one("SELECT max(date) FROM kline_hk_daily")
    except Exception as e:  # noqa: BLE001
        # 视图在空目录下不注册 (read_parquet 无匹配文件), 这是首次同步的正常状态
        logger.debug("kline_hk_daily 视图不可用, 按无历史处理: %s", e)
        return None
    if not row or row[0] is None:
        return None
    d = row[0]
    return d if isinstance(d, date) else date.fromisoformat(str(d))


def hk_daily_latest_dates(repo) -> dict[str, date]:
    """已落库港股日K的**每标的**最大交易日; 无数据返回空 dict。

    🔴 增量同步必须用它而不是 :func:`latest_hk_daily_date` 的全库 max(date):
    单标的拉取失败是软跳过 (见 :func:`iter_hk_daily_frames`), 全库水位会随成功
    标的推进, 把失败标的的回补窗口**永久关上** —— 缺日永不自愈。按标的取
    max(date)+1 当起点, 失败标的下一轮自动从自己的缺日补起。
    一次 GROUP BY 取全部标的, 不做 N 次查询。
    """
    try:
        rows = repo.execute_all(
            "SELECT symbol, max(date) FROM kline_hk_daily GROUP BY symbol"
        )
    except Exception as e:  # noqa: BLE001
        # 与 latest_hk_daily_date 同理: 空目录下视图未注册是首次同步的正常状态
        logger.debug("kline_hk_daily 视图不可用, 按无历史处理: %s", e)
        return {}
    out: dict[str, date] = {}
    for sym, d in rows:
        if sym is None or d is None:
            continue
        out[str(sym)] = d if isinstance(d, date) else date.fromisoformat(str(d))
    return out


#: 日K 攒批落库的标的批大小 (默认值, 可被 ``sync_hk_daily(batch_size=)`` 覆盖)。
#:
#: 🔴 这是**性能契约**, 不是随手可调的旋钮。``_write_daily_partition`` 按 ``date``
#: 分区, 每个分区做一次「读整个分区文件 → concat → unique → sort → 原子替换」。
#: 逐标的调用时, 分区读改写次数 = 标的数 × 交易日数, 而且每次都要重读一个**已经
#: 装着全市场标的行**的分区文件 —— 写放大与标的数是**相乘**关系。实测口径:
#: 2838 标的 × ~100 交易日 ≈ 28 万次读改写, 单次同步 ~25 分钟 (0.53 s/标的),
#: 瓶颈在磁盘而不在网络。攒批后同一分区在一批内只被读改写一次, 次数降为 1/N。
#:
#: 与 :data:`HK_ENRICHED_BATCH_SIZE` **刻意分开定义**: enriched 批受峰值内存约束
#: (批内要同时驻留完整原始历史 + 全套指标宽表), 日K 批只驻留本次拉取窗口的窄表
#: (7 列), 内存压力小一个量级, 所以两者取值互不牵连, 不要"顺手统一"。
HK_DAILY_WRITE_BATCH_SIZE = 200


def sync_hk_daily(
    repo,
    *,
    symbols: Sequence[str] | None = None,
    start: date | None = None,
    end: date | None = None,
    include_cny_counter: bool = False,
    incremental: bool = True,
    client: TencentClient | None = None,
    on_progress=None,
    batch_size: int | None = None,
) -> int:
    """同步港股日K → ``kline_hk_daily/``。返回写入的行数。

    ``incremental=True`` 且未显式给 ``start`` 时, 起点按**每标的**已落库最大日期
    的**次日**取 (无历史的标的全量回填) —— 不能用全库最大日: 单标的拉取失败是
    软跳过, 全库水位会让成功标的替失败标的把回补窗口永久关上。港股无 T+1 限制
    但日K口径与 A 股一致 (按交易日分区)。

    ``on_progress(done, total)`` 供前端进度条使用, 每标的回调一次。

    ``batch_size`` 控制**攒多少只标的再落一次库**, 默认
    :data:`HK_DAILY_WRITE_BATCH_SIZE`。攒批只改变落库的**粒度**, 不改变落库的
    **结果**: ``_write_daily_partition`` 是 merge-upsert (``unique(subset=
    ["symbol","date"], keep="last")`` + 按 ``["symbol","date"]`` 排序), 同一批内
    一次写入与逐只写入产出逐字节相同的分区文件 —— 由
    ``test_batched_write_matches_per_symbol_write`` 钉死。``batch_size=1`` 即退化
    为换源前的逐标的写入, 便于对照。

    ⚠️ 进度回调**不跟着攒批**: 仍每标的触发一次, 否则前端进度条会退化成
    ``标的数 / batch_size`` 个台阶 (2838 只 / 200 = 15 格), 看起来像卡死。
    """
    flush_every = batch_size if batch_size is not None else HK_DAILY_WRITE_BATCH_SIZE
    if flush_every < 1:
        # 0 或负数会让「攒够就 flush」永不触发, 整轮数据堆在内存里到最后才落一次库
        # (2838 标的 × 全历史)。显式拒绝而不是悄悄纠正成 1 —— 传这种值一定是调用方
        # 算错了, 静默纠正会把 bug 藏到下一次数据量变大时才炸 (CONTRIBUTING §4)。
        #
        # 🔴 校验放在**函数最前面**, 早于建 client / 读维表 / 触网: 一来参数错就不该
        # 白拉一轮数据, 二来 ``own_client`` 分支里 ``TencentClient()`` 建好之后才抛错
        # 会漏掉 close (此时还没进 try/finally)。
        raise ValueError(f"batch_size 必须 >= 1, 收到 {flush_every}")

    data_dir = repo.store.data_dir
    universe = list(symbols) if symbols is not None else hk_daily_universe(
        data_dir, include_cny_counter=include_cny_counter
    )
    if not universe:
        logger.info("港股日K同步: 标的清单为空, 跳过")
        return 0

    beg_by_symbol: dict[str, date] | None = None
    if start is None and incremental:
        latest_by_symbol = hk_daily_latest_dates(repo)
        if latest_by_symbol:
            beg_by_symbol = {s: d + timedelta(days=1) for s, d in latest_by_symbol.items()}
    # beg/end 直接传 date: 腾讯要 ISO 格式 (``YYYY-MM-DD``), 换源前这里是东财的
    # ``YYYYMMDD`` 字符串。end=None ⇒ 该侧留空, 上游语义「取到最新」。
    beg = start if start is not None else HK_KLINE_BEG_DEFAULT
    if start is not None and end is not None and start > end:
        logger.info("港股日K同步: 起点 %s 晚于终点 %s, 已是最新", start, end)
        return 0

    own_client = client is None
    if own_client:
        client = TencentClient()
    written = 0
    done = 0
    total = len(universe)
    pending: list[pl.DataFrame] = []
    pending_rows = 0

    def _flush() -> None:
        """把攒着的标的帧一次性落库; 空批直接返回 (不触发无谓的分区扫描)。"""
        nonlocal written, pending_rows
        if not pending:
            return
        # diagonal_relaxed: 与下游 ``_optimistic_upsert_partition._merge`` 同款,
        # 列集不一致时补 null 而不是抛错。当前腾讯 HK 解析器对所有标的产出同一套
        # 7 列 (``_normalize_daily`` 已把 date/OHLC/volume 显式 cast 成
        # Date/Float64, 不会出现 Null dtype), 实际走等 schema 快路径; 用 relaxed
        # 是为了将来换源多出/少掉 ``amount`` 列时不必回来改这里。
        batch = pending[0] if len(pending) == 1 else pl.concat(pending, how="diagonal_relaxed")
        repo.append_hk_daily(batch)
        written += pending_rows
        pending.clear()
        pending_rows = 0

    try:
        for df in iter_hk_daily_frames(
            client, universe, beg=beg, end=end, beg_by_symbol=beg_by_symbol
        ):
            pending.append(df)
            pending_rows += df.height
            done += 1
            if on_progress is not None:
                on_progress(done, total)
            if len(pending) >= flush_every:
                _flush()
        # 🔴 尾批必须在 try 内 flush, 不能挪进 finally: universe 通常不是
        # batch_size 的整数倍, 尾批恰恰是最后一段数据; 而 finally 里抛出的异常会
        # **覆盖**原始异常, 把「写失败」伪装成另一个错, 排查时看不到真因。
        #
        # 写失败时**不**补 flush 残余批次: 那等于在失败后继续执行 (§12 禁止), 且
        # merge-upsert 幂等, 重跑一轮就能补齐, 不需要在这里冒险挽救。
        _flush()
    finally:
        if own_client:
            client.close()

    if written:
        repo.rebuild_views()
    logger.info(
        "港股日K同步完成: %d 标的 / 写入 %d 行 (beg=%s end=%s)",
        total, written, "按标的增量" if beg_by_symbol else beg, end or "最新",
    )
    return written


#: enriched 重算的默认标的批大小, 与 A 股 ``recompute_daily_symbols`` 同量级:
#: 批内要同时驻留完整原始历史与全套指标宽表, 太大峰值内存吃不消。
HK_ENRICHED_BATCH_SIZE = 200


def hk_enriched_instruments(data_dir: Path) -> pl.DataFrame:
    """读 ``instruments_hk`` 供 enriched 计算 (换手率需要 ``float_shares``)。

    维表缺失/损坏 → 返回**空帧**, 由调用方 :func:`sync_hk_enriched` 决定中止。
    **不猜一个默认股本** —— 猜出来的换手率「看起来对但错」, 比缺数据危险得多
    (CONTRIBUTING §3)。这里只负责如实报告「读不到」, 不负责降级策略。
    """
    path = data_dir / HK_INSTRUMENT_RELPATH
    if not path.exists():
        logger.warning("港股维表不存在: %s", path)
        return pl.DataFrame()
    try:
        return pl.read_parquet(path)
    except Exception as e:  # noqa: BLE001
        logger.warning("港股维表读取失败 (%s): %s", path, e)
        return pl.DataFrame()


#: 港股复权因子库 (单文件 merge-upsert, 与 A 股 ``adj_factor/all.parquet`` 同构)。
HK_ADJ_FACTOR_RELPATH = "adj_factor_hk/all.parquet"


def hk_adj_factor_path(data_dir: Path) -> Path:
    """港股复权因子库的绝对路径。"""
    return data_dir / HK_ADJ_FACTOR_RELPATH


def load_hk_adj_factors(
    data_dir: Path, symbols: Sequence[str] | None = None
) -> pl.DataFrame | None:
    """读港股复权因子库, 返回值**三态**, 调用方必须区分 (fail-closed 的关键):

    - ``None``   —— 因子库不存在或读取失败, 即 :func:`sync_hk_adj_factor` 从未
      成功跑过。此时「没有因子」意味着 *不知道有没有除权事件*, **不是** *无事件*。
    - **空帧**   —— 库存在但 (该批标的) 无行 = 确实无除权事件, 原始价即复权价,
      可安全按空因子计算。这与 A 股 ``fetch_adj_factor_single(strict=True)``
      「空帧是合法返回」的语义一致。
    - **非空帧** —— 规范三列 + 明细列。

    读取失败 (文件损坏) 也返回 ``None`` 并记 error: 宁可中止, 也不拿半截因子去
    复权 —— 那会让价格序列在损坏点前后各错一半, 比完全不复权更难发现。
    """
    path = hk_adj_factor_path(data_dir)
    if not path.exists():
        return None
    try:
        df = pl.read_parquet(path)
    except Exception as e:  # noqa: BLE001
        logger.error("港股复权因子库读取失败 (%s): %s", path, e)
        return None
    if symbols is not None and not df.is_empty():
        df = df.filter(pl.col("symbol").is_in(list(symbols)))
    return df


#: 完整性凭据的 schema 版本。语义变更时递增 —— 读到别的版本一律当「无凭据」处理
#: (fail closed), 而不是猜旧字段的含义。
HK_ADJ_COVERAGE_VERSION = 1

#: 🔴 凭据**必须是 .json 而不是 .parquet**: ``repository._register_views`` 与
#: ``rebuild_views`` 都用 ``adj_factor_hk/**/*.parquet`` 递归 glob 注册 ``adj_factor_hk``
#: 视图, 同目录放一个 parquet 会被 ``union_by_name`` 并进因子表, 污染 schema。
HK_ADJ_COVERAGE_RELPATH = "adj_factor_hk/coverage.json"


class HkAdjCoverage(NamedTuple):
    """``sync_hk_adj_factor`` 的**完整性凭据**: 每只标的的分红史是否已知。

    因子库本身回答不了这个问题 —— 一只标的在库里没有行, 可能是「确认无除权事件」,
    也可能是「东财 F10 拉取失败所以不知道」。两者在 ``_apply_adj_factor`` 里都走
    ``cum_factor.fill_null(1.0)``, 而后者会被当成「该股从无分红」→ 前复权价静默偏高、
    MA/MACD 静默失真, 属 CONTRIBUTING §3 的「看起来对但错」。

    - ``covered``   —— 拉取成功**且所有窗口内事件都能折算为因子**。库里没有它的行 =
      **确认无除权事件**, ``fill_null(1.0)`` 是正确语义, 可以算。
    - ``uncovered`` —— 拉取失败、本地无原始日K定不出参考价, 或存在窗口内无法折算
      的除权事件 (外币宣派无港币等值等)。因子链**不完整**, 必须拒算。
    """

    covered: frozenset[str]
    uncovered: frozenset[str]
    updated_at: str | None


def hk_adj_coverage_path(data_dir: Path) -> Path:
    """港股复权因子完整性凭据的绝对路径。"""
    return data_dir / HK_ADJ_COVERAGE_RELPATH


def load_hk_adj_coverage(data_dir: Path) -> HkAdjCoverage | None:
    """读完整性凭据。不存在 / 损坏 / 版本不符 → ``None``, 调用方**必须 fail closed**。

    与 :func:`load_hk_adj_factors` 的 ``None`` 同义: 「不知道」绝不降级成「没有」。
    """
    path = hk_adj_coverage_path(data_dir)
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        logger.error("港股复权因子凭据读取失败 (%s): %s", path, e)
        return None
    version = raw.get("version") if isinstance(raw, dict) else None
    if version != HK_ADJ_COVERAGE_VERSION:
        logger.error(
            "港股复权因子凭据版本不符 (%r != %d), 按无凭据处理: %s",
            version, HK_ADJ_COVERAGE_VERSION, path,
        )
        return None
    return HkAdjCoverage(
        covered=frozenset(raw.get("covered") or ()),
        uncovered=frozenset(raw.get("uncovered") or ()),
        updated_at=raw.get("updated_at"),
    )


def _write_hk_adj_coverage(data_dir: Path, covered: set[str], uncovered: set[str]) -> None:
    """原子写凭据。半截 JSON 会让下游永久 fail closed 且看不出原因, 故走 tmp+replace。"""
    path = hk_adj_coverage_path(data_dir)
    # 全轮失败时因子库 parquet 一个都没落, 目录可能还不存在。
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        path,
        json.dumps(
            {
                "version": HK_ADJ_COVERAGE_VERSION,
                "updated_at": datetime.now(UTC).astimezone().isoformat(timespec="seconds"),
                "covered": sorted(covered),
                "uncovered": sorted(uncovered),
            },
            ensure_ascii=False,
            indent=1,
        ),
    )


def sync_hk_adj_factor(
    repo,
    *,
    symbols: Sequence[str] | None = None,
    include_cny_counter: bool = False,
    client: EastmoneyClient | None = None,
    batch_size: int | None = None,
    on_progress=None,
    failed_out: list[str] | None = None,
) -> tuple[int, list[str]]:
    """同步港股复权因子 → ``adj_factor_hk/all.parquet``。返回 (新增行数, 因子变化的标的)。

    链路: 东财 F10 分红事件 (:func:`hk_dividend.fetch_hk_dividend_events`) →
    解析中文方案为港币数值 → 用**本地** ``kline_hk_daily`` 的原始收盘价定参考价 →
    ``ex_factor = P / ((P − D) / (1 + B))``。因子口径与落库细节见
    :mod:`app.plugins.eastmoney.hk_dividend`。

    ``changed`` 列表供 enriched 局部重算: 只有 ``ex_factor`` 新增或变化 (差 > 1e-9)
    的标的才算, 明细列回填不改变复权价故不计入 —— 与 A 股
    :func:`kline_sync._merge_adj_factor_store` 同一判定。

    **失败语义** (对齐 A 股 ``sync_adj_factor``): 单标的取数抛
    :class:`EastmoneyError` → 记 warning + 追加进 ``failed_out`` + 继续, 一只失败
    不中断整轮; 但**绝不**把失败伪装成「该标的无除权事件」—— 上层据 ``failed_out``
    重跑。无除权事件本身是合法的空结果, 不记失败。

    一轮**全部成功**却无任何事件时仍会落一个空库 —— 那是「已同步、确认无事件」的
    凭据, :func:`sync_hk_enriched` 的 fail-closed 闸门靠它放行; 有标的失败时刻意
    不落, 宁让 enriched 中止, 也不用空库谎称数据齐全。

    🔴 但那道闸门只区分「库在不在」, 区分不了「库非空但缺了某几只」—— 逐批 merge
    意味着部分失败时成功的行已经落盘且**不回滚**。故本函数另外落一份**按标的**的
    完整性凭据 ``adj_factor_hk/coverage.json`` (:class:`HkAdjCoverage`), 记下每只
    标的的分红史是「拉到了」还是「不知道」; :func:`sync_hk_enriched` 据此**按标的
    拒算**, 而不是让缺因子的标的走 ``fill_null(1.0)`` 被当成「从无分红」。

    ``include_cny_counter`` 必须与日K同步同口径透传: 日K含人民币柜台而因子不含,
    CNY 标的就永远没有因子, enriched 逐轮拒算 (universe 分叉)。

    🔴 **fail closed**: 分红史拉到了, 但存在**窗口内无法折算为因子**的除权事件
    (外币宣派无港币等值 / 比例闸剔除) 时, 该标的记为 **uncovered** 而非 covered
    —— 因子链不完整时前复权会静默偏高, 宁可拒算也不谎报完整。

    ``on_progress(done, total)`` 每标的回调一次, 与 :func:`sync_hk_daily` 同口径。
    """
    from app.parquet import scan_daily_parquet

    data_dir = repo.store.data_dir
    universe = list(symbols) if symbols is not None else hk_daily_universe(
        data_dir, include_cny_counter=include_cny_counter
    )
    if not universe:
        logger.info("港股复权因子同步: 标的清单为空, 跳过")
        return 0, []

    files = repo.daily_repair_files("stock", market=Market.HK)
    if not files:
        # 没有原始日K就定不出参考价 P。这不是「无除权事件」, 而是前置数据缺失,
        # 记 warning 后返回空 —— 调用方 (bootstrap) 应先跑 sync_hk_daily。
        logger.warning("港股复权因子同步: kline_hk_daily 无原始日K, 无法定参考价, 跳过")
        return 0, []

    # 只取算因子必需的三列, 并**一次性**收集整个 universe 的窄表 (排好序):
    # 旧实现逐批 raw_scan.filter(...).collect() 每批都重扫全部日K文件, IO 随
    # 批数线性放大 (全市场 ~15 批 = 15 次全量扫描)。代价是 3 列窄表全量驻留
    # 内存 (IO↓/内存↑ 的权衡); 批内仍逐批建 closes dict, 峰值 dict 内存不变。
    raw_all = (
        scan_daily_parquet(files)
        .select(["symbol", "date", "close"])
        .filter(pl.col("symbol").is_in(universe))
        .sort(["symbol", "date"])
        .collect(engine="streaming")
    )

    own_client = client is None
    if own_client:
        client = EastmoneyClient()

    step = max(1, min(batch_size or HK_ENRICHED_BATCH_SIZE, HK_ENRICHED_BATCH_SIZE))
    out_path = hk_adj_factor_path(data_dir)
    added = 0
    changed: list[str] = []
    # 调用方没给 failed_out 也要自己记一份: 下面「是否落空库」的判定依赖它。
    failed: list[str] = [] if failed_out is None else failed_out
    # 完整性凭据的两个桶: processed = 本轮做过判定的标的, succeeded = 其中分红史
    # 真的拉到的。差集即「本轮新增的 uncovered」。
    processed: set[str] = set()
    succeeded: set[str] = set()
    done = 0
    total = len(universe)
    try:
        for i in range(0, total, step):
            batch = universe[i:i + step]
            raw = raw_all.filter(pl.col("symbol").is_in(batch))
            closes_by_sym: dict[str, dict[date, float]] = {}
            for key, part in raw.partition_by("symbol", as_dict=True, include_key=False).items():
                sym = key[0] if isinstance(key, tuple) else key
                closes_by_sym[sym] = dict(
                    zip(part["date"].to_list(), part["close"].to_list(), strict=True)
                )

            frames: list[pl.DataFrame] = []
            for sym in batch:
                closes = closes_by_sym.get(sym)
                processed.add(sym)
                if not closes:
                    # 定不出参考价 P 就算不出因子。这**不是**「无除权事件」, 故不进
                    # succeeded —— 凭据里留作 uncovered, 下游拒算而非 fill_null(1.0)。
                    logger.debug("港股复权因子 %s: 本地无原始日K, 跳过", sym)
                else:
                    try:
                        events = hk_dividend.fetch_hk_dividend_events(client, sym)
                    except EastmoneyError as e:
                        logger.warning("港股分红事件 %s 拉取失败, 记为失败: %s", sym, e)
                        failed.append(sym)
                        events = None
                    if events is not None:
                        blocked: list[date] = []
                        f = hk_dividend.build_hk_adj_factors(
                            sym, events, closes, blocked_out=blocked
                        )
                        if blocked:
                            logger.warning(
                                "港股 %s 有 %d 个窗口内除权事件无法折算为因子 (%s), "
                                "记为 uncovered, enriched 将拒算 (fail closed)",
                                sym, len(set(blocked)), sorted(set(blocked)),
                            )
                        else:
                            succeeded.add(sym)
                        if not f.is_empty():
                            frames.append(f)
                done += 1
                if on_progress is not None:
                    on_progress(done, total)

            if not frames:
                continue
            new_data = pl.concat(frames, how="diagonal")
            a, c = _merge_adj_factor_store(out_path, new_data)
            added += a
            changed.extend(c)
    finally:
        if own_client:
            client.close()

    # 完整性凭据: **按标的合并** —— 本轮处理过的按本轮结果重写, 没处理的保留上一轮
    # 状态。这样 symbols=[...] 的局部重跑不会把其他标的的凭据抹掉。
    # 🔴 有失败也照写: 这正是凭据存在的理由 —— 让下游能区分「确认无除权事件」与
    # 「拉取失败所以不知道」, 而不是把两者都交给 fill_null(1.0)。
    prev = load_hk_adj_coverage(data_dir)
    covered = set(prev.covered) if prev is not None else set()
    uncovered = set(prev.uncovered) if prev is not None else set()
    covered -= processed
    uncovered -= processed
    covered |= succeeded
    uncovered |= processed - succeeded
    _write_hk_adj_coverage(data_dir, covered, uncovered)

    if not out_path.exists() and not failed:
        # 一轮**全部成功**却没有任何除权事件时也要落一个空库: 空库是「已同步、确认
        # 无事件」的凭据。不落文件的话 sync_hk_enriched 的 fail-closed 闸门永远打不开
        # —— 它区分不了「没同步过」与「同步过但无事件」(见 load_hk_adj_factors 三态)。
        # 有标的失败时**刻意不落**: 那轮结果不完整, 宁可让 enriched 继续中止, 也不能
        # 用一个空库谎称数据齐全。
        _merge_adj_factor_store(
            out_path,
            pl.DataFrame(schema={
                "symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64,
            }),
        )

    logger.info(
        "港股复权因子同步完成: %d 标的 / 新增 %d 行 / 因子变化 %d 标的 / 失败 %d 标的",
        total, added, len(set(changed)), len(set(failed)),
    )
    return added, sorted(set(changed))


@dataclass
class HkEnrichedDropReport:
    """:func:`sync_hk_enriched` 里被 :func:`filter_halt_days` 剔除的规模 (累加器)。

    🔴 **存在的理由是「剔除本身正确但完全静默」**: 港股日K没有成交额列, 零成交日的
    OHLC 是前收盘价的平移 (``open==high==low==close`` 且非 0), 故只被
    ``(volume==0) & (amount==0)`` 这条判据命中。剔除是对的 —— 无成交即无价格发现,
    留着会把 MA/ATR 压平 —— 但调用方只看到 ``enriched_rows`` 偏少, 分不清是
    「本来没数据」「被复权因子闸门拒算」还是「被停牌判据滤掉」。

    实测规模 (2026-11-21, 2838 只 / 233,704 行日K): 剔除 36,445 行 (15.6%),
    与日K里 ``volume==0`` 的行数**逐一相等**; 其中 17 只每一天都零成交 ⇒ enriched
    0 行, 且它们**在** ``coverage.json`` 的 covered 里, 不会出现在 ``uncovered_out``。

    - ``halt_filtered_rows`` —— 被剔除的行数 (``raw.height - enriched.height``;
      ``compute_enriched`` 里唯一减行的步骤就是 ``filter_halt_days``, 前复权用
      ``join_asof(backward)`` 不减行, 已用全表行数恒等式验证)。
    - ``empty_symbols`` —— 有原始日K但 enriched **0 行**的标的 (整段历史都零成交)。
    """

    halt_filtered_rows: int = 0
    empty_symbols: list[str] = field(default_factory=list)


def sync_hk_enriched(
    repo,
    *,
    symbols: Sequence[str] | None = None,
    start: date | None = None,
    batch_size: int | None = None,
    on_progress=None,
    require_adj_factor: bool = True,
    uncovered_out: list[str] | None = None,
    drop_report: HkEnrichedDropReport | None = None,
) -> int:
    """从已落库的港股**原始**日K重算 enriched → ``kline_hk_enriched/``。返回写入行数。

    与 A 股 ``pipeline.recompute_daily_symbols`` 同构: 按标的分批、输入用**完整本地
    原始历史**(指标需要预热窗口)、只发布 ``start`` 起的行。

    **刻意不走 ``EnrichedPublication`` 代次锁**: 那套机制服务于 matrix / 选股器 /
    回测的读一致性, 而港股 enriched 目前没有任何这类读方 (方案 §4 闸3: 港股不进
    unified 视图, 由 ``test_unified_views_exclude_hk`` 钉死)。加锁只会白付代价,
    且 ``_write_daily_partition`` 的 ``generation_asset`` 映射本来就不含港股目录。

    **复权**: 落库是原始价 (``iter_hk_daily_frames`` 强制 ``fqt=0``), 本函数从
    ``adj_factor_hk/all.parquet`` 取因子交给 ``compute_enriched`` 重建复权价, 与
    A 股同构。``require_adj_factor=True`` (默认) 时**因子库不存在即中止并返回 0**
    —— 缺因子会让每个除净日留下假跳空、MA/MACD 随之失真, 属 CONTRIBUTING §3
    警告的「看起来对但错」, 故 fail closed 而非静默用原始价 (方案 §13/§15)。
    仅当明确知道自己在做什么 (如构造测试夹具) 才传 ``False``。

    🔴 **读端必须知道的两件事**:

    1. **部分分红事件无法折算为港币数值** (外币宣派未给折算值 / 分派股份
       spin-off / 红利认股权证) —— 自行按汇率折算即伪造数据 (CONTRIBUTING §3),
       故 :func:`sync_hk_adj_factor` 把含这类**窗口内**事件的标的记为
       **uncovered**, 本函数据凭据**拒算** (fail closed)。早期版本是 warn+跳过
       却仍记 covered, 前复权静默偏高; 占比以美元宣派的老牌蓝筹最高 (2026-11-21
       实测汇丰 ``00005`` 的 95 条事件里 20 条 = 21% 无港币等值)。
    2. **换手率用当前流通股本回溯全历史**。港股无历史股本表 (``historical_shares=None``),
       而 CONTRIBUTING §3.4 要求「优先使用公告日不晚于目标交易日的历史股本」。港股
       全流通、股本变动主要来自增发/回购, 误差通常小于 A 股, 但**不等于没有**。

    港股无涨跌停 (``HK_RULES.has_price_limit=False``) → ``limit_up_price`` /
    ``limit_down_price`` 恒 null, ``consecutive_limit_ups/downs`` 恒 0。**这是正确
    结果不是缺数据**; 读端不得把 null 限价解读成别的语义 (方案 §9.1 AI 护栏)。

    ``market=Market.HK`` 是本函数存在的核心理由: 港股 volume 单位是「股」而 A 股是
    「手」, 走默认 CN 会让换手率**高 100 倍** (方案 §3.1.2)。

    🔴 **两道 fail-closed 闸门** (``require_adj_factor=True`` 时):
    ① 因子库 ``adj_factor_hk/all.parquet`` 不存在 → 整轮中止返回 0;
    ② 完整性凭据 ``adj_factor_hk/coverage.json`` 不存在 → 整轮中止返回 0; 凭据存在
       但某些标的 ``uncovered`` → **只拒算这些标的**, 其余照常, 被拒的写进
       ``uncovered_out``。闸门 ② 补的是闸门 ① 的洞: 逐批 merge 且失败不回滚, 部分
       失败时库照样非空, 缺因子的标的会被 ``fill_null(1.0)`` 当成「从无分红」。

    🔴 **第三类减量不是闸门而是判据**: 过了两道闸门的行仍可能被
    :func:`filter_halt_days` 剔除 (零成交日无价格发现, 留着会把 MA/ATR 压平)。
    剔除正确但**必须回报**, 故有 ``drop_report``: 传入 :class:`HkEnrichedDropReport`
    即回填被剔除的行数与「整段历史零成交 ⇒ enriched 0 行」的标的。不传也会
    ``logger.info`` 汇总, 两个调用方 (HTTP 端点 / 调度管道) 共用这一条出口。
    """
    from app.indicators.pipeline import compute_enriched
    from app.parquet import scan_daily_parquet

    data_dir = repo.store.data_dir
    files = repo.daily_repair_files("stock", market=Market.HK)
    if not files:
        logger.info("港股 enriched 重算: kline_hk_daily 无原始日K, 跳过")
        return 0

    raw_scan = scan_daily_parquet(files)
    if symbols is not None:
        selected = sorted(set(symbols))
    else:
        selected = sorted(raw_scan.select("symbol").unique().collect()["symbol"].drop_nulls().to_list())
    if not selected:
        logger.info("港股 enriched 重算: 标的清单为空, 跳过")
        return 0

    instruments = hk_enriched_instruments(data_dir)
    if instruments.is_empty():
        # 明确拒绝而不是「算出来但缺列」。理由有二:
        # 1) compute_limit_signals 在 instruments 为空时提前返回, 落盘分区里连
        #    turnover_rate 这一列都**不存在**。实测: 若所有分区都缺该列, DuckDB 视图
        #    就没有这个列, 消费方 `SELECT turnover_rate` 直接 BinderException; 若只有
        #    部分分区缺, union-by-name 会补成 NULL —— 同一张表两种行为, 属于
        #    CONTRIBUTING:825 的「写入后存在已知缓存不一致」。
        # 2) 港股无涨跌停, compute_limit_signals 对 HK **只有换手率这一项产出有意义**
        #    (见其 docstring)。没有股本就等于唯一有意义的列缺失, 产出无价值。
        # 注: 港股日K 本就依赖维表 (hk_daily_universe 从它取标的), 走到这里说明维表
        # 被删/损坏, 属异常状态, 该报错而不是静默降级。
        logger.error(
            "港股 enriched 重算中止: 维表 %s 缺失或为空, 无法取得 float_shares。"
            "请先跑 sync_hk_instruments。", HK_INSTRUMENT_RELPATH,
        )
        return 0

    factors_all = load_hk_adj_factors(data_dir)
    if factors_all is None and require_adj_factor:
        # fail closed: 缺因子 ≠ 无除权事件。用原始价算出来的 MA/MACD 会在每个
        # 除净日出现假跳空, 且**数值看起来完全正常**, 属 CONTRIBUTING §3 的
        # 「看起来对但错」, 比直接报错危险得多。
        logger.error(
            "港股 enriched 重算中止: 复权因子库 %s 不存在 (从未成功同步)。"
            "请先跑 sync_hk_adj_factor; 确要以原始价计算须显式传 "
            "require_adj_factor=False。", HK_ADJ_FACTOR_RELPATH,
        )
        return 0
    if factors_all is None:
        logger.warning(
            "港股 enriched 重算: 复权因子库 %s 不存在, 按 require_adj_factor=False "
            "以**原始价**计算 —— 跨除净日的 MA/MACD 会失真", HK_ADJ_FACTOR_RELPATH,
        )

    if require_adj_factor:
        # 🔴 第二道闸门 —— **按标的**的完整性凭据。上面那道只判「因子库在不在」, 判不出
        # 「库非空但某几只的分红史没拉到」: sync_hk_adj_factor 逐批 merge 且失败不回滚,
        # 部分失败时库照样非空。放行的话缺因子的标的会在 _apply_adj_factor 里拿到
        # cum_factor.fill_null(1.0), 被当成「从无分红」→ 前复权价静默偏高。
        # 故凭据缺失一律中止, 凭据里 uncovered 的标的**逐个拒算**。
        coverage = load_hk_adj_coverage(data_dir)
        if coverage is None:
            logger.error(
                "港股 enriched 重算中止: 复权因子完整性凭据 %s 缺失或不可读。"
                "因子库存在也无法判定各标的的分红史是否拉全 —— 缺凭据时 fill_null(1.0) "
                "会把拉取失败的标的当成「从无分红」。请重跑 sync_hk_adj_factor 生成凭据; "
                "确要以原始价计算须显式传 require_adj_factor=False。",
                HK_ADJ_COVERAGE_RELPATH,
            )
            return 0
        uncovered = [s for s in selected if s not in coverage.covered]
        if uncovered:
            shown = ", ".join(uncovered[:20]) + ("…" if len(uncovered) > 20 else "")
            logger.error(
                "港股 enriched: %d 个标的复权因子覆盖不完整, 本轮**拒算** "
                "(fail closed, 等下一轮 sync_hk_adj_factor 补齐): %s",
                len(uncovered), shown,
            )
            if uncovered_out is not None:
                uncovered_out.extend(uncovered)
            selected = [s for s in selected if s in coverage.covered]
            if not selected:
                return 0

    step = max(1, min(batch_size or HK_ENRICHED_BATCH_SIZE, HK_ENRICHED_BATCH_SIZE))
    batches = [selected[i:i + step] for i in range(0, len(selected), step)]
    written = 0
    halt_rows = 0
    empty_symbols: list[str] = []
    for done, batch in enumerate(batches, start=1):
        raw = raw_scan.filter(pl.col("symbol").is_in(batch)).sort(["symbol", "date"]).collect(
            engine="streaming"
        )
        # 空批次 (点名了尚未同步日K的标的) 不写盘, 但**仍要报进度** —— 进度上报只留
        # 这一个出口, 从结构上杜绝「某条分支忘了调 on_progress 导致进度条卡在 99%」
        # 这类漂移。
        if not raw.is_empty():
            enriched = compute_enriched(
                raw,
                # 空帧 = 该批标的无除权事件, _apply_adj_factor 会原样返回 raw;
                # None 仅在 require_adj_factor=False 且因子库缺失时出现。
                factors=(
                    None if factors_all is None
                    else factors_all.filter(pl.col("symbol").is_in(batch))
                ),
                instruments=instruments.filter(pl.col("symbol").is_in(batch)),
                historical_shares=None,
                market=Market.HK,
            )
            # compute_enriched 里**唯一**减行的步骤是 filter_halt_days (前复权走
            # join_asof(backward) 不减行), 故差值即被剔除的零成交日行数 —— 已用全表
            # 恒等式验证: 日K 233,704 行 − 零成交 36,445 行 == enriched 197,259 行。
            # 🔴 剔除本身正确 (无成交即无价格发现, 留着会把 MA/ATR 压平), 但**必须回报**:
            # 港股零成交日的 OHLC 是前收盘价平移 (open==high==low==close 且非 0), 只被
            # (volume==0)&(amount==0) 那条判据命中, 而港股日K没有 amount 列。不回报的话
            # 调用方只看到 enriched_rows 偏少, 分不清是「没数据」还是「被滤掉」。
            if enriched.height < raw.height:
                halt_rows += raw.height - enriched.height
                kept = set(enriched["symbol"].unique().to_list())
                empty_symbols.extend(
                    s for s in raw["symbol"].unique().to_list() if s not in kept
                )
            # 计算用完整历史 (预热 + 连板递推), 发布只取 start 起的行 —— 与 A 股一致。
            output = enriched if start is None else enriched.filter(pl.col("date") >= start)
            if not output.is_empty():
                repo.append_hk_enriched(output)
                written += output.height
        if on_progress is not None:
            on_progress(done, len(batches))

    if written:
        repo.rebuild_views()
    if drop_report is not None:
        drop_report.halt_filtered_rows = halt_rows
        drop_report.empty_symbols = sorted(empty_symbols)
    if halt_rows:
        shown = ", ".join(sorted(empty_symbols)[:20]) + ("…" if len(empty_symbols) > 20 else "")
        logger.info(
            "港股 enriched: filter_halt_days 剔除 %d 行零成交日 (%d 个标的整段历史"
            "零成交 ⇒ enriched 0 行%s)",
            halt_rows, len(empty_symbols), f": {shown}" if shown else "",
        )
    logger.info(
        "港股 enriched 重算完成: %d 标的 / 写入 %d 行 (start=%s)",
        len(selected), written, start or "全量",
    )
    return written


__all__ = [
    "HK_ADJ_COVERAGE_RELPATH",
    "HK_ADJ_COVERAGE_VERSION",
    "HK_ADJ_FACTOR_RELPATH",
    "HK_DAILY_WRITE_BATCH_SIZE",
    "HK_ENRICHED_BATCH_SIZE",
    "HK_KLINE_BEG_DEFAULT",
    "HkAdjCoverage",
    "HkEnrichedDropReport",
    "hk_adj_coverage_path",
    "hk_adj_factor_path",
    "hk_daily_latest_dates",
    "hk_daily_universe",
    "hk_enriched_instruments",
    "iter_hk_daily_frames",
    "latest_hk_daily_date",
    "load_hk_adj_coverage",
    "load_hk_adj_factors",
    "sync_hk_adj_factor",
    "sync_hk_daily",
    "sync_hk_enriched",
]
