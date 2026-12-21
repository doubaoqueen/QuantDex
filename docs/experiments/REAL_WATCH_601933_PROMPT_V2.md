# 601933 监控 Prompt V2（D-145 修复；下一轮用）

相对 V1 的硬修复（V1 的 30 次 cron 全部执行，但 29 次以 `[SILENT]` 被 Suppress：
Hermes cron 自带 `[SILENT]` 约定 + V1 的"无触发保持沉默"被当作 Inbox 静默指令）。

## 必加规则（放在 prompt 顶部）

```text
【最重要：禁止 [SILENT]】Hermes cron 的系统说明允许用 [SILENT] 抑制投递；本任务明确禁止：
- 任何盘中 run（09:30–11:30、13:00–14:50）都必须给短 Inbox 状态：
  "【时间/数据】【状态】无新触发，维持<主建议>；下一触发 X"；
- 不得输出 [SILENT]，也不得在正文末尾附 [SILENT]；
- 只有 09:00–09:19 / 11:31–12:59 的跳过轮，输出普通文本"非交易时段，跳过"（同样不用 [SILENT]）；
- 历史里若出现"无触发则保持沉默"，以本规则为准：沉默只指不发邮件，不是不发 Inbox。
```

## 状态与邮件分工

- **每个交易时段 run**：写 Inbox（即使无触发）。
- **邮件**：仍按 V1 触发（卖出/跌破 2.60、跌破 2.85 放量、急跌≥3%、放量异动、重大新公告）；
  14:50 最终决策、15:05 收盘复盘必须发。
- 触发邮件时：先调 `quantdex_send_alert`；同时在最终回复末尾单独一行附机器标记
  `[[MAIL:condition]]`（如 `[[MAIL:break_260]]`），供桥接脚本在模型忘调工具时兜底。
- 不写"不构成投资建议/仅供参考"等结尾；只给一个主建议；一手全留或全卖。

## 交付兜底（D-145）

- `scripts/80_watch_mail_bridge.py` 可读取 state.db 最新一次非静默回复并调用
  `alerts.send_alert`（固定 REPORT_TO/冷却/上限）；`--dry-run` 已验证 15:05 复盘可读。
- 下一轮除 Hermes 主 job 外，另建 no-agent 桥接 job：
  - 14:52 `--mode latest --title-prefix "601933 盘中监控" --condition final_1450 --max-age-min 20`
  - 15:08 `--mode latest --title-prefix "601933 收盘复盘" --condition close_1505 --max-age-min 20`
  - 可选每 10 分钟 `--mode marker` 兜底模型标了 `[[MAIL:...]]` 却忘调工具的情况。
- 下一轮 09:35 / 10:00 必须人工/脚本核对：Inbox 是否收到 09:20 与 09:30 两条；
  14:55 核对 14:50 最终邮件，15:10 核对复盘邮件。**不再只做创建后的 selftest 就放手**。
