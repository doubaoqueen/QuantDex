# QuantDex 改造路线：从多账户仪表盘到可验证的日级决策系统（2026-12）

> 本文是 D-128 的研究与实施蓝图。目标不是"生成一个保证赚钱的系统"，而是把项目收缩成一个
> **可信、可证伪、可长期运行的日级研究与决策工具**，并为 Hermes 本地信息助手预留正确的接口。
> 文中数字来自仓库 artifact（2026-12-16）与公开研究；不构成投资建议。

## 0. 一句话判断

工程/审计已经明显脱离"玩具级"；但 **alpha 证据弱、账户过多、日报仍是数据转储**。
当前最稀缺的不是更多因子/模型/面板，而是：**单一优先事项、停止条件、一个可靠的决策界面**。

## 1. 已确认的事实（改造依据）

| 事实 | 证据 | 含义 |
|---|---|---|
| 当前 live 默认（主板固定 Top50/20）不被历史证据支持 | 12-16 重跑：策略 +39.35% vs 同池等权 +51.63%（-12.28pp；D-124 旧窗 -8.32pp） | 主基准改用**同池等权**；先别把 1M 回测当可下注 alpha |
| 随机对照 B 只有 74 分位 | D-096：A 口径 96.5，换手匹配 B 口径 74.0，p90 > 策略 | 与运气不可区分；不能单引 A 口径 |
| 多重检验结果诚实但偏负 | 481 枚举因子 0 存活；46 手写因子 FDR 后 0/46；D-112 两新家族增量年年为负 | 停止 481 式挖矿；新假设先预注册 |
| 几乎没有合法 live 再平衡 | large/div/topk 最后成交 11-03（含 D-057 事故）；small 12-01；12-28 才是切主板后首次主要调仓 | 当前 live 只有约 1 个独立周期，不能证明 alpha |
| 风险预算与容量矛盾 | L=2 万 vs 1M 设计；62,480 元回放约 33 只/53% 仓位、年化 -0.3% vs 引擎 +3.4% | 1M、L=2 万、50-80 只分散三者不能同时成立；真钱前先重算 L/预算 |
| 规则时间线有缺口 | 2026-07-06 主板 ST 涨跌幅 ±5%→±10%（当前 `board_limit` 仍 5%）；主板新股前 5 日无涨跌幅未建模 | P0 修规则时间线并审计 2026H2；未审计前不宣称 R2 2026 完全合规 |
| 8 周/90 天不能裁决 alpha | t≈IR×√T；8 周≈0.15 年、独立周期≈2；IR=0.8 时 8 周期望 t≈0.3 | 12-29 改为"执行归因 + 风险预算复核 + 长观察起点"，不设 alpha 裁决日 |

## 2. 账户收口：4→2→1，分轮、不物理合并

**原则**：`enabled=False` 归档，不删配置/账本/报告；不物理合并 SQLite；用"一个主账户 + 一封合并
日报 + 归档只读"实现用户要的"合并"；任何归档前 `pending=0`、最后快照/日报齐、19 审计 PASS。
**2026-12-17 用户裁决：large"目前毫无作用"，不再保留**；因此 Round 1 由 4→3 改为 4→2，
主账户改为 topk。

| 轮次 | 时点 | 动作 | 启用账户 | 理由 |
|---|---|---|---|---|
| Round 1a | 2026-12-16（D-128） | 停 **small**（归档） | 3：large, div, topk | small 与 large 同 corrected；2000 元成本 1.89% 本金、62 号回放平均持仓 0，不是策略；只作执行演练，不承担策略验证 |
| Round 1b | 2026-12-17（D-129，用户裁决） | 停 **large**（归档）；topk 为默认主账户、div 为条件卫星 | **2：div, topk** | large 与 topk 同因子；固定 Top50/20 历史上跑输同池 EW，用户判定"毫无作用"；topk 换手更低、R2 topkdrop OOS 相对更好，且 12-28 承担首次真实 Dropout 轮换 + 688 退出 |
| Round 2 | 12-29 归因后（12-30 起） | div 以"覆盖≥80% + 同池对照 + 预注册稳健性/成本容量 + 相对 topk/EW 稳定优势"为门槛；不再因覆盖不足默认淘汰 | **1（默认 topk）或 2（若 div 通过预注册）** | D-139：覆盖 87.7%、dy_ttm 63.9%；05/06 重跑 + 同池 EW 对照为正（2018 +2.91pp/OOS +5.36pp/2022 +14.45pp/年），但仍缺 DSR/PBO/预注册主比较；不能据此宣布 alpha |
| Round 3 | 2027Q1（≥8 周且≥2 个完整调仓周期后） | 若 div 保留，再按预注册门槛复核；默认 final=topk（或另行预注册新策略） | **1：topk**（默认） | 任何换主策略都重新起 live clock，不借"缩账户"直接换仓 |

