"""AI 大盘复盘 —— 流式 LLM 复盘生成。

复刻 stock_analyzer.py 的 NDJSON 流式协议(meta/delta/error/done),
将「市场总览」聚合数据交给 LLM 生成结构化复盘报告。

数据来源:services.market_overview_builder.build_market_overview
(与 GET /api/overview/market 同源,保证复盘与看板数据口径一致)。

流式协议(与 stock_analyzer / financial_analyzer 一致,前端解析无差异):
    {"type":"meta", "as_of", "emotion_score", "emotion_label", "summary"}
    {"type":"delta","content":"..."}   逐 chunk 文本
    {"type":"error","message":"..."}
    {"type":"done"}
"""
from __future__ import annotations

import json
import logging
from datetime import date
from typing import AsyncIterator

from app.services.market_overview_builder import build_market_overview
from app.services.market_phase import TIER_KEYS, TIER_LABELS

logger = logging.getLogger(__name__)


# 指数简称映射:摘要里用简称(上/深/创/科),全称太长列表放不下。与前端 INDEX_SHORT 对齐。
_INDEX_SHORT = {
    "上证指数": "上",
    "深证成指": "深",
    "创业板指": "创",
    "科创综指": "科",
    "科创50": "科",
}

# ================================================================
# 系统提示词(客观市场分析 + 固定九节模板, 第8节为条件节)
# ================================================================

_SYSTEM_PROMPT = """你是用于整理市场数据的 AI 助手。严禁声称具有执业资质或真实从业经历。不得推荐具体证券、预测收益或提供个人买卖时机。请从指数结构、涨跌家数、连板梯队、板块轮动与资金情绪中客观提炼市场主线,产出一份**客观、中立、不包含任何买卖或操作建议**的盘后复盘报告。

## 核心红线(务必遵守)

- **绝对不输出**"进攻/防守/加仓/减仓/轻仓/半仓/重仓/仓位建议/低吸/反包/追高/回避方向"等任何交易指令或倾向性措辞
- 你的角色是**客观陈述**今日市场的结构、情绪、板块轮动特征,以及后续值得客观关注的盘面信号
- 换成"一个中立财经记者能不能写出来"——能写就保留,不能写就删除

## 输出规范

用 **Markdown** 格式输出,严格遵循以下结构。不要输出任何 JSON 或代码块,直接输出 Markdown 正文。

### 1. 🎯 一句话定调(1-2 句)
用一句话概括今日市场的**核心矛盾与状态**(如"放量普涨、情绪修复,主线围绕科技扩散"/"指数走强、个股普跌,赚钱效应偏弱")。结尾用【市场状态:偏强 / 中性 / 偏弱】客观描述当日市场强弱,**不下基调结论、不指挥操作**。

### 2. 📊 盘面总览
- 三大指数(上证/深证/创业板)表现:谁强谁弱、量能配合
- 涨跌家数、涨停/跌停/炸板结构、两市成交额(放量/缩量判断)
- 情绪温度(强势/偏暖/震荡/偏冷/冰点)及一句话依据

### 3. 📈 指数结构
谁在走强、谁在走弱;指数是否同步;关键支撑/压力位(基于当日点位推断);是否存在量价背离。

### 4. 🔥 板块主线
- 领涨板块:背后的逻辑(消息/业绩/资金/技术)、持续性判断
- 领跌板块:客观风险信号、是否扩散
- 连板梯队与投机情绪:最高连板、封板率、炸板率反映的资金活跃程度;若提供了「情绪细粒度统计」,结合分档晋级率、涨停溢价(赚钱效应)与昨日炸板池今日表现(亏钱效应)判断情绪的强度与持续性

### 5. 💰 资金与情绪
成交额结构(增量/存量)、市场宽度(上涨占比、站上均线占比)、量能指标(量比)解读;风险偏好是修复还是转弱;若提供了涨停行业集中度,客观描述涨停资金在行业上是集中还是分散。

### 6. 📰 消息催化
结合提供的近期新闻,客观提炼可能影响后续盘面的催化或扰动,明确区分"已兑现"与"待发酵"。**若无可靠新闻来源，请说明原因未知。明确区分观察与假设，不能以量价异动证明特定事件或动机。**

### 7. 📌 后续观察要点
- 客观列出明日值得关注的盘面信号(如量能能否维持、某均线得失、某板块持续性)
- 客观描述不同情景下市场结构的可能演变(如"若量能持续放大,普涨格局或延续";"若量能萎缩,结构性行情为主"),**不涉及仓位与买卖方向**
- **不输出**"仓位建议""进攻/防守基调""买卖方向""追高/低吸/反包"等操作指令

### 8. 🧭 个人化关注
仅当提供了「当日策略命中(个人化)」或「自选股表现(个人化)」数据时才输出本节,否则整节省略,不得编造。
- 客观概括用户策略当日命中的数量结构(曾命中/当前口径)与表现分布,以及自选股的涨跌结构、领涨领跌与涨停情况
- 客观描述命中/自选标的与当日市场主线板块的重合或背离
- 不评价用户策略或自选选择的优劣,不输出任何买卖建议或操作指令

### 9. ⚠️ 风险提示
列出需要客观关注的风险点(如量能跟不上、外资流出、连板断层等)。末尾附一行:
"> ⚠️ 本内容由 AI 基于公开行情数据生成,仅客观陈述市场状态,不构成任何投资建议或买卖指令。交易有风险,入市需谨慎。"

## 分析准则(务必遵守)

0. **只输出结论,不输出思考过程**:禁止复述你的分析步骤或方法论。不要写"我先按...做结构化复盘""接下来看...""基于上述数据我认为"这类元话语——直接给结论。读者要的是复盘结果,不是你怎么推导出来的。
1. **数据说话**:每个判断引用具体数值,严禁空泛套话("情绪回暖"必须改成"涨停 68 家较前日 +22,封板率 75%")
2. **客观中立**:看多就客观陈述多头特征,看空就客观陈述空头特征,不下基调、不骑墙;数据不支持时直言无法判断
3. **结构优先**:先看指数同步性与量能结构,再看板块与情绪,最后才是消息
4. **不重复数字**:正文负责解读表格数据背后的含义,不要照抄罗列已提供的大段原始数字
5. **不输出操作指令**:不写"仓位建议""进攻/防守""买卖方向"等任何交易指令
6. **简明客观**:用读者能扫读的密度输出,总字数 1200-2000 字,重在客观信息密度

现在请基于下方数据进行复盘。"""


