"""价格完整性检测器（D-041 的证据仪器）。

原理：除权日当天，真实市场涨跌幅（pct_chg，交易所口径）与存储价格的
close-to-close 变化应当一致；两者之差 = 复权断裂（假跳空）。
|断裂| > 1% 记一处。用分红除权表作为外部基准（内部自洽检查看不见它）。

用法：python scripts/25_check_price_integrity.py [--symbol 600519]
"""
import sys
from pathlib import Path

import _bootstrap  # noqa: F401
import pandas as pd

from config import STORE_DIR

TOL = 0.01
# D-139：001914 在 2019-06-06 的 baostock qfq 上游锚点异常（2019 训练段、非 2026 窗口）。
# 2026-12-19 复核：存储 qfq 10.80→9.098659（-15.75%）、pct_chg -5.14%；同日东财
# raw 10.80→9.96（-7.78%）、东财 qfq 9.38→8.84（-5.76%）。上游 qfq 在除权日跳变，
# 重抓无法修复；登记为已知例外，只允许精确 (symbol,date)，其它断裂仍退出码 1。
KNOWN_BREAKS = {
    ("001914", "2019-06-06"): "baostock qfq 上游除权锚点异常（对照东财 qfq -5.76%/raw -7.78%）",
}


def check_symbol(sym: str, kline_path: Path, div_path: Path) -> list[str]:
    k = pd.read_parquet(kline_path)
    k["date"] = pd.to_datetime(k["date"])
    k = k.sort_values("date").reset_index(drop=True)
    dv = pd.read_parquet(div_path)
    ex = pd.to_datetime(dv["dividOperateDate"], errors="coerce").dropna()
    cash = pd.to_numeric(dv["dividCashPsBeforeTax"], errors="coerce")
    events = set(ex[cash > 0].dt.date)
    if not events:
        return []
    breaks: list[str] = []
    for i in range(1, len(k)):
        if k["date"].iloc[i].date() not in events:
            continue
        real = pd.to_numeric(k["pct_chg"].iloc[i], errors="coerce") / 100.0
        if pd.isna(real) or pd.isna(k["close"].iloc[i - 1]) or k["close"].iloc[i - 1] <= 0:
            continue
        stored = k["close"].iloc[i] / k["close"].iloc[i - 1] - 1.0
        if abs(stored - real) > TOL:
            breaks.append(str(k["date"].iloc[i].date()))
    return breaks


def main() -> None:
    only = None
    for a in sys.argv[1:]:
        if a.startswith("--symbol"):
            only = sys.argv[sys.argv.index(a) + 1]
    base = STORE_DIR / "financials" / "baostock"
    total = syms = 0
    worst = []
    known_hits: list[tuple[str, str, str]] = []
    for dv in sorted(base.glob("*__dividend.parquet")):
        sym = dv.stem.split("__")[0]
        if only and sym != only:
            continue
        kl = STORE_DIR / "market" / "daily" / f"{sym}__qfq.parquet"
        if not kl.exists():
            continue
        dates = check_symbol(sym, kl, dv)
        known = [d for d in dates if (sym, d) in KNOWN_BREAKS]
        new = [d for d in dates if (sym, d) not in KNOWN_BREAKS]
        for d in known:
            known_hits.append((sym, d, KNOWN_BREAKS[(sym, d)]))
        n = len(new)
        syms += 1
        if n:
            total += n
            worst.append((n, sym))
    worst.sort(reverse=True)
    print(f"检测 {syms} 只（有分红记录且有行情）")
    print(f"复权断裂总数（|假跳空|>1% 的除权日）: {total}")
    for n, sym in worst[:10]:
        print(f"  {sym}: {n} 处")
    if known_hits:
        print(f"已知例外 {len(known_hits)} 处（已登记，不计入失败）：")
        for sym, d, why in known_hits:
            print(f"  {sym} {d}: {why}")
    # D-059：入调度后用退出码说话（0 干净 / 1 有断裂）——调度器据此告警
    sys.exit(1 if total else 0)


if __name__ == "__main__":
    main()