**为什么不是现在全砍**：12-28 是 topk 自 11-03 后首次卖出（0 卖 → 真 Dropout 样本），也是
topk/div 卖出不可买的 688009 的窗口；D-099 已把 12-29 第二次归因写成"有真 Dropout 样本"。
立即停 topk 会同时丢证据、冻结 688009。**证据保全优先于多砍一个账户。**

**large 归档的取舍（如实记录）**：large 于 12-17 归档，不再参与 12-28 调仓，因此其
688009/688303（约 4.3% NAV）随账本冻结在归档中，不再卖出；topk/div 仍在 12-28 卖出
各自 688009。把 large 的免买持仓留在归档是用户"不再保留 large"裁决下的已知代价，
不静默处理。若未来要清掉，需单独做一次归档账户的只读审计/离线处置，不能算正常调仓。

**Archive Pack（每个归档账户）**：账本快照、成交 CSV、NAV、日报、策略/参数、commit、数据
vintage、最后成交/净值、已知事故（11-03、topk 10-26~10-30 事故期报告、large 归档时冻结的 688）、归档原因/
日期/负责人。`51_shadow_attribution.py <date>` 已可含归档账户并按截止日截断；`19`/`36` 审计
覆盖全部账户。**open-loop register**：合并账户/补数据/参数迁移/决策到期全部入表，Hermes 可查、
不可自行改状态，周报展示，关闭需证据。

## 3. 日级日报 v2：Decision Brief（动作在前，数据在后）

当前日报的问题：没有"今天要做什么/截止何时/默认动作"；只给基准点位不给超额；没有 1σ 噪声带；
出池/停牌/现金拖累不标；账户全文合并、决策噪音大；没有未结事项/审批状态；没有"不要做什么"。

**一页纸结构**（目标 ≤2 分钟读完）：

| 区块 | 内容 | 规则 |
|---|---|---|
| 顶部动作框 | 动作（无/审批/异常）、截止时间、默认动作、下一调仓日、账户状态 | 主题直接写 `[无需操作]/[需审批]/[异常]/[调仓日]` |
| 系统状态 | 数据截至日、任务/锁、账本自检、缺账户、规则版本、异常 | 异常可见；缺账户/数据过期默认 fail-closed |
| 组合 vs 基准 | 日/月/自成立 vs **同池等权**（CSI300 全收益仅次基准）；1σ 噪声带；仓位/现金；回撤 | 1σ 例：topk 年化波动 ~16% → 日 1σ≈1.0%；-0.67% 是正常噪声 |
| 风险/容量 | 回撤 vs L；持仓数；现金拖累；出池/停牌/流动性 | 688009/688303 这类出池持仓必须显式标"待清理" |
| 异常队列 | 拒单、涨跌停、停牌、出池、数据过期、账户缺失、审批反转 | 仅可行动异常；等级/截止/默认处理 |
| 流程合规 | 成交/滑点/费用/换手；否决/人工干预记录 | 与账本一致；0 stale pending |
| 未结事项 | 合并账户、补数据、参数迁移、决策到期 | 周报展示直到关闭；逾期高亮 |
| 证据变化 | 周/月：DSR/PBO、因子、回测 vs 实盘、P0 结果 | 日报不裁决 alpha；链接来源 |
| 附录/链接 | 完整持仓/成交/控制台 | 默认不进邮件正文 |

**硬规则**：数字由代码/模板算，LLM 只写有引用的解释；不写日度 alpha p 值；不因单日涨跌给动作；
不出池不隐藏；默认"无需操作"；日报应**减少**而不是诱发交易（Barber & Odean, 2000）。