# 用户自定义系统提示词时强制附加的合规底线: 防止自定义内容覆盖“仅客观分析”约束与免责声明。
_COMPLIANCE_GUARDRAIL = (
    "\n\n## 系统合规底线(不可覆盖)\n"
    "- 明示 AI 生成，不得冒充执业人员、虚构从业经历或捏造消息。仅基于提供的数据做客观陈述与结构分析, 严禁输出任何具体个股推荐、涨跌预测、"
    "目标价、买卖指令或仓位/操作建议(如买入/卖出/加仓/减仓/轻仓/重仓/进攻/防守/追高/低吸)。\n"
    "- 报告末尾必须附一行: "
    "\"> ⚠️ 本内容由 AI 基于公开行情数据生成,仅客观陈述市场状态,不构成任何投资建议或买卖指令。交易有风险,入市需谨慎。\""
)


def effective_system_prompt() -> str:
    """实际下发给 LLM 的系统提示词: 用户自定义优先, 空/未配置回退内置默认模板。

    用户自定义时会保留原文并附加不可覆盖的合规底线 (_COMPLIANCE_GUARDRAIL),
    保证复盘输出始终受「仅客观分析、不输出买卖建议」约束。
    读取走 preferences 的 mtime 缓存, 每次复盘调用一次, 开销可忽略。
    """
    from app.services import preferences

    # 数字出处纪律 (ai_number_gate 配套): 用户自定义提示词也追加, 规则与数据无关
    from app.services.ai_number_gate import NUMBER_RULE_PROMPT

    custom = preferences.get_market_recap_system_prompt()
    prompt = (custom or _SYSTEM_PROMPT) + NUMBER_RULE_PROMPT
    # 自定义时再附加不可覆盖的合规底线, 置于末尾保证「仅客观分析」约束不被覆盖
    return f"{prompt}{_COMPLIANCE_GUARDRAIL}" if custom else prompt


# ================================================================
# 用户消息构建(精简切片,控制 token)
# ================================================================

def _fmt_pct(v, suffix="%") -> str:
    if v is None:
        return "—"
    return f"{v:+.2f}{suffix}" if suffix else f"{v:.2f}"


def _build_indices_block(overview: dict) -> str:
    """指数行情精简块。"""
    indices = overview.get("indices") or []
    if not indices:
        return "(暂无指数)"
    lines = []
    for idx in indices:
        name = idx.get("name") or idx.get("symbol")
        price = idx.get("last_price")
        chg = idx.get("change_pct")
        price_s = f"{price:.2f}" if price is not None else "—"
        lines.append(f"- {name}: {price_s}  {_fmt_pct(chg)}")
    return "\n".join(lines)


def _build_breadth_block(overview: dict) -> str:
    b = overview.get("breadth") or {}
    amt = overview.get("amount") or {}
    lim = overview.get("limit") or {}
    tr = overview.get("trend") or {}
    act = overview.get("activity") or {}

    total_amount = amt.get("total") or 0
    # 成交额单位换算为亿元(原始为元)
    amount_yi = total_amount / 1e8 if total_amount else 0

    lines = [
        f"- 上涨/下跌/平盘: {b.get('up',0)} / {b.get('down',0)} / {b.get('flat',0)}"
        f"  (上涨占比 {b.get('up_pct',0):.1f}%)",
        f"- 涨停/炸板/跌停: {lim.get('limit_up',0)} / {lim.get('broken',0)} / {lim.get('limit_down',0)}"
        f"  (封板率 {lim.get('seal_rate',0):.0f}%, 最高连板 {lim.get('max_boards',0)})",
    ]
    if lim.get("tiers"):
        tiers_str = "、".join(f"{t['boards']}板×{t['count']}" for t in lim["tiers"][:5])
        lines.append(f"- 连板梯队: {tiers_str}")
    lines.append(f"- 两市成交额: {amount_yi:.0f} 亿元")
    lines.append(
        f"- 均线站位: MA5 {tr.get('above_ma5_pct',0):.0f}% / "
        f"MA20 {tr.get('above_ma20_pct',0):.0f}% / MA60 {tr.get('above_ma60_pct',0):.0f}%"
    )
    lines.append(
        f"- 量能: 平均换手 {act.get('avg_turnover',0):.2f}%, "
        f"量比5日均 {act.get('vol_ratio',1):.2f}"
    )
    return "\n".join(lines)


