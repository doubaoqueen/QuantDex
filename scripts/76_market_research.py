"""市场调查 CLI（D-140）：只读公开数据，供人工/定时任务预取与核对。

用法：
    python scripts/76_market_research.py quote 601825,000001
    python scripts/76_market_research.py intraday 601825
    python scripts/76_market_research.py daily 601825
    python scripts/76_market_research.py news 601825
    python scripts/76_market_research.py notices 601825
    python scripts/76_market_research.py financials 601825
    python scripts/76_market_research.py fundflow 601825
    python scripts/76_market_research.py dossier 601825
    python scripts/76_market_research.py overview

输出 UTF-8 JSON（便于管道/留档）；不写入 QuantDex 账本，不下单，不构成投资建议。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

from src.research import market  # noqa: E402


def main() -> int:
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return 2
    cmd = args[0].lower()
    rest = args[1:]
    sym = rest[0] if rest else ""
    if cmd == "quote":
        out = market.quote(rest[0] if rest else "")
    elif cmd == "intraday":
        out = market.intraday(sym)
    elif cmd == "daily":
        out = market.daily(sym)
    elif cmd == "news":
        out = market.news(sym, limit=int(rest[1]) if len(rest) > 1 else 10)
    elif cmd == "notices":
        out = market.notices(sym, limit=int(rest[1]) if len(rest) > 1 else 20)
    elif cmd == "financials":
        out = market.financials(sym)
    elif cmd == "fundflow":
        out = market.fund_flow(sym)
    elif cmd == "company":
        out = market.company_info(sym)
    elif cmd == "dossier":
        out = market.stock_dossier(sym)
    elif cmd == "overview":
        out = market.market_overview()
    else:
        print(f"未知命令：{cmd}\n{__doc__}")
        return 2
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
