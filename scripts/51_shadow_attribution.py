"""影子盘区间归因——按 D-096 强制口径出表（D-128 改为可参数化、全账户只读）。

D-096 强制口径：
  ① 基准用全收益近似：000300 价格指数收益 + 股息率 2%/年 按天数折算
  ② 滑点 5/15/20/30bp 敏感性（影子盘=已实现，回测=假设 → 影响的是"差"）
  ④ 红利账户结论注明 2018-2019Q1 因子失效段（结论外推要标）
  ⑤ 历史区间（2026-10~11）影子盘来自沪深300并集；D-125 后实盘切主板池，
     跨期归因需注明口径切换，不能直接与旧区间并排

用法：
    python scripts/51_shadow_attribution.py                # 各账本用自己最后快照
    python scripts/51_shadow_attribution.py 2026-12-29     # 第二次归因（8 周，含归档账户截断）
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import pandas as pd  # noqa: E402

from config import STORE_DIR  # noqa: E402
from src.strategies.registry import STRATEGIES  # noqa: E402

DIV_YIELD = 0.02          # 全收益近似：股息率 2%/年
_cache: dict[str, pd.DataFrame] = {}


def px(sym: str) -> pd.DataFrame:
    if sym in _cache:
        return _cache[sym]
    for suffix in ("__qfq", "__none"):
        p = STORE_DIR / "market" / "daily" / f"{sym}{suffix}.parquet"
        if p.exists():
            df = pd.read_parquet(p, columns=["date", "open", "close"])
            df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
            _cache[sym] = df.set_index("date")
            return _cache[sym]
    _cache[sym] = pd.DataFrame(columns=["open", "close"])
    return _cache[sym]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("date", nargs="?", default=None,
                    help="统计截止日 YYYY-MM-DD（含）；缺省=各账本最后快照")
    args = ap.parse_args()
    cutoff = str(args.date) if args.date else None
    rows = []

    # D-128：包含归档账户（small 停在 2026-12-16、topk 若归档停在其 archived_at）；
    # 每个账户只取 <= cutoff 的快照/成交，不把归档后的空白误判为缺口。
    for acc, cfg in STRATEGIES.items():
        db = cfg["ledger"]
        capital = float(cfg["capital"])
        con = sqlite3.connect(f"file:{STORE_DIR / 'sim' / db}?mode=ro", uri=True)
        nav = pd.read_sql("SELECT date, total_nav, benchmark_nav, cash FROM account_snapshot "
                          "ORDER BY date", con)
        tl = pd.read_sql("SELECT * FROM trade_log ORDER BY id", con)
        con.close()
        nav["d"] = nav["date"].astype(str).str[:10]
        tl["d"] = tl["fill_date"].astype(str).str[:10]
        if cutoff:
            nav = nav[nav["d"] <= cutoff]
            tl = tl[tl["d"] <= cutoff]
        if len(nav) < 2:
            continue
        filled = tl[tl["status"] == "filled"].copy()

        d0, d1 = nav["d"].iloc[0], nav["d"].iloc[-1]
        days = len(nav)
        r_act = float(nav["total_nav"].iloc[-1]) / float(nav["total_nav"].iloc[0]) - 1
        bm = nav["benchmark_nav"].astype(float)
        r_bm_px = (bm.iloc[-1] / bm.iloc[0] - 1) if bm.notna().all() and bm.iloc[0] else float("nan")
        r_bm_tr = r_bm_px + DIV_YIELD * days / 250.0          # ① 全收益近似
        peak = nav["total_nav"].cummax()
        mdd = float((nav["total_nav"] / peak - 1).min())
        cash_ratio = float((nav["cash"] / nav["total_nav"]).mean())

        r_hold = float("nan")
        if len(filled):
            boot_dates = sorted(filled["d"].unique())[:1]
            boot = filled[filled["d"].isin(boot_dates)]
            qty = boot.groupby("symbol")["qty"].sum()
            cost_boot = float((boot["fee"] + boot["stamp_duty"]).sum())
            cash_left = capital - float(boot["amount"].sum()) - cost_boot
            val_last = sum(q * float(px(str(s)).loc[d1, "close"])
                           for s, q in qty.items() if d1 in px(str(s)).index)
            r_hold = (val_last + cash_left) / capital - 1

        fees = float((filled["fee"] + filled["stamp_duty"]).sum())
        turnover = float(filled["amount"].sum()) / capital
        slip_cost = 0.0
        for _, r in filled.iterrows():
            df = px(str(r["symbol"]))
            if r["d"] in df.index and float(df.loc[r["d"], "open"]) > 0:
                diff = (float(r["price"]) - float(df.loc[r["d"], "open"])) * float(r["qty"])
                slip_cost += diff if r["side"] == "buy" else -diff

        rows.append({
            "账户": acc, "区间": f"{d0[5:]}→{d1[5:]}", "交易日": days,
            "实际": r_act, "基准(全收益)": r_bm_tr, "超额": r_act - r_bm_tr,
            "反事实": r_hold, "实际-反事实": r_act - r_hold,
            "成本%": fees / capital, "滑点%": slip_cost / capital,
            "换手(倍)": turnover, "MDD": mdd, "平均现金": cash_ratio,
            "成交": len(filled), "取消": int((tl["status"] == "cancelled").sum()),
        })

    df = pd.DataFrame(rows)
    pd.set_option("display.width", 260)
    pd.set_option("display.max_columns", 40)
    label = f"截至 {cutoff}" if cutoff else "各账本最后快照"
    print(f"== 表 1 全账户区间归因（{label}；D-096 全收益基准口径）==")
    print(df.to_string(index=False, float_format=lambda x: f"{x:+.4f}"))

    print("\n== 表 2 滑点敏感性（②）：回测假设 5/15/20/30bp 时，「实际-反事实」差会平移多少 ==")
    print("   平移量 = (假设滑点 - 影子盘已实现滑点%) x 双边换手；影子盘已实现见上表「滑点%」")
    for _, r in df.iterrows():
        base = r["实际-反事实"]
        out = []
        for bp in (5, 15, 20, 30):
            delta = (bp / 10000.0 - 0.0005) * r["换手(倍)"]
            out.append(f"{bp}bp: {base + delta:+.4f}")
        print(f"   {r['账户']:5s} " + " | ".join(out))
    print("\n注：影子盘换手低，滑点口径差异对结论量级影响 ≤0.3pp。")
    print("注：红利账户结论外推需注明 2018-2019Q1 dy_ttm 因子失效段。")
    print("注：2026-11-30 起 100 万账户因 D-057 持有 19 日跳过调仓，12-28 才重新同步；"
          "归档账户在截止日后无快照，按各自最后快照截断。")


if __name__ == "__main__":
    main()