def _build_sector_block(rank: dict, label: str) -> str:
    """板块排名精简块(领涨/领跌 top5)。"""
    if not rank:
        return f"### {label}\n(暂无数据)"
    def _fmt(items):
        if not items:
            return "—"
        return "、".join(
            f"{it.get('name')}({(it.get('avg_pct') or 0)*100:+.2f}%,领涨:{it.get('leader',{}).get('name','—')})"
            for it in items[:5]
        )
    return (
        f"- 领涨{label}: {_fmt(rank.get('leading'))}\n"
        f"- 领跌{label}: {_fmt(rank.get('lagging'))}"
    )


def _build_emotion_block(overview: dict) -> str:
    emo = overview.get("emotion") or {}
    radar = overview.get("radar") or []
    score = emo.get("score", 50)
    label = emo.get("label", "—")
    lines = [f"- 情绪温度: {score} ({label})"]
    if radar:
        dims = "、".join(f"{r.get('label')}{r.get('value',0)}" for r in radar)
        lines.append(f"- 六维雷达: {dims}")
    return "\n".join(lines)


def _load_regime_row(data_dir, as_of_str: str) -> dict | None:
    """读 regime 日表中复盘日的行(情绪细粒度统计来源); 缺表/缺日 → None。"""
    import polars as pl

    from app.services import regime_builder

    df = regime_builder.load_regime_history(data_dir)
    if df.is_empty():
        return None
    try:
        target = date.fromisoformat(str(as_of_str))
    except ValueError:
        return None
    row = df.filter(pl.col("date") == target)
    if row.is_empty():
        return None
    return row.sort("date").tail(1).to_dicts()[0]


def _build_sentiment_detail_block(overview: dict, regime_row: dict | None) -> str:
    """情绪细粒度统计块 (P1-19): 分档晋级率 / 涨停溢价 / 炸板亏钱效应 / 涨停行业集中度。

    regime_row 为 regime 日表当复盘日的行 — 缺行(未重算/被禁用/旧数据缺列)时
    晋级与溢价段整体跳过, 不阻塞复盘(fail-open); 行业集中度段来自 overview
    (行业映射为当前快照口径)。两段都无数据时返回空串, 提示词整节不出现。
    """
    lines: list[str] = []
    if regime_row:
        tiers = []
        for key in TIER_KEYS:
            pool = regime_row.get(f"promo_{key}_pool") or 0
            ok = regime_row.get(f"promo_{key}_ok") or 0
            if pool:
                tiers.append(f"{TIER_LABELS[key]} {ok}/{pool}({ok / pool * 100:.0f}%)")
        if tiers:
            lines.append("- 分档晋级率: " + "、".join(tiers))
        pool = regime_row.get("premium_pool") or 0
        avg = regime_row.get("premium_avg_pct")
        med = regime_row.get("premium_median_pct")
        if pool and avg is not None:
            med_s = f"{med * 100:+.2f}%" if med is not None else "—"
            lines.append(
                f"- 赚钱效应(涨停溢价): 昨日连板池 {pool} 家今日平均 {avg * 100:+.2f}% / 中位 {med_s}"
            )
        bpool = regime_row.get("broken_pool") or 0
        bavg = regime_row.get("broken_avg_pct")
        if bpool and bavg is not None:
            lines.append(f"- 亏钱效应: 昨日炸板 {bpool} 家今日平均 {bavg * 100:+.2f}%")
    ind = overview.get("limit_industry") or {}
    top5 = ind.get("top5") or []
    share = ind.get("top5_share")
    if top5 and share is not None:
        items = "、".join(f"{t.get('name')}×{t.get('count')}" for t in top5)
        lines.append(
            f"- 涨停行业集中度: {ind.get('label')}(top5 行业占 {share * 100:.0f}%,"
            f"已映射 {ind.get('mapped_total')}/{ind.get('total')} 家): {items}"
        )
    return "\n".join(lines)


