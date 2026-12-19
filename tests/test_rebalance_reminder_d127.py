"""D-127 回归：换手日提醒（排程同锚 + 账户节奏顺延 + 邮件标题/正文提醒）。

背景（2026-12-16 用户指认"在换手日期时未提醒"）：
  控制台「下一排程日」用 600519 在库首日 2015-01-05 当锚点算 `[::20]`，而流水线
  面板从 2018-01-02 起算；两套网格整体错位。真实 2026-11-30 / 2026-12-28 被算成
  2026-11-12 / 2026-12-10，12-16 之后 `next_sched` 直接为空——换手日既不显示，
  邮件标题/正文也没有任何提醒。
"""
import importlib.util
import os
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent


def _load_webapp():
    spec = importlib.util.spec_from_file_location(
        "webapp_d127", ROOT / "scripts" / "16_webapp.py")
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path.pop(0)
    return mod


def test_rebalance_timing_uses_panel_anchor_and_reminds_today():
    """真实排程网格 = 2018 起每 20 个交易日；换手日当天可识别，D-057/D-131 持有天数含成交日。"""
    webapp = _load_webapp()
    cal = pd.to_datetime(pd.read_parquet(
        webapp.STORE_DIR / "meta" / "trade_calendar.parquet", columns=["date"])["date"])

    # 旧实现（2015 锚点）在这里 next_sched 为 None 或 2026-12-10；真实下一排程日 12-28。
    t = webapp._rebalance_timing(cal, "2026-12-16", last_fill="2026-11-03", rebalance=20)
    assert str(t["latest"].date()) == "2026-12-16"
    assert t["held_days"] == 32
    assert str(t["next_sched"].date()) == "2026-12-28"
    assert str(t["next_rebalance"].date()) == "2026-12-28"
    assert t["rebalance_today"] is False
    assert t["days_to_sched"] == 8
    assert t["next_sched_skipped"] is False

    # 2026-12-28 当天：11-03 成交的账户已持有 40 日（含成交日）→ 今日就是换手日。
    t2 = webapp._rebalance_timing(cal, "2026-12-28", last_fill="2026-11-03", rebalance=20)
    assert t2["sched_today"] is True
    assert t2["rebalance_today"] is True
    assert str(t2["next_sched"].date()) == "2026-12-28"
    assert t2["days_to_rebalance"] == 0
    assert t2["held_at_next_sched"] == 40

    # D-131：12-01 成交 → 到 12-28 含成交日恰为 20 日 → 应执行，不再误顺延。
    t3 = webapp._rebalance_timing(cal, "2026-12-28", last_fill="2026-12-01", rebalance=20)
    assert t3["sched_today"] is True
    assert t3["rebalance_today"] is True
    assert t3["next_sched_skipped"] is False
    assert t3["held_at_next_sched"] == 20

    # 12-02 才成交：到 12-28 含成交日仅 19 日 < 20 → 排程日跳过（D-057 顺延仍有效）。
    t3b = webapp._rebalance_timing(cal, "2026-12-28", last_fill="2026-12-02", rebalance=20)
    assert t3b["sched_today"] is True
    assert t3b["rebalance_today"] is False
    assert t3b["next_sched_skipped"] is True
    assert t3b["held_at_next_sched"] == 19

    # 2026-11-30：11-04 成交（晚于排程信号一天）→ 含成交日 19 日，跳过，下一次 12-28。
    t4 = webapp._rebalance_timing(cal, "2026-11-30", last_fill="2026-11-04", rebalance=20)
    assert t4["sched_today"] is True
    assert t4["rebalance_today"] is False
    assert str(t4["next_rebalance"].date()) == "2026-12-28"

    # D-131：11-02 信号→11-03 成交，11-30 排程日恰为 20/20 → 应执行（旧口径只数到 19 而误顺延）。
    t4b = webapp._rebalance_timing(cal, "2026-11-30", last_fill="2026-11-03", rebalance=20)
    assert t4b["sched_today"] is True
    assert t4b["rebalance_today"] is True
    assert t4b["held_at_next_sched"] == 20

    # 小账户 10-21 成交，到 11-30 已持有 29 日（含成交日）→ 当天就是它的换手日（历史）。
    t5 = webapp._rebalance_timing(cal, "2026-11-30", last_fill="2026-10-21", rebalance=20)
    assert t5["sched_today"] is True
    assert t5["rebalance_today"] is True

    # 周末：latest 停在周五，但"今天"不是交易日——不能把周五的排程日误报成今日。
    t6 = webapp._rebalance_timing(cal, "2026-11-29", last_fill="2026-11-03", rebalance=20)
    assert str(t6["latest"].date()) == "2026-11-27"
    assert str(t6["next_sched"].date()) == "2026-11-30"
    assert t6["sched_today"] is False
    assert t6["rebalance_today"] is False


