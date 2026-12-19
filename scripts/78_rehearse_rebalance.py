"""D-136 调仓审批链演练：用真实历史数据 + scratch 账本验证 D-131/D-133/D-134/D-135。

背景：12-28 晚将首次出现真实 pending（topk/div 卖出 688009 + 换仓），届时才第一次同时
触发「20 日节奏 → 待审批 → 不否决默认执行 / 全部否决 → 次日不成交」。本脚本用历史
2026-11-30 调仓日（真实网格：11-03 成交 → 11-30 恰为 20/20）在**临时账本**上完整演练，
不触碰真实账本/日报/邮件：
  A. 不否决路径：11-30 生成 pending → 12-01 开盘撮合成交；
  B. 全部否决路径：11-30 生成 pending → 服务端 all_pending 取消并回查剩余=0 → 12-01 无成交。

用法：
    python scripts/78_rehearse_rebalance.py
    python scripts/78_rehearse_rebalance.py --date 2026-12-28   # 12-28 数据到位后演练
"""
from __future__ import annotations

import argparse
import importlib.util
import shutil
import sqlite3
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from config import STORE_DIR  # noqa: E402
from src.data.storage import ParquetStore  # noqa: E402
from src.live.ledger import Ledger  # noqa: E402
from src.live.pipeline import _load_panel, run_pipeline  # noqa: E402

SRC = STORE_DIR / "sim" / "ledger_topk.sqlite"
LABEL = "rehearsal_topk"