**落地状态（D-133/D-134，2026-12-19）**：已完成顶部动作/截止/默认/下一动作、系统状态与出池、
组合 vs 同池等权（回测代理）+ 沪深300 全收益近似、仓位/现金/回撤/日 1σ；合并邮件顶部
"今日动作"；明细保留在下。D-134 追加：主题动作标签（`【调仓日】[需审批]/[无需操作]`、
`[无需操作]`、`⚠️[自检异常]/[审计异常]/[账本缺口]`）、`config/open_items.json` open-loop
未结事项进日报/邮件、持仓预警/拒单/自检异常进顶部。D-135 追加：全部否决改为**服务端重查
全部 pending + 事务 + 回查剩余=0 + 审计 before/after + UI 仅 ok 才报完成**（真实 pending
端到端验证 OI-010）；12-28 后确认。D-137 追加：合并邮件默认只发 Decision Brief 摘要 +
明细链接（完整持仓/成交/预警留在报告文件/控制台）；历史 12-18 旧邮件不改。**未完成**：
12-28 真实审批端到端；不写日度 alpha p 值、不因单日涨跌给动作。

## 4. 研究证据闸门（先冻结，再运行）

建议写入一页《研究章程》，阈值先写死：

- **G0 数据/执行**：候选股票日 ST 覆盖 ≥95%；规则时间线完整（ST 10%、新股无涨跌幅、
  印花税/过户费）；0 未解释对账差/出池；数据过期不下单。
- **G1 试验账本**：每个因子/参数/模型/prompt 都入 trial registry；失败留档；N 可计算。
- **G2 统计/成本**：OOS 对同池 EW：DSR≥0.95、PBO≤0.25、20bp 滑点后净超额>0、随机对照 B≥90
  分位、参数稳定； mined factor 用 t>3（Harvey-Liu-Zhu, 2016）。当前没有候选通过。
- **G3 机制/暴露**：size/sector/shell/vol/liquidity 控制；不能是小盘/壳单一代理
  （Liu-Stambaugh-Yuan, 2019）；子区间稳健。
- **G4 容量/风险**：真实预算下平均持仓≥25 只、仓位≥85%；满仓折算 MDD 在 L 内。
- **G5 live 执行**：≥3 个独立调仓周期、0 对账断裂、滑点中位数≤10bp、0 漏审批。
- **G6 信息优势**：PIT 语料、时间戳、盲测、事件研究增量、T+1 可交易、成本、FDR/DSR、
  金标集、注入/假新闻测试；未开始。
- **G7 报告/运维**：20/20 交易日 19:30 前送达；0 漏动作/静默缺账户；1 个 active；报告≤2 分钟；
  归档完整。

**12-29 的正确用法**：执行归因（实际 vs 同信号同成本反事实、费用/滑点、审批/拒单）、风险预算
复核、预注册长期观察起点；**不要给 alpha 下结论**。8 周≈2 个独立周期，即使真实 IR=0.8 也几乎
必然 t<0.5（Lo, 2002；Bailey & López de Prado, 2012/2014）。

**规则时间线 P0（D-132 + D-138）**：`board_limit()` 已按生效日支持主板 ST ±5%→±10%
（2026-07-06，已核对证监会上海/证券时报/上证报/深交所），并补测试；R2 已全量按新规则重跑
（`mainboard_tournament_r2_st10_20261219`）：OOS 排序/结论不变，2026H2 仅 corrected_2f
+0.06pp、其余≈0；旧 R2 与新 R2 两套产物并存，引用必须区分口径。主板新股前 5 日无涨跌幅
（需上市日）仍未建模（OI-011）；ST 表仍部分修复（296 只<95%、未知 452,894 行）。

## 5. Hermes × Evidence Proxy：信息优势怎么做才不自欺

**定位**：Hermes = 研究馆员 + 运维副驾 + 信息分诊；不是 alpha oracle，不是交易员。
**证据代理（Evidence Proxy）** = 唯一出网点：官方源优先（巨潮/交易所/公司 IR/监管）→ 原始归档
（sha256、不可变）→ 解析 → 去重/实体 → PIT 存储 → 检索/引用 → EvidencePack；Hermes 不直接
上网，只经窄菜单只读 MCP 查证据；所有主张带 `[E#]` 引用、时间戳、`available_at`、模型/prompt/
index 版本。**数字来自原文或确定性计算；LLM 不算数、不预测、不给目标价、不下单。**

**本机事实（2026-12-17 核验，修正 D-128 的错误假设）**：
- Hermes Agent（Nous Research）已安装并在运行（`C:\Program Files\WindowsApps\NousResearchInc.HermesAgent_*`），
  `config.yaml` 已配 `model.provider=qwen4-local`、`base_url=http://127.0.0.1:8080/v1`。
  默认 full toolset（terminal/file/browser/computer_use/code_execution）+ `approvals.mode: "off"`
  ——**不能直接用默认 profile 给财务任务**；应建专用只读 profile，仅开只读 MCP + clarify。
