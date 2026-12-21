"""D-145 监控邮件桥：从 Hermes cron 的最终回复兜底发邮件（不依赖模型是否调用工具）。

背景：2026-12-21 601933 监控中，Hermes cron 内置的 [SILENT] 约定使 30 次盘中 run 只有
09:00 盘前计划进 Inbox；qwen4 也没有调用 quantdex_send_alert（仅 08:4x 自检发过一封）。
本脚本读取 state.db 中某个 cron job 最新一次非静默最终回复，按时间/条件兜底调用
alerts.send_alert；可配合 Hermes `cron create --no-agent --script` 在 14:52/15:08 运行。

用法（只读 state.db；发送仍走 alerts 的固定 REPORT_TO/冷却/每日上限）：
    python scripts/80_watch_mail_bridge.py --mode latest \
        --title-prefix "601933 盘中监控" --condition final_1450 \
        --subject "601933 盘中最终决策（14:50）" --symbol 601933
    python scripts/80_watch_mail_bridge.py --mode latest \
        --title-prefix "601933 收盘复盘" --condition close_1505 \
        --subject "601933 收盘复盘 2026-12-21" --symbol 601933
    python scripts/80_watch_mail_bridge.py --mode marker --title-prefix "601933 盘中监控"
    加 --dry-run 只打印不发送。

marker 模式：从最新回复中找 `[[MAIL:condition]]`（prompt V2 要求模型在触发时附加），
去掉标记后发送；用于模型忘调 quantdex_send_alert 时的第二道保险。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

from config import STORE_DIR  # noqa: E402

STATE_DB = Path(r"C:\Users\Administrator\AppData\Local\hermes\profiles\quantdex\state.db")
SENT_PATH = STORE_DIR / "real_watch" / "bridge_sent.json"
MARKER_RE = re.compile(r"\[\[MAIL:([A-Za-z0-9_\-.]+)\]\]")


def _latest_session(title_prefix: str, max_age_min: int) -> dict | None:
    con = sqlite3.connect(f"file:{STATE_DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        cutoff = (datetime.now() - timedelta(minutes=max_age_min)).timestamp()
        row = con.execute(
            "SELECT id,title,started_at,last_activity_at FROM sessions "
            "WHERE title LIKE ? AND started_at>=? ORDER BY started_at DESC LIMIT 1",
            (title_prefix + "%", cutoff)).fetchone()
        if not row:
            return None
        msgs = con.execute(
            "SELECT role,content FROM messages WHERE session_id=? ORDER BY id", (row["id"],)
        ).fetchall()
        final = ""
        for m in msgs:
            if m["role"] == "assistant" and (m["content"] or "").strip():
                final = m["content"].strip()
        return {"id": row["id"], "title": row["title"],
                "started_at": float(row["started_at"]), "content": final}
    finally:
        con.close()


def _load_sent() -> dict:
    try:
        d = json.loads(SENT_PATH.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_sent(d: dict) -> None:
    SENT_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = SENT_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(SENT_PATH)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["latest", "marker"], default="latest")
    ap.add_argument("--title-prefix", default="601933 盘中监控")
    ap.add_argument("--condition", default="")
    ap.add_argument("--subject", default="601933 监控汇报")
    ap.add_argument("--symbol", default="601933")
    ap.add_argument("--max-age-min", type=int, default=30)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    s = _latest_session(args.title_prefix, args.max_age_min)
    if not s:
        print(json.dumps({"sent": False, "reason": "no_session", "prefix": args.title_prefix},
                         ensure_ascii=False))
        return 3
    content = s["content"]
    if not content or content.strip() == "[SILENT]":
        print(json.dumps({"sent": False, "reason": "silent_or_empty", "session": s["id"]},
                         ensure_ascii=False))
        return 0
    sent = _load_sent()
    conditions: list[tuple[str, str]] = []
    if args.mode == "marker":
        for cond in MARKER_RE.findall(content):
            clean = MARKER_RE.sub("", content).strip()
            conditions.append((cond, clean))
    else:
        if not args.condition:
            raise SystemExit("--mode latest 需要 --condition")
        conditions.append((args.condition, MARKER_RE.sub("", content).strip()))
    out = []
    for cond, body in conditions:
        key = f"{s['id']}|{cond}"
        if key in sent:
            out.append({"sent": False, "reason": "bridge_already_sent", "condition": cond})
            continue
        if args.dry_run:
            out.append({"sent": False, "reason": "dry_run", "condition": cond,
                        "chars": len(body), "session": s["id"]})
            continue
        from src.research.alerts import send_alert
        r = send_alert(args.subject, body, cond, args.symbol)
        out.append({**r, "session": s["id"], "condition": cond})
        if r.get("sent"):
            sent[key] = {"at": datetime.now().isoformat(timespec="seconds"),
                         "session": s["id"], "condition": cond}
            _save_sent(sent)
    print(json.dumps({"session": s["id"], "title": s["title"], "results": out},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