def _webapp():
    spec = importlib.util.spec_from_file_location(
        "webapp_rehearsal", ROOT / "scripts" / "16_webapp.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_scratch(path: Path, up_to_exclusive: str) -> None:
    for suf in ("", "-wal", "-shm"):
        Path(str(path) + suf).unlink(missing_ok=True)
    shutil.copy(SRC, path)
    con = sqlite3.connect(path)
    for tbl in ("account_snapshot", "positions", "daily_ops"):
        con.execute(f"DELETE FROM {tbl} WHERE date >= ?", (up_to_exclusive,))
    con.execute("DELETE FROM trade_log WHERE fill_date >= ?", (up_to_exclusive,))
    con.commit()
    con.close()


def _cleanup(paths: list[Path], rep_dir: Path, keep: bool) -> None:
    if keep:
        return
    for p in paths:
        for suf in ("", "-wal", "-shm"):
            Path(str(p) + suf).unlink(missing_ok=True)
    if rep_dir.exists():
        for f in rep_dir.glob("*"):
            f.unlink(missing_ok=True)
        rep_dir.rmdir()
    for b in (STORE_DIR / "sim" / "backups").glob(f"ledger_{LABEL}_*.sqlite"):
        b.unlink(missing_ok=True)


def _run(db: Path, panel: pd.DataFrame, tag: str) -> dict:
    return run_pipeline(capital=1_000_000.0, push=False, db_path=db,
                        label=LABEL, strategy="topkdrop", universe="mainboard",
                        max_positions=None, _panel=panel)


def _assert(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)
    print(f"  PASS {msg}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="2026-11-30", help="调仓日（默认 2026-11-30）")
    ap.add_argument("--keep", action="store_true", help="保留临时账本/报告")
    args = ap.parse_args()
    date = pd.Timestamp(args.date)
    cal = pd.DatetimeIndex(sorted(pd.to_datetime(pd.read_parquet(
        STORE_DIR / "meta" / "trade_calendar.parquet", columns=["date"])["date"]).unique()))
    later = cal[cal > date]
    if not len(later):
        raise SystemExit(f"交易日历里没有 {date.date()} 之后的交易日")
    next_day = later[0]
    store = ParquetStore()
    panel = _load_panel(store, "000300", with_dividend=False, universe_name="mainboard")
    if panel["date"].max() < next_day:
        raise SystemExit(f"数据只到 {panel['date'].max().date()}，无法演练到 {next_day.date()}")
    p1 = panel[panel["date"] <= date]
    p2 = panel[panel["date"] <= next_day]
    print(f">> 演练调仓日 {date.date()} → 次日 {next_day.date()}；面板 {p1['date'].min().date()}~{p2['date'].max().date()}")
    paths: list[Path] = []
    rep_dir = STORE_DIR / "reports" / LABEL
    ok = False
    try:
        # ---------------- A. 不否决：默认次日开盘成交 ----------------
        print("\n== A. 不否决路径 ==")
        db_a = STORE_DIR / "sim" / "_rehearsal_noveto.sqlite"
        paths.append(db_a)
        _make_scratch(db_a, str(date.date()))
        r1 = _run(db_a, p1, "A1")
        _assert(r1["rebalance_day"] is True, "调仓日识别（D-131 持有 20/20）")
        _assert(r1["pending"] > 0 and r1["orders_submitted"] > 0,
                f"11-30 生成 pending {r1['pending']} 笔（orders={r1['orders_submitted']}）")
        _assert("**动作**：审批" in r1["report_text"],
                "日报动作=审批（D-133）")
        _assert("下一动作" in r1["report_text"], "日报含下一动作（D-133）")
        _assert("688009" in r1["report_text"], "报告含出池 688009 提示（D-133）")
        con = sqlite3.connect(f"file:{db_a}?mode=ro", uri=True)
        n_pending = con.execute("SELECT COUNT(*) FROM trade_log WHERE status='pending'").fetchone()[0]
        con.close()
        _assert(n_pending == r1["pending"], f"账本 pending={n_pending} 与日报一致")
        r2 = _run(db_a, p2, "A2")
        filled = [x for x in r2["fills"] if x["status"] == "filled"]
        _assert(len(filled) > 0 and r2["pending"] == 0,
                f"次日开盘成交 {len(filled)} 笔、pending=0（不否决默认执行）")
        _assert("**动作**：无需操作" in r2["report_text"], "次日日报动作=无需操作")

        # ---------------- B. 全部否决：服务端回查剩余=0 → 次日无成交 ----------------
        print("\n== B. 全部否决路径 ==")
        db_b = STORE_DIR / "sim" / "_rehearsal_reject.sqlite"
        paths.append(db_b)
        _make_scratch(db_b, str(date.date()))
        r3 = _run(db_b, p1, "B1")
        _assert(r3["pending"] > 0, f"11-30 生成 pending {r3['pending']} 笔")
        w = _webapp()
        orig = dict(w.ACCOUNTS)
        try:
            w.ACCOUNTS["rehearsal"] = {"db": db_b, "label": "演练", "group": "演练"}
            c = w.cancel_orders_bulk("rehearsal", all_pending=True)
        finally:
            w.ACCOUNTS.clear()
            w.ACCOUNTS.update(orig)
        _assert(c["ok"] is True and c["pending_after"] == 0,
                f"全部否决 ok=True、pending_after=0（n={c['n']}；D-135）")
        con = sqlite3.connect(f"file:{db_b}?mode=ro", uri=True)
        n_pending = con.execute("SELECT COUNT(*) FROM trade_log WHERE status='pending'").fetchone()[0]
        n_cancel = con.execute("SELECT COUNT(*) FROM trade_log WHERE status='cancelled'").fetchone()[0]
        con.close()
        _assert(n_pending == 0 and n_cancel == c["n"], f"DB：pending=0、cancelled={n_cancel}")
        r4 = _run(db_b, p2, "B2")
        filled_b = [x for x in r4["fills"] if x["status"] == "filled"]
        _assert(len(filled_b) == 0 and r4["pending"] == 0,
                "次日无成交、pending=0（全部否决生效）")
        _assert("**动作**：无需操作" in r4["report_text"], "次日日报动作=无需操作")
        ok = True
        print("\n>> 演练通过：调仓日识别 / 审批动作 / 出池提示 / 不否决成交 / 全部否决不成交")
    finally:
        _cleanup(paths, rep_dir, args.keep)
        if args.keep:
            print(f">> 已保留：{paths} / {rep_dir}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
