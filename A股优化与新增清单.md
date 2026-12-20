# A 股优化与新增清单

> 生成日期：2026-12-20。基于全仓代码盘点（数据/规则/指标/选股/监控/复盘/回测/模拟盘/前端），关键缺口已逐一人工核对源码。
> 状态：**暂不实施，待挑选**。推进时按编号指定即可，逐项实现并按 CONTRIBUTING.md 验证矩阵跑测试。

## 总体结论

A 股能力面已相当完整：涨跌停规则（含 ST/分板块/新股无涨跌幅窗口）、连板/炸板指标、6 阶段情绪周期、连板梯队页、回测 T+1 与涨跌停约束、模拟盘、复盘五渠道推送均已实现；北向、概念/行业板块、龙虎榜数据也已有。剩余空间集中在三类：**金融口径正确性**、**已有数据未充分利用**、**数据源与场景扩展**。

## A. 正确性修复（改动小，建议优先）

### 1. 盘后管道启动补跑（小）

- 现状：`backend/app/jobs/daily_pipeline.py` L1742-1750 仅 `misfire_grace_time=3600`，后端离线错过 15:35 后重启不补跑；同文件 ETF 任务 L1693-1704 已有 `catch_up` 可参照。
- 影响：enriched 连续多日陈旧时，选股/监控/看板静默读旧数据（复盘侧已加门控补偿，但默认关闭且只覆盖复盘）。
- 建议：启动时比对 enriched 最新分区与期望交易日，落后即复用 `_run_pipeline_paused` 补跑；前端可加数据陈旧提示。

### 2. 模拟盘 ST / 新股窗口识别（小）

- 现状：`backend/app/strategy/paper.py` L352-364 自述「ST 未识别」，ST 股按 10% 判涨跌停（应 5%）；也不看上市日期（新股前 5 日无涨跌幅却按 ±10% 拒单）。
- 影响：回测侧已按名称识别 ST（`backend/app/backtest/matrix.py` L1689-1719），两端口径不一致。
- 建议：instruments 维表已有 name/listing_date，复用 `packages/tivelo-market-cn` 的 ST/新股窗口规则。

### 3. 过户费缺失（小）

- 现状：回测 `backend/app/backtest/strategy.py` L666-669 与模拟盘 `backend/app/strategy/paper.py` L343-348 费用只有佣金+印花税+滑点。
- 影响：缺 A 股 0.001% 双边过户费，金额影响小但属金融口径正确性。
- 建议：费用纯函数与配置各加一项，补边界测试。

### 4. 科创板/北交所申报单位（中）

- 现状：`backend/app/market.py` L155-178 `lot_size` 固定 100；`packages/tivelo-market-cn/src/tivelo_market_cn/quantity_presets/2026.2.0.json` 已有科创板 200+1、北交所 100+1 官方预设但未接入后端消费链。
- 影响：模拟盘手数校验会误拒科创板 201~299 股合法委托。
- 建议：按规则表扩展（禁 `if market ==` 分支，有 `test_market_architecture_guard` 守卫），接入包内预设。

## B. 功能增强（中等改动，利用已有数据）

### 5. 封单额进日线契约

- 现状：五档定版 parquet 已落盘（`backend/app/services/depth_service.py`），但 enriched 无封单列。
- 影响：选股/回测无法使用历史封单额因子。
- 建议：左连定版数据补 `seal_amount/seal_vol` 列（缺失为 null，遵循 enriched 列契约）。

### 6. 涨停事件时间线

- 现状：无首次封板时间/开板次数/封板时长；`backend/app/strategy/monitor.py` L1795 封单监控是阈值轮询非事件边沿。
- 建议：用已有分钟 K 派生封板事件，异动页补「开板/回封」即时事件，ladder 监控升级为事件边沿触发。

### 7. 复盘加个人化板块

- 现状：`backend/app/services/market_recap.py` L334 八节模板未含当日策略命中与自选股表现。
- 建议：注入 screener 当日命中摘要与 watchlist 表现，复盘推送更贴用户。