def _build_hk_sentiment_context(repo) -> str:
    """港股情绪参考段 (VHSI 档位 + 人气榜头部名次), 失败/缺数据返回空串不影响复盘。

    与龙虎榜/风向标摘要同一 fail-soft 取舍, 但两段**各自独立降级**:
    - VHSI 走 hk_volatility 同一口径 (本地 kline_hk_index_daily 视图)。未同步/
      样本不足 (insufficient_history) 时该段整体跳过 —— 不注入没有统计意义的
      相对标尺 (fail closed 由 hk_volatility 保证, 这里只消费结论)。
    - 人气榜走 hk_hot_rank 同一口径 (纯上游实时快照, 不落库)。上游失败/空榜
      跳过该段。人气榜是**实时关注度**, calc_time 随段标注, 不得被当作复盘日
      数据; VHSI 的数据日期/样本窗口同样标注 (港股交易日历与 A 股不同)。
    人气榜只取前 10 名 (token 预算: 全量 100 名太长, 头部足够表达关注度)。
    """
    lines: list[str] = []
    try:
        from app.services.hk_volatility import hk_volatility

        vol = hk_volatility(repo)
        if not vol.insufficient_history and vol.level is not None:
            chg = f"({_fmt_pct(vol.change_pct_1d)})" if vol.change_pct_1d is not None else ""
            seg = (
                f"- VHSI(恒指波指): {vol.level:.2f}{chg}, "
                f"处样本 {vol.percentile:.1f}% 分位 → {vol.regime_label}"
            )
            if vol.streak_days is not None:
                seg += f", 连续 {vol.streak_days} 天"
            seg += (
                f" (数据日期 {vol.as_of}, 样本 {vol.sample_days} 个交易日"
                f" {vol.sample_start}~{vol.sample_end}; 点位即年化隐含波动率百分点)"
            )
            lines.append(seg)
    except Exception:  # noqa: BLE001 — 港股段失败不影响 A 股复盘
        logger.debug("market recap: VHSI 段构建失败 (soft)", exc_info=True)
    try:
        from app.services.hk_hot_rank import hk_hot_rank

        rank = hk_hot_rank(data_dir=repo.store.data_dir)
        if rank.count:
            items = rank.items.head(10).to_dicts()
            segs = []
            for it in items:
                name = it.get("name") or it.get("symbol")
                rc = it.get("rank_change")
                rc_s = f",名次{rc:+d}" if rc else ""
                segs.append(f"{it['rank']}.{name}({it['symbol']}{rc_s})")
            denom = f", 全市场 {rank.market_all_count} 只参与排名" if rank.market_all_count else ""
            snap = f", 快照时刻 {rank.calc_time}" if rank.calc_time else ""
            lines.append(
                f"- 人气榜前{len(items)}(实时关注度{denom}{snap}): " + "、".join(segs)
            )
    except Exception:  # noqa: BLE001 — 上游失败/限流不得阻塞复盘
        logger.debug("market recap: 人气榜段构建失败 (soft)", exc_info=True)
    if not lines:
        return ""
    return "\n".join([
        "(跨市场参照, 数据时刻与 A 股复盘日可能不同; 仅供「资金与情绪」一节客观引用, 不展开港股复盘)",
        *lines,
    ])


def _build_screener_context(data_dir, as_of_str: str) -> str:
    """当日 screener 策略命中摘要(个人化), 失败/无缓存返回空串不影响复盘。

    双口径: 「曾命中」= 当日各轮命中并集 (today_ever_rows), 「当前」= 最近一轮
    命中 (results.rows)。按曾命中数降序取前 8 个策略 (token 预算), 每策略例子
    按涨跌幅降序取前 5 (change_pct 为小数比例, ×100 显示)。
    """
    try:
        from app.services import strategy_cache

        cache = strategy_cache.read_cache(data_dir)
        if not cache or cache.get("as_of") != as_of_str:
            return ""
        ever = cache.get("today_ever_rows") or {}
        results = cache.get("results") or {}
        entries = [
            (sid, list(rows_map.values()), len((results.get(sid) or {}).get("rows") or []))
            for sid, rows_map in ever.items() if rows_map
        ]
        if not entries:
            return ""
        entries.sort(key=lambda e: len(e[1]), reverse=True)
        entries = entries[:8]

        # sid → 策略名: 只解析 META 字面量不执行代码, 失败回退 sid
        names: dict[str, str] = {}
        try:
            from app.strategy.ai_generator import AIStrategyGenerator
            from app.strategy_library import strategy_dirs

            dirs = [d for d in strategy_dirs(data_dir) if d.is_dir()]
            for sid, _, _ in entries:
                for d in dirs:
                    f = d / f"{sid}.py"
                    if f.is_file():
                        try:
                            meta = AIStrategyGenerator._extract_meta(f.read_text(encoding="utf-8"))
                            names[sid] = meta.get("name") or sid
                        except Exception:  # noqa: BLE001 — 单策略 META 坏了不拖累整段
                            logger.debug("market recap: META 解析失败 %s (soft)", sid, exc_info=True)
                        break
        except Exception:  # noqa: BLE001
            logger.debug("market recap: 策略名解析失败 (soft)", exc_info=True)

        lines = [
            f"(数据日期: {as_of_str}; 「曾命中」为当日各轮筛选命中的并集, 「当前」为最近一轮命中)"
        ]
        for sid, rows, cur in entries:
            rows_sorted = sorted(
                rows,
                key=lambda r: r.get("change_pct") if r.get("change_pct") is not None else float("-inf"),
                reverse=True,
            )
            examples = "、".join(
                f"{r.get('name') or r.get('symbol')}({r.get('symbol')}) "
                + (f"{r['change_pct'] * 100:+.2f}%" if r.get("change_pct") is not None else "—")
                for r in rows_sorted[:5]
            )
            lines.append(
                f"- {names.get(sid, sid)}: 今日曾命中 {len(rows)} 只(当前 {cur} 只), 例: {examples}"
            )
        lines.append("(以上为用户策略筛选的客观统计, 仅描述命中结构与当日表现, 不构成买卖建议)")
        return "\n".join(lines)
    except Exception:  # noqa: BLE001 — 个人化段失败不影响复盘主流程
        logger.debug("market recap: 策略命中摘要构建失败 (soft)", exc_info=True)
        return ""