def test_daily_run_subject_and_body_remind_on_rebalance_day():
    """换手日合并邮件：标题带【调仓日】，正文顶部写清待审批账户与笔数。"""
    for p in (str(ROOT), str(ROOT / "scripts")):
        if p not in sys.path:
            sys.path.insert(0, p)

    import src.analysis.factors as factors_mod
    import src.data.universe as universe_mod
    import src.live.notifier as notifier_mod
    import src.live.pipeline as pipeline_mod
    import src.live.proclock as proclock_mod

    sent: list[tuple[str, str]] = []
    panel = pd.DataFrame({"date": [pd.Timestamp("2026-12-28")]})

    def fake_run_pipeline(**kw):
        label = kw.get("label", "large")
        reb = label == "topk"
        return {
            "new_report": True, "date": "2026-12-28",
            "report_text": f"# 影子盘日报[{label}] 2026-12-28\n## 账户\n- 总净值: 1.00",
            "nav": 1_000_000.0, "day_ret": 0.001, "cum_ret": 0.01,
            "self_check_ok": True, "rebalance_day": reb,
            "orders_submitted": 46 if reb else 0,
            "pending": 46 if reb else 0,
        }

    def fake_send(subject, body, to=None):
        sent.append((subject, body))
        return True

    orig = (pipeline_mod.run_pipeline, pipeline_mod._load_panel,
            notifier_mod.is_configured, notifier_mod.send_report,
            proclock_mod.try_lock, factors_mod.get_factor_snapshot,
            universe_mod.mainboard_symbols)
    env_old = os.environ.get("QUANTDEX_ZTPOOL")
    try:
        pipeline_mod.run_pipeline = fake_run_pipeline
        pipeline_mod._load_panel = lambda *a, **k: panel
        notifier_mod.is_configured = lambda: True
        notifier_mod.send_report = fake_send
        proclock_mod.try_lock = lambda *a, **k: object()
        factors_mod.get_factor_snapshot = lambda *a, **k: pd.DataFrame()
        universe_mod.mainboard_symbols = lambda *a, **k: ["600519"]
        os.environ["QUANTDEX_ZTPOOL"] = "0"

        spec = importlib.util.spec_from_file_location(
            "daily_run_d127", ROOT / "scripts" / "10_daily_run.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod._ledger_gap_days = lambda store: []
        argv_backup = sys.argv
        sys.argv = ["10_daily_run.py", "--skip-update", "--skip-minute", "--skip-audit"]
        try:
            mod.main()
        finally:
            sys.argv = argv_backup
    finally:
        (pipeline_mod.run_pipeline, pipeline_mod._load_panel,
         notifier_mod.is_configured, notifier_mod.send_report,
         proclock_mod.try_lock, factors_mod.get_factor_snapshot,
         universe_mod.mainboard_symbols) = orig
        if env_old is None:
            os.environ.pop("QUANTDEX_ZTPOOL", None)
        else:
            os.environ["QUANTDEX_ZTPOOL"] = env_old

    assert len(sent) == 1, f"应只发一封合并邮件，实际 {len(sent)}"
    subject, body = sent[0]
    assert subject.startswith("【调仓日】"), subject
    assert "[需审批]" in subject
    assert "2026-12-28" in subject
    assert "调仓日提醒（2026-12-28）" in body
    assert "换手账户（100万） 46 笔待审批" in body
    assert "调仓审批" in body and "不否决" in body


def test_overview_exposes_rebalance_reminder_fields():
    """总览接口带 rebalance 字段（全局提醒条的数据源，不依赖策略页）。"""
    import sqlite3

    webapp = _load_webapp()
    con = sqlite3.connect(":memory:")
    con.executescript(
        "CREATE TABLE account_snapshot (date TEXT, total_nav REAL, cash REAL, market_value REAL);"
        "INSERT INTO account_snapshot VALUES ('2026-12-16', 985420.23, 39358.23, 946062.0);"
        "CREATE TABLE trade_log (id INTEGER PRIMARY KEY, status TEXT, fill_date TEXT,"
        " amount REAL, fee REAL, stamp_duty REAL);"
        "INSERT INTO trade_log (status, fill_date, amount, fee, stamp_duty)"
        " VALUES ('filled', '2026-11-03', 10000.0, 2.5, 0.0);"
        "CREATE TABLE positions (date TEXT, symbol TEXT, shares REAL, close REAL, weight REAL);"
        "INSERT INTO positions VALUES ('2026-12-16', '600519', 100, 10.0, 1.0);"
    )
    orig_db, orig_accounts = webapp._db, dict(webapp.ACCOUNTS)
    try:
        webapp._db = lambda acc: con
        out = webapp.overview("topk")
    finally:
        webapp._db = orig_db
        webapp.ACCOUNTS.clear()
        webapp.ACCOUNTS.update(orig_accounts)
        con.close()

    rb = out.get("rebalance")
    assert rb is not None, out
    for k in ("rebalance_today", "sched_today", "next_sched", "next_rebalance",
              "days_to_sched", "days_to_rebalance", "pending"):
        assert k in rb, (k, rb)
    assert rb["pending"] == 0
    assert out["pending"] == 0
