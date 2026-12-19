"""公告证据入库（D-130，MVP：东方财富公告索引，标题级）。

默认只保留"启用账户持仓 + 各策略候选 Top50 + 手工观察池"；--all 存全市场当日公告。
用法：
    python scripts/71_evidence_ingest.py 2026-12-16
    python scripts/71_evidence_ingest.py --date 2026-12-16 --all
    python scripts/71_evidence_ingest.py 2026-12-16 --symbols 600519,000858
"""
from __future__ import annotations

import argparse
import sys
from datetime import date as _date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.evidence import notices, store  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("dates", nargs="*", help="YYYY-MM-DD（默认今天）")
    ap.add_argument("--date", action="append", default=[], help="可重复指定日期")
    ap.add_argument("--all", action="store_true", help="存全部公告（默认仅目标池）")
    ap.add_argument("--symbols", default="", help="逗号分隔代码；给出则替代目标池")
    ap.add_argument("--store", default="", help="证据库路径（默认 data/store/evidence/evidence.sqlite）")
    args = ap.parse_args()
    dates = list(args.dates) + list(args.date)
    if not dates:
        dates = [_date.today().strftime("%Y-%m-%d")]
    syms = [s.strip() for s in args.symbols.split(",") if s.strip()] or None
    target_only = not args.all
    if syms:
        target_only = True
    store_path = args.store or None
    rc = 0
    for d in dates:
        try:
            r = notices.ingest_date(d, target_only=target_only, symbols=syms,
                                    store_path=store_path)
            print(f"[{r['date']}] 抓取 {r['fetched']} 条；目标池 {r['target_symbols']} 只；"
                  f"保留 {r['kept']} 条（覆盖 {r['covered_symbols']} 只）；写库 {r['written']}")
        except Exception as e:  # noqa: BLE001
            rc = 1
            print(f"[{d}] 入库失败：{type(e).__name__}: {str(e)[:200]}", file=sys.stderr)
    print("证据库状态:", store.stats(path=store_path))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
