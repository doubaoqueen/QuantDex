"""收盘后影子信息流程（D-130）：最新已收盘交易日 → 公告入库 → Qwen4/确定性简报。

**不发送邮件、不进信号、不下单**；产物只写 data/store 影子文件与证据库。
当前不挂进 19:00 自动链（避免与邮件/流水线抢时间）；可手动、或后续单独排程。
用法：
    python scripts/73_evidence_daily.py
    python scripts/73_evidence_daily.py --date 2026-12-16 --no-llm
    python scripts/73_evidence_daily.py --skip-ingest
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from config import STORE_DIR  # noqa: E402
from src.evidence import brief, notices  # noqa: E402


def latest_closed_date(now: datetime | None = None) -> str:
    """最近一个已收盘交易日：交易日 16:00 前取上一交易日；非交易日取上一交易日。"""
    import pandas as pd
    now = now or datetime.now()
    today = pd.Timestamp(now.date())
    cal = pd.DatetimeIndex(sorted(pd.to_datetime(pd.read_parquet(
        STORE_DIR / "meta" / "trade_calendar.parquet", columns=["date"])["date"]).unique()))
    prior = cal[cal <= today]
    if today in set(cal) and now.hour < 16:
        prior = cal[cal < today]
    if not len(prior):
        return today.strftime("%Y-%m-%d")
    return prior.max().strftime("%Y-%m-%d")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="", help="缺省=最近已收盘交易日")
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--skip-ingest", action="store_true")
    args = ap.parse_args()
    date = args.date or latest_closed_date()
    lines = [f"[{datetime.now():%Y-%m-%d %H:%M:%S}] evidence daily date={date}"]
    rc = 0
    if not args.skip_ingest:
        try:
            ing = notices.ingest_date(date)
            lines.append(f"ingest: {ing}")
            print(f"[{date}] 公告入库：{ing}")
        except Exception as e:  # noqa: BLE001
            rc = 1
            lines.append(f"ingest_error: {type(e).__name__}: {e}")
            print(f"[{date}] 公告入库失败：{type(e).__name__}: {str(e)[:200]}", file=sys.stderr)
    try:
        r = brief.generate_brief(date, use_llm=not args.no_llm)
        lines.append(f"brief: model={r['model']} method={r['method']} "
                     f"docs={r['pack']['total_docs']} covered={r['pack']['covered_symbols']} "
                     f"fallback={r['fallback_error']!r}")
        print(f"[{date}] 简报：model={r['model']} method={r['method']} "
              f"docs={r['pack']['total_docs']} covered={r['pack']['covered_symbols']}")
        print(f"  md: {r['md_path']}")
    except Exception as e:  # noqa: BLE001
        rc = 1
        lines.append(f"brief_error: {type(e).__name__}: {e}")
        print(f"[{date}] 简报生成失败：{type(e).__name__}: {str(e)[:200]}", file=sys.stderr)
    try:
        log = STORE_DIR / "logs" / "evidence_run.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception:  # noqa: BLE001
        pass
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
