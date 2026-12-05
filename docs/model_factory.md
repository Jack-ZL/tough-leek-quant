基建摸清了，方案可以完全长在现有架构上。核心判断先说：**TSP 不需要从零建「模型工场」——挖掘漏斗、统计纪律、任务编排、因子状态机全是现成的，ML 只是接进去的一种新「因子生成器」**（与 GP 公式进化并列）。真正要新建的只有四块：特征/标签层、训练运行时、模型注册表、预测值落库。下面是详细方案。

---

## 一、定位与三条核心决策

1. **预测目标 = 横截面未来收益排序**，不是价格数字。标签取未来 5/10/20 日收益（复权价算），模型输出用于选股排序，与 RPS/挖掘因子同场竞技。
2. **ML 因子必须走既有验证漏斗**，不另开绿灯。产物发布为 `uf_ml_*` 草稿因子，经 [evaluate_candidate_gate](file:///Users/zhaolong/Project/my_code/tradeProgram/tick-stock-panel/backend/app/backtest/mining.py#L198) + 嵌套 OOS（[generate_nested_folds](file:///Users/zhaolong/Project/my_code/tradeProgram/tick-stock-panel/backend/app/backtest/mining.py#L766)）+ NW-t/BH-FDR/DSR（[stats_v2.py](file:///Users/zhaolong/Project/my_code/tradeProgram/tick-stock-panel/backend/app/backtest/stats_v2.py#L27-L128)）裁决——这套正是 GP 进化补 AlphaGPT 短板用的，ML 过拟合风险更高，纪律只能更严。
3. **fail-closed + 可选依赖**：lightgbm/optuna/shap 走 optional extra + import 守护（照 [preparation_models.py L29](file:///Users/zhaolong/Project/my_code/tradeProgram/tick-stock-panel/backend/app/services/engine_jobs/preparation_models.py#L29) 惯例），没装就明示「ML 能力未启用」，绝不让应用启动失败或静默降级出假信号。

## 二、数据流总览

```
enriched 日K (get_enriched_range, repository.py:1634)
   │  69 个内置因子 (factors/registry.py:97) + 价量衍生特征
   ▼
特征矩阵 X (point-in-time, 逐日横截面)     标签 y (未来 N 日复权收益)
   │                                        │
   └──── purged walk-forward 切窗 (embargo ≥ 标签horizon) ────┘
   ▼
训练任务 kind="ml_train" (worker 子进程, heavy 槽串行)
   ▼
模型制品 data/ml_models/{model_id}/ (manifest + 模型文件 + 特征哈希)
   ▼
每日批量推理 → 预测面板 parquet (date= 分区) → 注册为 uf_ml_* 因子
   ▼
既有漏斗裁决 → draft→active→watch→retired (factors/store.py:31)
   ▼
每日 IC 回填 + 漂移告警 → SHAP 归因展示
```

## 三、分期实施

### P0：特征/标签层（无模型，纯数据工程）

- 新模块 `app/backtest/ml_features.py`：从 enriched 批量构建特征矩阵。**口径纪律**：收益类特征用复权价、流动性类用原始价（CONTRIBUTING §3）；所有特征只允许 t 日及以前信息；停牌/新股按现有 filter 惯例剔除。
- 标签：未来 N 日收益，横截面 rank 化（抗离群）。
- **purged 切窗器**：训练/验证折之间 embargo ≥ 标签 horizon（防标签重叠泄漏）；整体仍守 GP 同款 75/25 训练窗/保留窗纪律（[evolution_runtime.py L198](file:///Users/zhaolong/Project/my_code/tradeProgram/tick-stock-panel/backend/app/services/evolution_runtime.py#L198) 为模板），**保留窗全程只碰一次**。
- 验收：合成数据单测钉住「未来信息进不了特征」「embargo 生效」「切窗确定性（固定种子）」。

### P1：LightGBM 基线 + 训练任务 + 因子发布（最小闭环）

- **编排零新造**：`kind="ml_train"` 接入 [make_worker_task](file:///Users/zhaolong/Project/my_code/tradeProgram/tick-stock-panel/backend/app/backtest/worker.py#L224) 分发（:335-359 加 elif），照 [main.py L208-211](file:///Users/zhaolong/Project/my_code/tradeProgram/tick-stock-panel/backend/app/main.py#L208-L211) evolution 模板 spawn 子进程 + `MiningRunStore(namespace="ml")`，取消/恢复/重连白拿；heavy 槽串行防与挖掘/进化抢算力。
- 训练只用训练窗；保留窗一次性裁决，指标走 `compute_rank_correlation`（RankIC/ICIR）+ 既有 gate。
- **关键新契约——预测值落库**：现有因子值由 enriched 现算（DSL 可表达），ML 因子表达不了。方案：每日同步后批量推理，预测面板写 `data/ml_predictions/model={id}/date=…/part.parquet`；因子定义 JSON 增加 `source="ml_model"` + `model_id`，因子读取层按 source 分派到预测面板。**这是本方案唯一的新数据契约**，需按 CONTRIBUTING 落文档+测试。
- 发布照 [publish_survivor](file:///Users/zhaolong/Project/my_code/tradeProgram/tick-stock-panel/backend/app/api/factor_evolution.py#L201) 模式：`uf_ml_{sha1[:12]}`，sha1 覆盖（特征集哈希+训练窗+超参+种子），同配置去重。
- 验收：端到端任务跑通；保留窗访问计数=1 的测试；trials 账本计入每个被评估模型。

### P2：Optuna 自动调参 + 多重检验 accounting

- Optuna 在**训练窗内部**的 purged CV 上调参，保留窗不参与。
- **每个 trial 计入 trials 账本**，DSR 按全部试验次数折减（照 GP 纪律 [factor-evolution.md §trials](file:///Users/zhaolong/Project/my_code/tradeProgram/tick-stock-panel/docs/factor-evolution.md)）——调参 100 次就是 100 次试验，不许只报最好那次。
- 预算闸：n_trials 上限 + 单任务时长上限，heavy 槽内可取消。

### P3：模型注册表 + 每日 IC 回填 + 漂移告警 + SHAP

- `data/ml_models/{id}/manifest.json`：特征哈希、训练窗、trials 数、 gate 结果、状态。状态机复用因子 store 的 draft→active→watch→retired。
- 每日 IC 回填任务（挂日同步后）：滚动 RankIC 均值跌破阈值/连续 N 日显著为负 → 自动 watch + 告警（走现有通知渠道），连续恶化 → retired 停推理。**模型过时报警就是这条，不是新发明**。
- SHAP：树模型原生支持，推理批次存 top-k 特征归因；前端因子详情展示「模型看重什么」。
- 前端：[FactorDiscovery.tsx](file:///Users/zhaolong/Project/my_code/tradeProgram/tick-stock-panel/frontend/src/pages/backtest/FactorDiscovery.tsx#L47) View 联合类型加 `'ml'` + tab 项（:1077）+ 挂载分支（:1136），新组件 `MLWorkbench` 照 `EvolutionWorkbench` 的轮询模式。
- API：独立路由经 `registrar.include_router` 注册（[secondary-development.md L296](file:///Users/zhaolong/Project/my_code/tradeProgram/tick-stock-panel/docs/secondary-development.md#L296)），核心改动按 L3 源码级管理。

### P4：明确暂缓（写进台账防止 scope creep）

深度序列模型（GRU/LSTM/Transformer，需 torch 重依赖）、Stacking 融合、远程算力（SSH/AutoDL）。QuantMind 13 种模型是它的定位，TSP 先用**一个树模型把纪律跑通**——模型数量不是价值，验证纪律才是。

## 四、风险与对策

| 风险                 | 对策                                                                     |
| -------------------- | ------------------------------------------------------------------------ |
| 过拟合自欺           | 保留窗一次裁决 + 全 trials DSR + 嵌套 OOS，漏斗零改动                    |
| 数据泄漏             | purged+embargo 切窗、point-in-time 特征、P0 合成数据测试钉死             |
| 预测面板与行情不同步 | 推理任务挂日同步后、按 date 分区幂等重写；缺面板的日期因子值=null 而非 0 |
| 算力挤占             | heavy 槽串行 + 预算闸 + 可取消                                           |
| 重依赖坏环境         | optional extra + import 守护，坏了只禁 ML 功能并给修复命令               |
| 市场风格漂移         | 每日 IC 回填 + watch/retired 自动降级                                    |

## 五、诚实预期

A 股横截面 ML 选股是高度竞争的领域，**这套方案的价值在「可复现、可审计、会自我退役」的工程纪律，不在保证赚钱**。LightGBM 基线大概率与现有统计因子打平或略胜；真正的增量来自因子组合视角和自动化的失效检测。建议 P0+P1 做完先看保留窗实测结果，再决定 P2/P3 投入。

---

需要的话我可以把这份方案落成 `docs/ml-factory-plan.md` 存档（照 hk-market-plan 的台账风格），或者直接从 P0 开工。你定。
