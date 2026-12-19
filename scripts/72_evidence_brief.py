"""生成影子信息简报（D-130）：公告标题级证据 + 可选 Qwen4 叙述 + 引用校验。

不发送邮件、不进信号、不下单。产物：
    data/store/briefs/YYYY-MM-DD.{md,json}
用法：
    python scripts/72_evidence_brief.py --date 2026-12-16
    python scripts/72_evidence_brief.py --date 2026-12-16 --ingest --no-llm
"""
from __future__ import annotations

import argparse
import sys
from datetime import date as _date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.evidence import brief, notices, store  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=_date.today().strftime("%Y-%m-%d"))
    ap.add_argument("--symbols", default="", help="逗号分隔代码；缺省用目标池")
    ap.add_argument("--limit", type=int, default=12)
    ap.add_argument("--no-llm", action="store_true", help="只用确定性模板（不调用 qwen4）")
    ap.add_argument("--ingest", action="store_true", help="先抓取当日公告入库")
    ap.add_argument("--all", action="store_true", help="--ingest 时存全市场公告")
    ap.add_argument("--store", default="")
    ap.add_argument("--out-dir", default="")
    args = ap.parse_args()
    syms = [s.strip() for s in args.symbols.split(",") if s.strip()] or None
    store_path = args.store or None
    if args.ingest:
        try:
            r = notices.ingest_date(args.date, target_only=not args.all, symbols=syms,
                                    store_path=store_path)
            print(f"公告入库：{r}")
        except Exception as e:  # noqa: BLE001
            print(f"公告入库失败：{type(e).__name__}: {str(e)[:200]}", file=sys.stderr)
            return 1
    r = brief.generate_brief(args.date, use_llm=not args.no_llm, symbols=syms,
                             limit=args.limit, store_path=store_path,
                             out_dir=args.out_dir or None)
    print(f"model={r['model']} method={r['method']} "
          f"docs={r['pack']['total_docs']} covered={r['pack']['covered_symbols']}")
    if r.get("fallback_error"):
        print(f"LLM 回退原因：{r['fallback_error']}")
    print(f"md: {r['md_path']}\njson: {r['json_path']}")
    print("\n" + r["markdown"])
    print("\n证据库:", store.stats(path=store_path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