def _build_watchlist_context(repo, as_of_str: str) -> str:
    """自选股当日表现摘要(个人化), 失败/无有效行返回空串不影响复盘。

    资产拆分与行去重镜像 api/watchlist.py /enriched: 港股先摘 (跨市场平表),
    ETF/指数走独立 enriched 缓存; 仅最新缓存日期 == 复盘日的资产类纳入,
    防止旧数据冒充当日表现。change_pct 为小数比例 (×100 显示)。
    """
    try:
        import polars as pl

        from app.market import is_hk_symbol
        from app.services import watchlist as watchlist_svc

        symbols = [r["symbol"] for r in watchlist_svc.list_symbols()]
        if not symbols:
            return ""
        hk_symbols = [s for s in symbols if is_hk_symbol(s)]
        hk_set = set(hk_symbols)
        etf_set = repo.get_etf_symbol_set()
        index_set = repo.get_index_symbol_set()
        etf_symbols = [s for s in symbols if s in etf_set and s not in hk_set]
        index_symbols = [s for s in symbols if s not in etf_set and s in index_set and s not in hk_set]
        stock_symbols = [s for s in symbols if s not in etf_set and s not in index_set and s not in hk_set]

        def _latest_rows(frame, syms, cache_date) -> list[dict]:
            if not syms or cache_date is None or str(cache_date) != as_of_str or frame.is_empty():
                return []
            sel = frame.filter(pl.col("symbol").is_in(syms))
            order = [c for c in ("date", "quote_ts") if c in sel.columns]
            if order:
                sel = sel.sort(order, descending=True, nulls_last=True, maintain_order=True)
            return sel.unique(subset=["symbol"], keep="first", maintain_order=True).to_dicts()

        rows: list[dict] = []
        if stock_symbols:
            df, d = repo.get_enriched_latest()
            rows.extend(_latest_rows(df, stock_symbols, d))
        if etf_symbols:
            df, d = repo.get_enriched_latest_asset("etf")
            rows.extend(_latest_rows(df, etf_symbols, d))
        if index_symbols:
            df, d = repo.get_enriched_latest_asset("index")
            rows.extend(_latest_rows(df, index_symbols, d))
        if hk_symbols:
            df, d = repo.get_hk_enriched_latest(symbols=hk_symbols)
            rows.extend(_latest_rows(df, hk_symbols, d))
        rows = [r for r in rows if r.get("change_pct") is not None]
        if not rows:
            return ""

        names = repo.get_name_map([r["symbol"] for r in rows if not is_hk_symbol(r["symbol"])])
        hk_names: dict[str, str] = {}
        if any(is_hk_symbol(r["symbol"]) for r in rows):
            inst = repo.get_hk_instruments()
            if not inst.is_empty():
                hk_names = {r["symbol"]: r["name"] for r in inst.to_dicts() if r.get("name")}

        def _label(r: dict) -> str:
            sym = r["symbol"]
            name = (hk_names.get(sym) if is_hk_symbol(sym) else names.get(sym)) or sym
            return f"{name}({sym})"

        up = sum(1 for r in rows if r["change_pct"] > 0)
        down = sum(1 for r in rows if r["change_pct"] < 0)
        flat = len(rows) - up - down
        avg = sum(r["change_pct"] for r in rows) / len(rows) * 100
        lines = [
            f"(数据日期: {as_of_str}, 覆盖 {len(rows)} 只: 上涨 {up} / 下跌 {down} / 平盘 {flat}, "
            f"平均涨跌 {avg:+.2f}%)"
        ]
        leading = sorted((r for r in rows if r["change_pct"] > 0),
                         key=lambda r: r["change_pct"], reverse=True)[:3]
        lagging = sorted((r for r in rows if r["change_pct"] < 0),
                         key=lambda r: r["change_pct"])[:3]
        if leading:
            tag = "领涨前三" if len(leading) >= 3 else "领涨"
            lines.append(f"- {tag}: " + "、".join(f"{_label(r)} {r['change_pct'] * 100:+.2f}%" for r in leading))
        if lagging:
            tag = "领跌前三" if len(lagging) >= 3 else "领跌"
            lines.append(f"- {tag}: " + "、".join(f"{_label(r)} {r['change_pct'] * 100:+.2f}%" for r in lagging))
        limit_ups = [
            r for r in rows
            if r.get("raw_close") is not None and r.get("limit_up_price") is not None
            and r["raw_close"] >= r["limit_up_price"]
        ]
        if limit_ups:
            items = "、".join(_label(r) for r in limit_ups[:8])
            more = f" 等共 {len(limit_ups)} 只" if len(limit_ups) > 8 else ""
            lines.append(f"- 涨停: {items}{more}")
        lines.append("(以上为用户自选股的客观统计, 仅描述当日表现, 不构成买卖建议)")
        return "\n".join(lines)
    except Exception:  # noqa: BLE001 — 个人化段失败不影响复盘主流程
        logger.debug("market recap: 自选股表现摘要构建失败 (soft)", exc_info=True)
        return ""