- **qwen4-35b-a3b 已部署在 `D:\qwen4`，不是 Ollama**：llama.cpp（UD-Q4_K_M 两片 32.8G，
  `--n-cpu-moe` 分层 + dflash，`-c 131072`；64K 约 25-26 tok/s），OpenAI 兼容
  `http://127.0.0.1:8080/v1`、模型名 `qwen4`；启动脚本 `D:\qwen4\start-qwen4.ps1`。
  早先"只有 qwen3:8b、12GB 不够"是因为只查了 Ollama；实际 CPU/GPU 分层部署可用，**不再需要云额度**。
  Qwen4 结果默认开思考；抽取/简报用 `reasoning_effort=off`。

**已落地 MVP（D-130；D-140 向市场调查员扩展；先影子，后进邮件）**：
1. 证据源：东方财富公告索引（akshare `stock_notice_report`，**标题/类型级**）；覆盖目标池
   （持仓+候选 Top50+观察池，实测 125 只）；不接媒体/研报/社媒；不做向量库。CNINFO/交易所
   原文与全文是下一步，当前不得宣称读过公告全文。
2. 输出 `data/store/briefs/YYYY-MM-DD.{json,md}`：3-5 条"今日必看" + 组合/候选相关 + 覆盖与缺口；
   每条带 `[E#]`/id/URL；页脚"AI 生成研究摘要，不构成投资建议"；确定性模板可独立运行。
3. 前 10 个交易日 100% 人工复核、草稿不进邮件；通过后高影响事件仍需人工，随机 20% 抽检；
   失败/缺口明示，不阻断账户邮件。
4. 金标集 100→300 条（10+ 事件类型；数字/引用/PIT/注入/修订/仅日期/盘后）；本地 Qwen4 基线 vs
   关键词基线 vs 本地 Qwen4；门槛：引用可解析 100%、支持精确率≥95%、unsupported claim≤2%、
   数字≥98%、PIT 泄漏 0、注入测试 0 次执行外部指令；达标才扩源。
5. 权限 L0（D-140 更新）：MCP 只读 16 工具——8 个影子盘/证据 + 8 个市场调查
   （quote/intraday/daily/dossier/news/notices/financials/market_overview）；SOUL 重写为独立
   A 股市场调查员（证据分层/反方/利好验证/条件化去留），技能 `market-investigator` 负责
   市场调查，`quantdex-research` 仅是数据查询手册。**独立只读 profile `quantdex`**：启用
   web/memory/session_search（只取公开信息/写研究记忆）；关闭 browser/terminal/file/
   code_execution/vision/image_gen/tts/delegation/cronjob/computer_use/connections/
   mobile_device；wrapper `C:\Users\Administrator\.local\bin\quantdex.bat`（未进 PATH）。
   默认 profile 仍 full toolset——财务研究请用 quantdex profile；不给 `.env`/账本/SMTP/券商，
   无交易权限。

**P0 信息研究（先于管线）**：选 1-2 个事件类型（回购/业绩预告等）、1 个持有期（20 日）、
1 个方向假设、1 个基准；确定性事件研究（CAR/t/聚类/成本/FDR/DSR）；LLM 只做抽取并与关键词
基线比；P0 为负 → 不建 P1 管线，Hermes 保持研究/运维助手。不要做"10 事件×6 窗口"扫描。

**风险**：公开新闻/公告在 T+1 往往已定价；LLM 有数据污染/后见之明；伪造新闻/注入可能操纵
agent；LLM-as-judge 有自偏好。因此：不把新闻直接做因子/仓位；PIT、盲测、负对照、反方检索、
预测台账、独立复现；事件研究确定性计算 + 预注册。

## 6. 90 天路线（研究验证 vs 工程/运维）

