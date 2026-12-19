"""策略/账户注册表（D-039）：账户定义的**单一事实来源**。

此前账户信息散落 5 处硬编码（10_daily_run、webapp.ACCOUNTS、backtest 后缀映射、
candidates 分支、前端 App.vue），加一个账户要改五处、漏一处即静默出错
（外部评审报告2 P0-1 的风险类别）。现在：新增账户/策略只改本文件。

字段：label(显示名) strategy(05/06/pipeline 的策略键) capital ledger(账本文件名)
      reports(日报目录) backtest_suffix(回测产物后缀) max_positions group(前端分组)
"""
from __future__ import annotations

STRATEGIES: dict[str, dict] = {
    # D-128/D-129 分阶段瘦身（用户 2026-12-17 裁决：large 不再保留）：
    #   当前启用：topk（主账户/默认） + div（唯一正交因子，条件保留）。
    #   large：用户判定"目前毫无作用"，2026-12-17 起归档（不再作为基线/每日运行）；
    #     small：与 large 同 corrected，2026-12-16 起归档。
    #   topk：保留至 12-28 首次真实 Dropout 卖出 + 12-29 第二次归因；同时承担 688 退出。
    #   div：分红覆盖率仅 ~22%（12 --mainboard 未跑）；Round 2 以覆盖≥80%+同池对照为
    #     去留门槛，未达标则归档，最终默认 topk 单主账户。
    # 历史账本/报告保留在 data/store 供审计；不删除配置，保留可逆恢复能力。
    "large": {"label": "大账户（100万）", "strategy": "corrected",
              "capital": 1_000_000.0, "ledger": "ledger.sqlite",
              "reports": "large", "backtest_suffix": "", "max_positions": None,
              "enabled": False, "archived_at": "2026-12-17",
              "group": "现行版 · 低换手+低波+反转"},
    "small": {"label": "小账户（2000元 · 执行验证）", "strategy": "corrected",
              "capital": 2_000.0, "ledger": "ledger_2000.sqlite",
              "reports": "small", "backtest_suffix": "", "max_positions": 3,
              "enabled": False, "archived_at": "2026-12-16",
              "group": "现行版 · 低换手+低波+反转"},
    "div": {"label": "红利账户（100万）", "strategy": "dividend",
            "capital": 1_000_000.0, "ledger": "ledger_div.sqlite",
            "reports": "div", "backtest_suffix": "_div", "max_positions": None,
            "enabled": True, "group": "红利版 · +股息率"},
    "topk": {"label": "换手账户（100万）", "strategy": "topkdrop",
             "capital": 1_000_000.0, "ledger": "ledger_topk.sqlite",
             "reports": "topk", "backtest_suffix": "_tk", "max_positions": None,
             "enabled": True, "group": "TopkDropout · 换手上界"},
}


def enabled_accounts() -> dict[str, dict]:
    return {k: c for k, c in STRATEGIES.items() if c.get("enabled")}


def all_accounts() -> dict[str, dict]:
    """全部账户（含归档）；只读历史/审计用；写路径仍只认 enabled_accounts。"""
    return dict(STRATEGIES)


def archived_accounts() -> dict[str, dict]:
    return {k: c for k, c in STRATEGIES.items() if not c.get("enabled")}


def default_account() -> str:
    """默认主账户 = topk（D-129 用户裁决：large 归档，topk 为主候选）。"""
    if STRATEGIES.get("topk", {}).get("enabled"):
        return "topk"
    return next(iter(enabled_accounts()), "large")