### 8. 龙虎榜插件化 + 独立检索页

- 现状：龙虎榜为 fuyao 专有源（`backend/app/services/market_recap.py` L514），换源该段静默缺失；前端仅复盘页内嵌组件。
- 建议：定义 provider 数据集契约（可先小样本验证 eastmoney 等替代源），加按日期/席位/游资维度的检索页。

### 9. 情绪周期接入回测环境过滤（产品决策）

- 现状：`backend/app/services/market_phase.py` 6 阶段已算好，回测/挖掘环境过滤仍用旧 5 档 state；`docs/market-phase.md` 明确「当前不做」。
- 建议：如需接入属产品决策，需先确认口径与历史回看一致性（概念成分为当前快照，有归属漂移）。

### 10. 分钟级急拉急跌异动

- 现状：异动只有涨停/炸板/翘板/新高新低/放量类（`backend/app/api/abnormal.py`），全仓无急拉急跌/大单实现。
- 建议：基于已有 1 分钟 K 加涨跌幅速率异动，无需 tick 采集。

## C. 数据与场景扩展（较大，先小样本验证）

### 11. 新数据集

- 现状：两融余额、指数成分股、停复牌公告、次新池全仓确认均无（停复牌仅零量推断 `filter_halt_days`；ST 靠名称；行业靠 ext_data）。
- 建议：ext_data/ExtCollector 机制已就绪（`backend/app/services/ext_presets.py` L69-165 有 fuyao 概念/行业预设可参照），走「先小样本验证、有效再转正」流程。

### 12. 交易日历本地权威表

- 现状：`backend/app/services/trading_day.py` L17-32 在线探针失败退化为周几近似，节假日可能误判为交易日。
- 建议：包内已有 `calendar_presets` 版本化机制，可落地本地静态节假日表作兜底。

### 13. 智能机器人定时复盘推送

- 现状：钉钉/企微长连接「智能机器人」仅 @交互，复盘推送走群 Webhook + 邮箱五渠道。
- 建议：为长连接机器人增加定时推送通道（复盘排查任务的延续）。

### 14. paper_execution 能力面扩展

- 现状：`backend/app/custom/paper_execution/README.md` 明确不支持 ETF/分钟策略/叠加策略/市场环境过滤/自定义仓位。
- 建议：按真实需求逐项补齐，复用现有执行契约。

### 15. 小件补漏

- `momentum_3d` 日频列：现仅盘中路径（`backend/app/indicators/pipeline.py` L2297 vs L528-536）。
- ADL 涨跌累积线 / 新高新低差：情绪指标可补充（`backend/app/services/regime_builder.py`）。
- 「10 日 4 次同向」严重异动规则：`backend/app/services/abnormal_moves.py` L10 自述未实现。

## 已确认无需重复建设的能力

- 涨跌停判定（主板 10%/创/科 20%/ST 5%/北交 30%、新股窗口、交易所取整）：`packages/tivelo-market-cn/src/tivelo_market_cn/legacy/price_limits.py`。
- 连板数/炸板/翘板信号、量比、换手、N 日涨幅、MA/MACD/BOLL/KDJ/ATR/RSI：`backend/app/indicators/pipeline.py`。
- 涨跌家数/封板率/连板梯队/涨停溢价/炸板亏钱效应/6 阶段情绪周期：`regime_builder.py`、`market_phase.py`、`market_overview_builder.py`。
- 回测 T+1、涨跌停不可成交、停牌跳过、walk-forward/网格/稳健优化：`backend/app/backtest/`。
- 北向（`plugins/eastmoney/hsgt.py`）、概念/行业板块（ext_presets + sector_rotation）、龙虎榜（fuyao）。
- 前端已有：连板梯队 `/limit-ladder`、市场环境 `/regime`、行业/概念板块、复盘 `/review`、模拟盘 `/paper`、异动监控 `/abnormal`、竞价扫描扩展等。
