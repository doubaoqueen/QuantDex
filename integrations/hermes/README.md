# Hermes × QuantDex 集成（D-130）

本目录保存可复现的 Hermes 集成配置；本机已安装并验证（2026-12-17）。

## 1. 前置

- Qwen4 本地服务：`D:\qwen4`（llama.cpp，OpenAI 兼容 `http://127.0.0.1:8080/v1`，别名 `qwen4`）。
  启动：`powershell -ExecutionPolicy Bypass -File D:\qwen4\start-qwen4.ps1`；停止：
  `Stop-Process -Name llama-server`。**不是 Ollama**；无需云额度。
- Hermes Agent（Nous Research）已安装；默认 `config.yaml` 配置 `qwen4-local`。
- QuantDex Python：`D:\conda\miniconda3\envs\QuantDex\python.exe`。

## 2. 注册只读 MCP server

```powershell
$env:HERMES_HOME="$env:LOCALAPPDATA\hermes"
hermes mcp add quantdex --command "D:\conda\miniconda3\envs\QuantDex\python.exe" `
  --args "D:\MeineArbeit\QuantDex\scripts\75_quantdex_mcp.py"
```

在 `quantdex` 配置下加 `timeout: 180` 与 UTF-8 env（Windows 必须；否则 Hermes 发来的中文
query 会被 MCP server 按 GBK 解码成乱码，公告检索 0 命中）：

```yaml
mcp_servers:
  quantdex:
    command: D:\conda\miniconda3\envs\QuantDex\python.exe
    args:
      - D:\MeineArbeit\QuantDex\scripts\75_quantdex_mcp.py
    enabled: true
    timeout: 180
    env:
      PYTHONUTF8: "1"
      PYTHONIOENCODING: "utf-8"
```

自检：`hermes mcp test quantdex`（应连接成功并发现 8 个工具）。

## 3. 只读 profile（推荐给财务研究）

```powershell
hermes profile create quantdex --clone --description "QuantDex read-only research assistant"
$q = "$env:USERPROFILE\.local\bin\quantdex.bat"
& $q tools disable web browser terminal file code_execution vision image_gen tts memory `
  session_search delegation cronjob computer_use connections mobile_device
& $q tools list   # 应只剩 quantdex MCP + skills/todo/clarify
```

安装技能：把 `integrations/hermes/quantdex-research/SKILL.md` 复制到
`%LOCALAPPDATA%\hermes\skills\quantdex-research\SKILL.md`（或从默认 profile clone；本机已装）。

用法：`& "$env:USERPROFILE\.local\bin\quantdex.bat" -z "查一下当前账户状态" --skills quantdex-research`
（wrapper 未加入 PATH，需全路径或自行加入）。

## 4. 边界（必须遵守）

- MCP 只读 8 工具：`quantdex_status` / `quantdex_portfolio` / `quantdex_candidates` /
  `quantdex_strategy_outlook` / `quantdex_report` / `quantdex_search_announcements` /
  `quantdex_brief` / `quantdex_market_regime`；无挂单/改账本/发邮件/改配置工具。
- 公告证据目前是**东方财富公告索引的标题/类型级**，不是巨潮原文、没有全文；`available_at`
  保守取公告日 23:59。引用给 `id` + `url`；不得把标题当全文结论。
- 简报是影子草稿 (`data/store/briefs/`)：不自动进邮件、不进信号、不下单；人工复核前不得
  作为交易依据。LLM 只组织叙述；引用/数字/禁语校验不过自动回退确定性模板。
- 默认 Hermes profile 仍有 full toolset + `approvals.mode: off`；**不要用默认 profile 做
  财务研究**。只读 profile 也未接券商/邮件；不给 `.env`/账本/SMTP。
- Qwen4 输出不构成投资建议；8 周/90 天不能裁决 alpha。

## 5. 每日影子流程（后续可定时；当前手动）

```powershell
python scripts/73_evidence_daily.py                    # 最近已收盘日 → 入库 → Qwen4 影子简报
# 或分步：71_evidence_ingest.py 2026-12-16 + 72_evidence_brief.py --date 2026-12-16
```

然后 Hermes 可查：`quantdex_brief(date="2026-12-16")` / `quantdex_search_announcements(...)`。
