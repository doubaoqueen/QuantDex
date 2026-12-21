<p align="center">
  <img src="docs/assets/logo.png" alt="QuantDex logo" width="220">
</p>

<h1 align="center">QuantDex</h1>

<p align="center">
  <strong>A 股个人量化研究与影子交易系统</strong><br>
  多源数据仓库 → 因子研究 → 组合回测（walk-forward 防过拟合）→ 影子盘自动记账 → 每日邮件日报 + 本地控制台 → 实盘对接（QMT，规划中）
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-blue.svg" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB.svg?logo=python&amp;logoColor=white" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/Platform-Windows-0078D6.svg" alt="Platform: Windows">
</p>

> 从零构建、真实运行中——下面每个数字都来自本机正在跑的流水线。

## 目录

- [项目简介](#项目简介)
- [核心特性](#核心特性)
- [界面预览](#界面预览)
- [快速开始](#快速开始)
- [项目结构](#项目结构)
- [测试](#测试)
- [文档](#文档)
- [路线图](#路线图)
- [贡献](#贡献)
- [许可证与免责声明](#许可证与免责声明)

## 项目简介

QuantDex 是一套**个人自用**的 A 股量化研究与影子交易系统（Python + Vue3，Windows 本地运行）。

从零构建、真实运行中：多源数据仓库 → 因子研究 → 组合回测（walk-forward 防过拟合）→ 影子盘自动记账 → 每日邮件日报 + 本地控制台；实盘对接（QMT）规划中——从模拟到实践，详见 [docs/blog/第六篇.md](docs/blog/第六篇.md)。每个口径为什么这么定记录在 [docs/DECISIONS.md](docs/DECISIONS.md)，当前已知边界见 [docs/DEV_README.md](docs/DEV_README.md)。

## 核心特性

- **数据仓库**：东财 / 新浪 / baostock 多源抓取，Parquet 分区存储 + 增量更新 + 数据注册表；PIT 历史指数成分（消除幸存者偏差）、复权口径分文件隔离、退市股补齐
- **因子研究**：8 类量价因子 + RankIC / ICIR / Newey-West t / IC 衰减 / 五分组分层回测（算术 + 中位数双口径）
- **回测**：单标的向量化引擎 + 多标的组合回测（T+1 开盘成交、佣金 / 滑点 / 印花税 / 过户费 / 涨跌停停牌拒单）+ walk-forward 逐年重选参防过拟合
- **影子盘**：当前启用 2 个模拟账户（换手 TopkDropout 为主 / 红利 dividend 为条件卫星，各 100 万）真实记账——快照、挂单、T+1 开盘撮合、日报，每日自动运行；大账户（corrected）与 2000 元执行验证账户已于 D-128/D-129 停用归档（历史只读）
- **自动化**：数据更新 → 流水线 → 合并日报邮件（QQ 邮箱）全自动；本地控制台（Vue3）可视化账户 / 持仓 / 待成交 / 备选池 / 日报
- **日级决策简报（D-133/D-134/D-137）**：主题直接写动作（`[无需操作]/[需审批]`，换手日 `【调仓日】`）；邮件/日报顶部先给「今天做什么 / 截止 / 默认动作 / 下一调仓」+ 同池等权/1σ/回撤/出池/未结事项（`config/open_items.json`）；合并邮件只发摘要 + 明细链接，完整持仓/成交/预警留在报告文件与控制台
- **审批安全（D-135）**：人工「全部否决」由服务端重查该账户全部 pending、事务取消并回查剩余=0，才在 UI/审计里报完成；不依赖前端列表，避免"以为全否决、实际只取消一部分"
- **信息层 / Hermes（D-130/D-140/D-144）**：QuantDex 以只读 MCP（17 工具）接入 Hermes：8 个影子盘/证据工具 + 8 个市场调查工具 + 1 个受限监控邮件工具 `quantdex_send_alert`（只能发配置的 REPORT_TO、无任意收件人/附件、30 分钟冷却/每日 12 封）。`quantdex` profile 的 SOUL 已重写为**独立 A 股市场调查员**（不是 QuantDex 客服）：证据分层、反方检验、利好真伪/量级、情景与失效条件、明确主建议；技能 `market-investigator` + `quantdex-research`；只读启用 web/memory/session_search，无 terminal/file/browser/交易权限。公告为标题级、资讯为摘要级；**不接自动交易、不进信号、不下单**

## 界面预览

**控制台总览**

![控制台总览](docs/assets/console_overview.png)

**净值与回测**

![净值与回测](docs/assets/console_nav_backtest.png)

**备选池与因子**

![备选池与因子](docs/assets/console_candidates_factors.png)

**持仓与挂单**

![持仓与挂单](docs/assets/console_positions_orders.png)

**每日运维**

![每日运维](docs/assets/console_reports_ops.png)

**量化学院**

![量化学院](docs/assets/console_school.png)

## 快速开始

### 环境要求

- Python 3.11（建议用 conda 创建独立环境 `QuantDex`）
- Windows（每日自动化依赖 Windows 任务计划；回测引擎与测试为纯 Python）
- 依赖锁定见 [requirements.txt](requirements.txt)

### 30 秒 Demo（无需抓取任何数据）

仓库自带 ~0.24 MB demo 数据包（5 只大白马 × 2 年日线，真实行情切片）：

```bash
conda create -n QuantDex python=3.11 -y && conda activate QuantDex
pip install pandas numpy pyarrow pillow          # demo 只需这 4 个
python scripts/demo_quickstart.py                # 离线 ~2 秒：质检/概览/分年度/双均线回测 + 3 张图
```

图表输出到 `demo/store/plots/`（K 线均线 / 回测净值 / 分年度收益），全程不联网、不碰真实数据仓库。

### 完整搭建（真实数据，约 20–40 分钟）

```bash
conda create -n QuantDex python=3.11 -y && conda activate QuantDex
pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple

# 数据不在仓库里（D-035：git 只携带架构），按顺序自建（均可重复运行、自动增量）：
python scripts/00_fetch_pit_constituents.py   # PIT 历史指数成分（消除幸存者偏差的地基）
python scripts/00_fetch_calendar.py           # 交易日历
python scripts/01_init_universe.py            # 标的池 / 全量证券 / 行业
python scripts/02_update_market.py            # 核心标的日线（增量）
python scripts/03_fetch_alternative.py        # 估值 / 财务 / 资金流 / 宏观

# 单标的演示
python scripts/demo_analysis.py 600519
```

### 本地控制台与每日自动化

- **本地控制台**：`python scripts/16_webapp.py` → 浏览器打开 <http://127.0.0.1:8765>（首次启动自动生成登录凭证，见 `data/store/webauth.json`）。
- **每日自动化**：右键运行 `scripts/13_setup_task.ps1` 安装 Windows 任务计划（每天 19:00，错过自动补跑）。

### 信息层 / Hermes（D-130，可选；先影子）

```bash
python scripts/71_evidence_ingest.py 2026-12-16      # 目标池公告入库（标题级）
python scripts/72_evidence_brief.py --date 2026-12-16  # Qwen4 影子简报；--no-llm 走确定性模板
python scripts/73_evidence_daily.py                 # 一键：最近收盘日入库 + 简报（影子，不发邮件）
# Hermes：已注册 quantdex MCP + quantdex-research 技能；先 hermes mcp test quantdex
# 日常只读入口：C:\Users\Administrator\.local\bin\quantdex.bat -z "..." --skills quantdex-research
```

调仓审批链演练（D-136，历史 11-30 + scratch 账本，不碰真实账本）：
`python scripts/78_rehearse_rebalance.py`

> 证据边界：目前只有公告标题/类型（非全文）；简报是影子草稿，人工复核前不得进入邮件/信号/交易。

## 项目结构

```text
QuantDex/
├── config.py            # 全局配置：数据目录、交易成本参数（QUANTDEX_STORE_DIR 可换仓）
├── src/
│   ├── data/            # 数据层：多源抓取 / Parquet 仓库 / 股票池与 PIT / 质检
│   ├── analysis/        # 指标、因子库、因子检验、表达式工厂、报告与绘图
│   ├── strategies/      # 双均线 / 多因子（现行版、红利版、topk）
│   ├── backtest/        # 单标的引擎 / 组合回测 / 指标
│   ├── risk/            # 单票上限 / 总仓 / 回撤断路器
│   ├── live/            # 影子盘账本 / 流水线 / 邮件通知 / 开盘撮合
│   ├── evidence/        # 公告证据库与信息层（D-130）
│   └── llm/             # 本地模型简报生成
├── scripts/             # 编号一键脚本（运行顺序见 scripts/README.md）
├── frontend/            # Vue3 本地控制台（dist 构建产物入库，node_modules 不入）
├── tests/               # 零依赖回归测试（run_tests.py）
├── demo/                # 离线 demo 数据包（~0.24 MB，随仓库提交）
├── docs/                # 开发者参考 / 所有者手册 / 决策日志 / 数据路线图 / blog
├── integrations/        # Hermes MCP 集成（quantdex-research 技能）
├── data/                # 本地数据仓库（不入 git）
├── .github/workflows/   # CI：push / PR 自动跑回归测试
├── requirements.txt
└── LICENSE
```

完整目录结构、数据 Schema 与 API 速查见 [docs/DEV_README.md](docs/DEV_README.md)。

## 测试

```bash
python tests/run_tests.py      # 零依赖回归测试（引擎成本/T+1 口径、组合权重、风控、账本幂等）
```

- 180+ 项零依赖断言测试（引擎成本 / T+1 口径、组合权重、风控、账本幂等、Web 端点、证据层与 MCP 等），函数名兼容 pytest（装有 pytest 也可 `python -m pytest tests/`）
- GitHub Actions 工作流：[.github/workflows/ci.yml](.github/workflows/ci.yml)（push / PR 时自动运行 `python tests/run_tests.py`）

## 文档

| 文档 | 内容 |
|---|---|
| [docs/DEV_README.md](docs/DEV_README.md) | **开发者参考**：目录结构、数据 Schema、API 速查、因子研究方法论与实测结论、已知边界 |
| [docs/PROJECT_GUIDE.md](docs/PROJECT_GUIDE.md) | **所有者手册**（门外汉视角）：概念小词典、每日操作 SOP、故障排查 |
| [docs/DECISIONS.md](docs/DECISIONS.md) | 决策日志 D-001 ~ D-130：每个口径为什么这么定（含 D-128/D-129/D-130 改造） |
| [docs/TRANSFORMATION_PLAN.md](docs/TRANSFORMATION_PLAN.md) | 2026-12 改造路线：账户收口、Decision Brief v2、证据闸门、Hermes/Evidence Proxy |
| [docs/DATA_ROADMAP.md](docs/DATA_ROADMAP.md) | 数据现状盘点与补数计划 |
| [docs/blog/](docs/blog/) | 构建手记：从零搭建 QuantDex 的系列长文（第二篇 ~ 第七篇） |
| [scripts/README.md](scripts/README.md) | 按编号的一键脚本运行顺序表 |
| [integrations/hermes/README.md](integrations/hermes/README.md) | Hermes × QuantDex 集成说明（D-130） |
| [ROADMAP.md](ROADMAP.md) | 对标与演进路线图（BigQuant 对标、LLM 层规划、开源定位） |
| [TODO.md](TODO.md) | 工程待办与执行队列 |
| [PERFORMANCE.md](PERFORMANCE.md) | 性能体检与优化记录 |
| [docs/CODE_STANDARD.md](docs/CODE_STANDARD.md) | 代码规范（ruff.toml 为唯一配置来源） |

## 路线图

当前阶段：**数据 → 因子 → 回测 → 影子盘** 的日级闭环已跑通，并在本机每日自动运行；下一步是信息层（影子草稿 → 人工复核后转正）与 QMT 实盘对接（规划中）。

- 战略对标与演进路线：[ROADMAP.md](ROADMAP.md)
- 工程执行队列：[TODO.md](TODO.md)

## 贡献

欢迎 Issue 与 PR，一起把这个学习型项目做得更扎实：

1. **提 Issue**：Bug 请附复现步骤与环境；数据口径 / 策略想法欢迎直接开帖讨论。
2. **提 PR**：Fork → 新建分支 → 保持改动聚焦，遵循 [docs/CODE_STANDARD.md](docs/CODE_STANDARD.md) 与 [ruff.toml](ruff.toml)。
3. **提交前自测**：运行 `python tests/run_tests.py`，确保回归测试全部通过。
4. **说明依据**：涉及数据口径 / 策略逻辑的改动，请在 PR 中写清依据（格式可参考 `docs/DECISIONS.md`）。

> 本项目为个人研究项目，维护精力有限，Issue / PR 不保证及时响应，但都会认真看。

## 许可证与免责声明

本项目以 [MIT 协议](LICENSE) 开源。

仅供学习与研究使用，不构成任何投资建议。作者不对使用本工具产生的任何盈亏负责。
仓库中的 demo 数据包为真实行情切片，仅作演示用途。

## 致谢

- 数据源：[akshare](https://github.com/akfamily/akshare)、[baostock](http://baostock.com)、东方财富、新浪财经
- 本地模型与 Agent 接入：Qwen4（llama.cpp）、Hermes Agent