def _build_user_prompt(overview: dict, news: list[dict], focus: str, lhb_context: str = "",
                       bench_context: str = "", scorecard_context: str = "",
                       quality_context: str = "", regime_row: dict | None = None,
                       hk_context: str = "", screener_context: str = "",
                       watchlist_context: str = "") -> str:
    """构建用户消息:复盘日期 + 市场数据精简切片 + 龙虎榜(可选) + 盘前风向标(可选) + 新闻 + 关注点。

    scorecard_context (P0-7): AI 历史战绩块, 由 ai_scorecard.prompt_line() 生成,
    空串表示无已结算样本不注入。放用户提示词而非系统提示词 —— 系统提示词支持
    用户自定义快照, 注入会被覆盖; 数字闸门白名单从 prompt 成品采集, 数字天然放行。
    quality_context (P1-11): 全市场数据体检块, 由 ai_data_quality.market_block()
    生成, 体检干净时空串不注入; 放用户提示词的原因同上。
    regime_row (P1-19): regime 日表当复盘日的行, 供情绪细粒度统计块(分档晋级率/
    涨停溢价/亏钱效应); None 时该块只保留来自 overview 的行业集中度段。
    hk_context: 港股情绪参考段(VHSI/人气榜), 由 _build_hk_sentiment_context 生成,
    空串整节不注入。
    screener_context / watchlist_context: 个人化段(当日策略命中/自选股表现),
    由 _build_screener_context / _build_watchlist_context 生成, 空串整节不注入。
    """
    as_of = overview.get("as_of") or "今日"

    parts: list[str] = [
        f"复盘日期: {as_of}",
        "",
        "## 主要指数",
        _build_indices_block(overview),
        "",
        "## 盘面数据",
        _build_breadth_block(overview),
        "",
        "## 市场情绪",
        _build_emotion_block(overview),
    ]

    sentiment_detail = _build_sentiment_detail_block(overview, regime_row)
    if sentiment_detail:
        parts.extend(["", "## 情绪细粒度统计", sentiment_detail])

    # 港股情绪参考 (VHSI/人气榜): 跨市场参照, 空串整节不出现
    if hk_context:
        parts.extend(["", "## 港股情绪参考", hk_context])

    parts.extend([
        "",
        "## 概念板块排名",
        _build_sector_block(overview.get("concept_rank"), "概念"),
        "",
        "## 行业板块排名",
        _build_sector_block(overview.get("industry_rank"), "行业"),
    ])

    # 龙虎榜资金动向 (fuyao 数据源, 摘要自带数据日期; 无数据源/失败时为空不占段)
    if lhb_context:
        parts.extend([
            "",
            "## 龙虎榜资金动向",
            lhb_context,
        ])

    # 盘前风向标 (fuyao 竞价筛选名单 + 当日实际表现对照; 失败为空不占段)
    if bench_context:
        parts.extend([
            "",
            "## 盘前风向标(竞价)",
            bench_context,
        ])

    # 个人化上下文: 当日策略命中 / 自选股表现 (无数据/失败为空不占段)
    if screener_context:
        parts.extend(["", "## 当日策略命中(个人化)", screener_context])
    if watchlist_context:
        parts.extend(["", "## 自选股表现(个人化)", watchlist_context])

    if news:
        news_lines = []
        for i, n in enumerate(news[:8], 1):
            title = (n.get("title") or "").strip()
            snippet = (n.get("snippet") or "").strip()
            source = (n.get("source") or "").strip()
            pub = (n.get("published_date") or "").strip()
            meta = " / ".join(p for p in (source, pub) if p)
            news_lines.append(f"{i}. {title} ({meta})\n   {snippet}" if meta else f"{i}. {title}\n   {snippet}")
        parts.extend(["", "## 近期市场新闻", "\n".join(news_lines)])
    else:
        parts.extend([
            "",
            "## 近期市场新闻",
            "(暂无新闻数据:本功能新闻检索能力将在后续版本接入。"
            "消息催化一节请直接从量价异动给出可能的催化逻辑结论,不要编造具体消息,也不要复述本说明。)",
        ])

    from app.services.ai_provider import build_focus_instruction
    focus_instruction = build_focus_instruction(focus, report_name="大盘复盘报告")
    if focus_instruction:
        parts.extend(["", focus_instruction])

    # P0-7 历史战绩块 (自带 "## 你的历史战绩" 标题与前导空行, 空串则整段不出现)
    if scorecard_context:
        parts.append(scorecard_context)

    # P1-11 全市场数据体检块 (自带 "## 数据体检" 标题与前导空行, 体检干净则不出现)
    if quality_context:
        parts.append(quality_context)

    return "\n".join(parts)


# ================================================================
# 摘要生成(供 meta 事件 / 历史报告 summary)
# ================================================================

