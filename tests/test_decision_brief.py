"""D-133 Decision Brief v2：动作在前 + 同池 EW 基准 + 1σ + 出池/现金 + 未结动作。"""
import pandas as pd

from src.live.pipeline import _decision_brief, combine_reports


def _snap():
    return pd.DataFrame({
        "date": ["2026-11-02", "2026-12-17", "2026-12-18", "2026-12-28"],
        "total_nav": [1_000_000.0, 997_902.15, 998_115.15, 1_000_000.0],
        "cash": [1_000_000.0, 56_542.15, 56_542.15, 0.0],
        "market_value": [0.0, 941_360.0, 941_573.0, 1_000_000.0],
        "benchmark_nav": [4016.9179, 3992.5415, 3990.6961, 4000.0],
    })


def _positions():
    return pd.DataFrame({
        "symbol": ["600519", "688009"], "shares": [100, 4000],
        "close": [1500.0, 5.14], "weight": [0.02, 0.0206],
    })


def _call(latest="2026-12-18", *, held=34, scheduled=False, cadence=True,
          pending=None, dry_run=False, open_items=None, alert_n=0, reject_n=0,
          check_ok=True):
    snap = _snap()
    prior = snap[pd.to_datetime(snap["date"]) < pd.Timestamp(latest)]
    row = snap[pd.to_datetime(snap["date"]) == pd.Timestamp(latest)].iloc[-1]
    pend = pending if pending is not None else pd.DataFrame()
    return _decision_brief(
        pd.Timestamp(latest), label="topk", strategy="topkdrop", top_n=50,
        rebalance=20, index_code="000300", universe="mainboard",
        cash=float(row["cash"]), mv=float(row["market_value"]),
        nav_now=float(row["total_nav"]), bench_close=float(row["benchmark_nav"]),
        positions=_positions(), pending_after=pend, held_days=held,
        scheduled=scheduled, cadence_ok=cadence, bootstrap=False, dry_run=dry_run,
        day_ret=float(row["total_nav"] / prior["total_nav"].iloc[-1] - 1),
        cum_ret=float(row["total_nav"] / prior["total_nav"].iloc[0] - 1),
        snap_now=snap, check_ok=check_ok, alert_n=alert_n, reject_n=reject_n,
        open_items=open_items)


def test_brief_action_first_and_benchmarks():
    b = _call()
    md = "\n".join(b["markdown"])
    assert "## 今天做什么" in md and "**动作**：无需操作" in md
    assert "下一调仓日 2026-12-28" in md and "40/20" in md
    assert "同池等权" in md and "超额" in md and "沪深300 全收益近似" in md
    assert "日1σ" in md and "仓位" in md and "现金" in md
    assert "688009" in md and "待 2026-12-28 调仓清理" in md
    s = b["summary"]
    assert s["action"] == "无需操作" and s["next_sched"] == "2026-12-28"
    assert s["held_at_next"] == 40 and s["pending"] == 0
    assert s["out_of_pool"] and s["out_of_pool"][0]["symbol"] == "688009"
    # EW 文件存在时给出真实同池基准（缺失则为 —，不伪造）
    if s["ew_today"] is not None:
        day_ret = 998115.15 / 997902.15 - 1.0
        assert abs(s["ew_excess_today"] - (day_ret - s["ew_today"])) < 1e-12
        assert s["ew_since"] is not None


def test_brief_pending_action_and_deadline():
    pend = pd.DataFrame([{"fill_date": "2026-12-29", "symbol": "600519"},
                         {"fill_date": "2026-12-29", "symbol": "000001"}])
    b = _call(latest="2026-12-28", held=40, scheduled=True, cadence=True, pending=pend)
    md = "\n".join(b["markdown"])
    assert "审批 2 笔待成交订单" in md
    assert "2026-12-29 开盘前" in md
    assert "不否决 = 默认下一交易日开盘执行" in md
    assert b["summary"]["pending"] == 2 and b["summary"]["deadline"] == "2026-12-29 开盘前"


def test_brief_holding_skip_action():
    b = _call(latest="2026-12-28", held=19, scheduled=True, cadence=False)
    md = "\n".join(b["markdown"])
    assert "持有不足" in md and "D-057" in md
    assert "按纪律等待下一排程" in md


def test_brief_dry_run_does_not_claim_orders():
    pend = pd.DataFrame([{"fill_date": "2026-12-29", "symbol": "600519"}])
    b = _call(latest="2026-12-28", held=40, scheduled=True, cadence=True,
              pending=pend, dry_run=True)
    md = "\n".join(b["markdown"])
    assert "dry-run" in md
    assert "审批 1 笔待成交订单" not in md


def test_combine_reports_includes_action_summary():
    b = _call()
    parts = [{"title": "换手账户（100万）", "text": "# 影子盘日报[topk] 2026-12-18\n## 账户",
              "nav": 998115.15, "day_ret": 0.0002, "cum_ret": -0.0019,
              "brief": b["summary"]}]
    body = combine_reports("2026-12-18", parts)
    assert "## 今日动作" in body
    assert "无需操作" in body and "2026-12-28" in body
    assert "## 账户速览" in body


def test_brief_open_items_and_anomalies():
    items = [
        {"id": "OI-A", "title": "测试逾期事项", "due": "2026-12-18",
         "days_left": -1, "overdue": True, "status": "open"},
        {"id": "OI-B", "title": "测试三天后到期", "due": "2026-12-21",
         "days_left": 3, "overdue": False, "status": "in_progress"},
    ]
    b = _call(open_items=items, alert_n=2, reject_n=1)
    md = "\n".join(b["markdown"])
    assert "## 未结事项" in md
    assert "[逾期] OI-A 测试逾期事项" in md
    assert "[3天后] OI-B 测试三天后到期（到期 2026-12-21；in_progress）" in md
    assert "持仓预警 2 只" in md and "今日拒单 1 笔" in md
    s = b["summary"]
    assert [x["id"] for x in s["open_items"]] == ["OI-A", "OI-B"]
    assert s["alert_n"] == 2 and s["reject_n"] == 1


def test_brief_self_check_failure_action():
    pend = pd.DataFrame([{"fill_date": "2026-12-29", "symbol": "600519"}])
    b = _call(latest="2026-12-28", held=40, scheduled=True, cadence=True,
              pending=pend, check_ok=False, open_items=[])
    md = "\n".join(b["markdown"])
    assert "处理自检异常" in md and "另有 1 笔待成交需审批" in md
    assert "先核对账本，不要只看净值" in md
    assert b["summary"]["action"].startswith("处理自检异常")


def test_combine_reports_compact_email_links_to_full_report():
    """D-137：邮件默认只发 Decision Brief 摘要 + 明细链接；完整明细留在报告文件。"""
    b = _call()
    full = ("# 影子盘日报[topk] 2026-12-18\n\n## 前 10 大持仓\n"
            "| 600519 | 100 | 1500.00 | +0.00% | +0 | 2.00% |\n")
    parts = [{"title": "换手账户（100万）", "text": full,
              "nav": 998115.15, "day_ret": 0.0002136, "cum_ret": -0.0019,
              "brief": b["summary"]}]
    body = combine_reports("2026-12-18", parts)
    assert "## 今日动作" in body
    assert "### 换手账户（100万）" in body
    assert "同池等权" in body and "日1σ" in body and "出池" in body
    assert "完整持仓/成交/自检/预警明细" in body
    assert "data/store/reports/topk/2026-12-18.md" in body
    assert "## 未结事项" in body
    assert "前 10 大持仓" not in body      # 明细不进邮件正文