| 阶段 | 时间 | 工程/运维 | 研究/证据 | 验收 |
|---|---|---|---|---|
| Phase 0 | 12-17~12-30 | small/large 归档；12-28 提醒/审批链；D-057 修复完成（D-131）；日报 Decision Brief v2 草案；规则时间线；fail-closed；锁/任务 SLA；12-29 归因脚本 | trial registry v1；DSR/PBO/20-30bp/容量草案；R2 复核；预注册 2027 前瞻 | 12-28 0 错；10/10 报告；N/DSR/PBO 初稿；规则测试 |
| Phase 1 | 12-31~01-31 | Round 2：div 预注册比较/稳健性/容量 gate；审批原子化；open-loop register；报告 v2.1 | 同池 EW 主基准/归因；随机对照 B；R2 候选 gate；P0 预注册 | 20/20 SLA；1-2 active；归因表；P0 冻结 |
| Phase 2 | 02-01~02-28 | Hermes 只读原型 + eval + 安全；35B benchmark；金标集 | P0 事件研究；金标集 200-500；基线对比；Hermes eval | P0 结论；0 未授权；无 P1 管线除非 P0 过 |
| Phase 3 | 03-01~03-16 | 一命令复现；runbook；归档/备份；测试 | 独立复现；go/no-go；账户收口（Round 3） | 90 天报告；1 active；签字 |

**Day-90 完成定义**：1 个 active 主账户 + 1 个同池 EW 基准；20/20 报告 19:30 前；0 漏调仓/静默
缺账户/未授权；日报含动作/截止/默认/下一调仓/EW 超额/1σ/出池/现金/未结；trial registry + DSR/PBO
+ 成本/容量完成；规则时间线审计完成；P0 结论；Hermes 只读原型（引用/0 下单/安全）；独立复现。

## 7. 明确不做

- 不开第 5 个账户；不为 R2 冠军（lowturn_1f Top10/60，Top10 贡献 ~88%、剔除最好 20 日 -9.08%）
  开 live；不把 1M 虚拟结果当 62k 实盘。
- 不做 481 式枚举挖矿；不用训练期最大收益选参；不在已看过的 2022-2026 OOS 上调参。
- 不在闸门之前做 LightGBM/Transformer/QLoRA/多智能体/全量新闻管线。
- 不让 LLM 进关键路径、写数字、当 judge、下单；不把新闻直接做因子。
- 不物理合并账本、不删历史/负结果；不再加仪表盘（除非直接服务 Decision Brief）。
- 不因 Hermes 而保留 4 账户/4 策略；它服务"1 主账户 + 1 基准"的决策流程。

## 8. 主要参考（节选）

- 过拟合/多重检验：Bailey & López de Prado (2014) Deflated Sharpe；Bailey et al. (2014/2017)
  PBO；Harvey, Liu & Zhu (2016) t>3；Arnott, Harvey & Markowitz (2019) Backtesting Protocol；
  White (2000) Reality Check；Benjamini & Hochberg (1995) FDR。
- 组合/成本/容量：Grinold (1989) Fundamental Law；DeMiguel et al. (2009) 1/N；
  Novy-Marx & Velikov (2016) anomaly costs；Frazzini et al. (2018) Trading Costs；
  Liu, Stambaugh & Yuan (2019) Size and Value in China；Hou, Xue & Zhang (2020) Replicating Anomalies。
- 行为/信息：Barber & Odean (2000) Trading Is Hazardous；Jones et al. (2025) Retail Trading in China；
  MacKinlay (1997) Event Studies；Tetlock (2007)。
- LLM/信息：OLIVIA (arXiv:2611.03985) 盲测衰减；NBER w35247 PIT LLM；Fake News, Real Crashes
  (arXiv:2610.26438)；TradingAgents (arXiv:2412.20138，研究框架非实盘证据)；FinBen；OWASP LLM Top 10。
- Hermes/Qwen4：[Hermes facts](https://nousresearch.com/hermes.md)、[Hermes security](https://hermesagent.com/docs/user-guide/security)、
  [Hermes MCP](https://hermesagent.com/docs/user-guide/features/mcp)、[Qwen4-35B-A3B](https://www.alibabacloud.com/help/zh/model-studio/qwen4-35b-a3b)、
  [Unsloth Qwen4](https://unsloth.ai/docs/models/qwen4)。
- 规则：上交所/深交所交易规则；2026-07-06 主板 ST 10%；证监会主板新股前 5 日无涨跌幅。

> 最后：QuantDex 已经证明"能把工程做扎实"；接下来要证明的是"能用同样的纪律接受可能没有 alpha，
> 并把系统收缩成一个诚实、可执行的决策工具"。这比再挖 481 个因子或再开一个 LLM 账户难得多，
> 也值钱得多。