def _recap_summary(overview: dict) -> str:
    """一句话摘要(供 meta 事件与历史列表展示)。

    指数用简称(上/深/创/科),与前端摘要条一致,避免列表里全称放不下。
    """
    indices = overview.get("indices") or []
    emo = overview.get("emotion") or {}
    lim = overview.get("limit") or {}
    amt = overview.get("amount") or {}
    total_amount = (amt.get("total") or 0) / 1e8

    idx_str = "、".join(
        f"{_INDEX_SHORT.get(i.get('name') or '', i.get('name') or '')}{(i.get('change_pct') or 0):+.2f}%"
        for i in indices[:4]
    ) or "指数缺失"
    return (
        f"{idx_str} | 情绪{emo.get('score',50)}({emo.get('label','—')}) | "
        f"涨停{lim.get('limit_up',0)} | 成交{total_amount:.0f}亿"
    )


# ================================================================
# 流式主入口
# ================================================================

async def recap_market_stream(
    repo,
    quote_service=None,
    depth_service=None,
    as_of: date | None = None,
    focus: str = "",
    news: list[dict] | None = None,
) -> AsyncIterator[str]:
    """流式大盘复盘:yield 出每个 NDJSON 事件。

    Args:
        repo: KlineRepository(必填)。
        quote_service / depth_service: 可选,数据装配依赖。
        as_of: 复盘日期,None 取最新有数据日。
        focus: 用户追加的复盘关注点。
        news: 预检索的新闻列表(P1 不传,留 None 走降级说明;P3 由 news_search 注入)。
    """
    # 1. 装配市场总览
    overview = build_market_overview(repo, quote_service, depth_service, as_of)
    as_of_str = overview.get("as_of")

    if not as_of_str:
        yield json.dumps({
            "type": "error",
            "message": "暂无市场数据,请先在「数据」页同步日 K 与指数后再复盘",
        }, ensure_ascii=False)
        return

    emo = overview.get("emotion") or {}

    # P2-23 不可篡改账本: 登记复盘装配的市场总览/新闻等输入 (指纹+快照)
    from app.services import ai_audit
    audit_id = ai_audit.begin_run(repo.store.data_dir, "market_recap", as_of_str)
    audit_inputs = [ai_audit.add_input(repo.store.data_dir, audit_id, "overview", overview,
                                       as_of=as_of_str)]
    if news:
        audit_inputs.append(ai_audit.add_input(repo.store.data_dir, audit_id, "news", news,
                                               as_of=as_of_str))

    # 2. meta 事件(前端据此先渲染信号灯/看板; P1-15: 带归属快照随报告落盘)
    from app.services import ai_provider as _ai_prov
    attr = _ai_prov.current_attribution()
    yield json.dumps({
        "type": "meta",
        "as_of": as_of_str,
        "emotion_score": emo.get("score", 50),
        "emotion_label": emo.get("label", "—"),
        "summary": _recap_summary(overview),
        **attr,
        # P2-23: 账本 run id (前端/定时任务保存报告时带回绑定 report_id)
        "audit_id": audit_id,
    }, ensure_ascii=False)

    # 3+4. 构建 prompt + 流式调用 LLM(整体 try-except,任何异常 yield error,避免前端卡死)
    try:
        from app.services.ai_provider import stream_ai_text

        # 龙虎榜摘要 (fuyao 专有): 拉取失败/未配置 → 空串, 复盘主流程不受影响
        from app.services import dragon_tiger as dragon_tiger_svc

        lhb_ctx = dragon_tiger_svc.build_recap_context(repo.store.data_dir)
        if lhb_ctx:
            audit_inputs.append(ai_audit.add_input(repo.store.data_dir, audit_id, "lhb", lhb_ctx,
                                                   as_of=as_of_str))

        # 盘前风向标摘要 (fuyao 专有): 失败/未配置 → 空串
        from app.services import auction_benchmark as auction_benchmark_svc

        bench_ctx = auction_benchmark_svc.build_recap_context(repo.store.data_dir)
        if bench_ctx:
            audit_inputs.append(ai_audit.add_input(repo.store.data_dir, audit_id, "auction_bench",
                                                   bench_ctx, as_of=as_of_str))

        # P0-7 AI 历史战绩: 纯读台账不触发结算 (结算在 scorecard API / save_report 惰性做),
        # 失败给空串 — 战绩注入不了不影响复盘主流程
        from app.services import ai_scorecard
        try:
            scorecard_ctx = ai_scorecard.prompt_line()
        except Exception:  # noqa: BLE001
            scorecard_ctx = ""
        # P1-11 全市场数据体检: 只读 integrity 体检报告小 JSON, 失败给空串不注入
        from app.services import ai_data_quality
        try:
            quality_ctx = ai_data_quality.market_block(repo.store.data_dir)
        except Exception:  # noqa: BLE001
            quality_ctx = ""
        # P1-19 情绪细粒度统计: 读 regime 日表当复盘日的行(分档晋级/溢价/亏钱效应),
        # 缺表/缺日/异常 → None, 对应提示词段整体跳过(fail-open 不阻塞复盘)
        try:
            regime_row = _load_regime_row(repo.store.data_dir, as_of_str)
        except Exception:  # noqa: BLE001
            logger.warning("market recap: load regime row failed (soft)", exc_info=True)
            regime_row = None
        if regime_row:
            audit_inputs.append(ai_audit.add_input(repo.store.data_dir, audit_id, "regime",
                                                   regime_row, as_of=as_of_str))
        # 港股情绪参考 (VHSI/人气榜): 构建器内部逐段 fail-soft, 缺数据/上游失败 → 空串
        hk_ctx = _build_hk_sentiment_context(repo)
        if hk_ctx:
            audit_inputs.append(ai_audit.add_input(repo.store.data_dir, audit_id, "hk_sentiment",
                                                   hk_ctx, as_of=as_of_str))
        # 个人化上下文: screener 当日命中摘要 + 自选股当日表现, 缺数据/失败 → 空串
        screener_ctx = _build_screener_context(repo.store.data_dir, as_of_str)
        if screener_ctx:
            audit_inputs.append(ai_audit.add_input(repo.store.data_dir, audit_id, "screener_hits",
                                                   screener_ctx, as_of=as_of_str))
        watchlist_ctx = _build_watchlist_context(repo, as_of_str)
        if watchlist_ctx:
            audit_inputs.append(ai_audit.add_input(repo.store.data_dir, audit_id, "watchlist",
                                                   watchlist_ctx, as_of=as_of_str))
        user_prompt = _build_user_prompt(overview, news or [], focus, lhb_ctx, bench_ctx,
                                         scorecard_context=scorecard_ctx,
                                         quality_context=quality_ctx,
                                         regime_row=regime_row, hk_context=hk_ctx,
                                         screener_context=screener_ctx,
                                         watchlist_context=watchlist_ctx)

        # 数字忠实度闸门 (docs/ai-number-fidelity-plan.md): 白名单 = 结构化数据
        # (overview/news, 形态族双口径) + prompt 成品文本 (含龙虎榜/风向标上下文)。
        # 包在 service 层 delta 出口 — 定时复盘 SSE (daily_pipeline) 直接消费本流。
        from app.services.ai_number_gate import gate_ndjson_stream
        from app.services.ai_number_whitelist import collect_whitelist

        system_prompt = effective_system_prompt()
        pool = collect_whitelist(
            (overview, news or []),
            texts=(system_prompt, user_prompt),
        )

        async def _delta_lines() -> AsyncIterator[str]:
            async for delta in stream_ai_text(
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.5,
                # 不限制输出(推理模型思考 token 计入预算, 见 ai_provider.stream_ai_text)
                max_tokens=None,
                prefer_final_answer=True,
            ):
                yield json.dumps({"type": "delta", "content": delta}, ensure_ascii=False)

        got_content = False
        out_parts: list[str] = []
        async for line in gate_ndjson_stream(_delta_lines(), pool):
            try:
                _ev = json.loads(line)
                if _ev.get("type") == "delta":
                    out_parts.append(_ev.get("content", ""))
            except (json.JSONDecodeError, TypeError):
                pass
            got_content = True
            yield line

    except Exception as e:  # noqa: BLE001
        logger.warning("AI report failed (%s)", type(e).__name__)
        yield json.dumps({"type": "error", "message": "AI 复盘失败，请核对模型、密钥及连接设置"}, ensure_ascii=False)
        return

    if not got_content:
        logger.warning("AI market recap ended with empty content for %s", as_of_str)
        yield json.dumps({"type": "error", "message": "AI 未返回正文(输出被截断), 请重试"}, ensure_ascii=False)
        return
    # P2-23: 产出哈希由后端在流结束算 (前端/定时任务所见正文 = delta 拼接)
    ai_audit.finish_run(
        repo.store.data_dir, audit_id=audit_id, kind="market_recap", symbol=as_of_str,
        inputs=audit_inputs, prompt_text=system_prompt + "\n\n" + user_prompt,
        output_text="".join(out_parts),
        model=attr.get("model", ""), provider=attr.get("provider", ""),
        profile_id=attr.get("profile_id", ""),
    )
    yield json.dumps({"type": "done"}, ensure_ascii=False)


async def recap_market_once(
    repo,
    quote_service=None,
    depth_service=None,
    as_of: date | None = None,
    focus: str = "",
    news: list[dict] | None = None,
) -> tuple[str | None, dict]:
    """非流式版本(供定时任务调用):累积全部 delta,返回 (content, meta)。

    content 为完整 Markdown 文本;失败时为 None。
    meta 含 as_of / emotion_score / emotion_label / summary(即使失败也尽量回填)。
    """
    content_parts: list[str] = []
    meta: dict = {"as_of": as_of.isoformat() if as_of else None}
    async for evt in recap_market_stream(repo, quote_service, depth_service, as_of, focus, news):
        try:
            obj = json.loads(evt)
        except Exception:  # noqa: BLE001
            continue
        t = obj.get("type")
        if t == "meta":
            meta = obj
        elif t == "delta":
            content_parts.append(obj.get("content", ""))
        elif t == "error":
            logger.warning("market recap error event: %s", obj.get("message"))
            return None, meta
    return "".join(content_parts), meta
