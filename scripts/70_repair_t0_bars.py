"""第 70 步：2026-12-09 污染 K 线隔离 + 影子盘账本重估（事故修复）。

事故（2026-12-10 发现）：2026-12-09 有 7 只主板标的的日线被写成**别的标的的行**
（601877 拿到 601872 的行、601878 拿到 601869 的行……），其中 601878 从 8.30 跳到
251.90（+2934%），把 large / topk 影子账户净值抬高约 70%/55%，div 也被 601881 的
+78% 污染。当日 000905 在分区里同时出现指数与个股两行，属分区口径重复，不是价格错。

修复原则：**不臆造价格**。这些 bar 无法证实真值（分钟线只到 12-08、baostock 被限流），
因此：隔离 → 从按日分区与股票缓存中删除该日该票（末日回落到 12-08，下次成功抓取
按增量自动补回）→ 影子盘账本按"最后可得收盘价"重估当日净值。原始行完整留档。

写：market/daily_by_date/2026-12-09、market/daily/<7 只>__qfq、
sim/ledger*.sqlite 的 2026-12-09 快照与持仓。其余不动。

用法：
    python scripts/70_repair_t0_bars.py            # 只诊断，不写
    python scripts/70_repair_t0_bars.py --apply    # 执行修复
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys

import pandas as pd

import _bootstrap  # noqa: F401
from config import STORE_DIR
from src.analysis.mainboard_tournament import ensure_new_paths
from src.data.partitions import PART_DIR
from src.data.storage import ParquetStore

DAY = pd.Timestamp("2026-12-09")
PREV = "2026-12-08"
JUMP = 0.25                      # 主板单日 ±10%，>25% 一律视为可疑
RUN_ID = "t0_bar_repair_20261210"
ACCOUNTS = ("ledger.sqlite", "ledger_topk.sqlite", "ledger_div.sqlite", "ledger_2000.sqlite")


def _adj_dates(store, sym) -> list:
    try:
        af = store.read("fin_bs", f"{sym}__adjfactor", columns=["dividOperateDate"])
    except Exception:  # noqa: BLE001
        return []
    return pd.to_datetime(af["dividOperateDate"], errors="coerce").dropna().sort_values().tolist()


def find_suspects(store) -> pd.DataFrame:
    """从按日分区对比 12-08/12-09：qfq 口径下收盘跳变 > JUMP。"""
    cur = pd.read_parquet(PART_DIR / f"{DAY.date()}.parquet")
    prev = pd.read_parquet(PART_DIR / f"{PREV}.parquet")
    for d in (cur, prev):
        d["date"] = pd.to_datetime(d["date"])
        d["symbol"] = d["symbol"].astype(str).str.zfill(6)
    cur = cur[cur["adjust"] == "qfq"]
    prev = prev[prev["adjust"] == "qfq"]
    m = prev[["symbol", "close"]].rename(columns={"close": "prev_close"}).merge(
        cur[["symbol", "close"]], on="symbol", how="inner")
    m["ratio"] = m["close"] / m["prev_close"].replace(0, pd.NA)
    m = m[m["ratio"].notna() & ((m["ratio"] > 1 + JUMP) | (m["ratio"] < 1 / (1 + JUMP)))]
    rows = []
    for r in m.itertuples(index=False):
        adj = _adj_dates(store, r.symbol)
        recent = [x for x in adj if x <= DAY]
        explained = bool(recent and (DAY - pd.Timedelta(days=5)) <= recent[-1])
        rows.append({"symbol": r.symbol, "prev_close": float(r.prev_close),
                     "close": float(r.close), "ratio": float(r.ratio),
                     "explained_by_dividend": explained})
    return pd.DataFrame(rows)


def main() -> None:
    apply = "--apply" in sys.argv
    out_dir = STORE_DIR / "research_results" / RUN_ID
    report_path = STORE_DIR / "reports" / f"{RUN_ID}.md"
    if apply:
        ensure_new_paths(out_dir, report_path)

    store = ParquetStore()
    sus = find_suspects(store)
    sus = sus[~sus["explained_by_dividend"]].sort_values("ratio", ascending=False)
    print(f">> {DAY.date()} 可疑 K 线：{len(sus)} 只", flush=True)
    if len(sus):
        print(sus.to_string(index=False), flush=True)

    syms = sus["symbol"].tolist()
    part_path = PART_DIR / f"{DAY.date()}.parquet"
    part = pd.read_parquet(part_path)
    part["date"] = pd.to_datetime(part["date"])
    part["symbol"] = part["symbol"].astype(str).str.zfill(6)
    qdf = part[(part["symbol"].isin(syms)) & (part["adjust"] == "qfq")].copy()

    if not apply:
        print(f">> 诊断模式：将隔离 {len(qdf)} 行；未写盘（加 --apply 执行）", flush=True)
        return
    if len(sus) == 0:
        print(">> 无可疑 K 线，退出", flush=True)
        return

    out_dir.mkdir(parents=True, exist_ok=False)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    qdf.to_parquet(out_dir / "quarantined_bars.parquet", index=False)

    # 1) 权威分区：删掉这些标的当日的 qfq 行
    kept = part[~((part["symbol"].isin(syms)) & (part["adjust"] == "qfq"))]
    tmp = part_path.with_suffix(".parquet.tmp")
    kept.to_parquet(tmp, index=False, compression="snappy")
    os.replace(tmp, part_path)
    print(f"   分区 {DAY.date()}：{len(part)} -> {len(kept)} 行", flush=True)

    # 2) 派生缓存：从各标的文件删掉该日
    for sym in syms:
        name = f"{sym}__qfq"
        d = store.read("daily", name)
        d["date"] = pd.to_datetime(d["date"])
        kept_sym = d[d["date"] != DAY].reset_index(drop=True)
        store.write_atomic(kept_sym, "daily", name, source="t0-repair",
                           date_col="date", adjust="qfq")
        print(f"   {sym}: 删除 1 行，剩 {len(kept_sym)} 行，末日 "
              f"{kept_sym['date'].max().date()}", flush=True)

    # 3) 影子盘账本重估
    ledgers = []
    for db in ACCOUNTS:
        path = STORE_DIR / "sim" / db
        if not path.exists():
            continue
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        pos = pd.read_sql("SELECT * FROM positions WHERE date=?", con,
                          params=[str(DAY.date())])
        snap = pd.read_sql("SELECT * FROM account_snapshot WHERE date=?", con,
                           params=[str(DAY.date())])
        con.close()
        if pos.empty or snap.empty:
            continue
        hit = pos[pos["symbol"].isin(syms)]
        if hit.empty:
            continue
        last = {}
        for sym in pos["symbol"]:
            try:
                d = store.read("daily", f"{sym}__qfq", columns=["date", "close"])
            except Exception:  # noqa: BLE001  无行情文件的持仓沿用原收盘
                continue
            d["date"] = pd.to_datetime(d["date"])
            d = d[d["date"] <= DAY].dropna(subset=["close"]).sort_values("date")
            if len(d):
                last[sym] = float(d["close"].iloc[-1])
        pos["close"] = pos["symbol"].map(last).fillna(pos["close"]).astype(float)
        mv = float((pos["shares"] * pos["close"]).sum())
        cash = float(snap["cash"].iloc[0])
        nav = cash + mv
        pos["weight"] = pos["shares"] * pos["close"] / nav
        old_nav = float(snap["total_nav"].iloc[0])
        ledgers.append({"db": db, "old_nav": old_nav, "new_nav": nav,
                        "old_mv": float(snap["market_value"].iloc[0]), "new_mv": mv,
                        "affected": hit["symbol"].tolist()})
        backup = path.with_name(path.stem + f"_pre_t0repair{path.suffix}")
        if not backup.exists():
            shutil.copy2(path, backup)
        con = sqlite3.connect(path)
        try:
            con.executemany(
                "UPDATE positions SET close=?, weight=? WHERE date=? AND symbol=?",
                [(float(r.close), float(r.weight), str(DAY.date()), str(r.symbol))
                 for r in pos.itertuples(index=False)])
            con.execute("UPDATE account_snapshot SET market_value=?, total_nav=? "
                        "WHERE date=?", (mv, nav, str(DAY.date())))
            con.commit()
        finally:
            con.close()
        print(f"   {db}: NAV {old_nav:,.0f} -> {nav:,.0f}"
              f"（受影响 {hit['symbol'].tolist()}）", flush=True)

    audit = {
        "generated": pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S"),
        "day": str(DAY.date()), "mode": "delete+restate",
        "quarantined_symbols": syms,
        "quarantined_rows": qdf.to_dict("records"),
        "ledgers": ledgers,
        "note": "污染 bar 无法证实真值，故删除而不臆造；下次成功抓取会按增量自动补回该日。",
    }
    (out_dir / "repair_audit.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    lines = [f"# T0 修复：{DAY.date()} 污染 K 线隔离与账本重估", ""]
    lines += [f"- 隔离并删除 {len(sus)} 只标的的当日 K 线：{', '.join(syms)}", ""]
    lines += ["| 代码 | 前收 | 被写入的收盘 | 倍数 |", "|---|---:|---:|---:|"]
    for r in sus.itertuples(index=False):
        lines.append(f"| {r.symbol} | {r.prev_close:.2f} | {r.close:.2f} | {r.ratio:.1f}× |")
    lines += ["", "## 账本重估（按最后可得收盘价）", "",
              "| 账本 | 修复前净值 | 修复后净值 |", "|---|---:|---:|"]
    for item in ledgers:
        lines.append(f"| {item['db']} | {item['old_nav']:,.0f} | {item['new_nav']:,.0f} |")
    lines += ["", "> 污染行已留档 `quarantined_bars.parquet`；本次不臆造价格。", ""]
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f">> wrote {out_dir} and {report_path}", flush=True)


if __name__ == "__main__":
    main()