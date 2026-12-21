"""监控汇报邮件（D-144）——只发给已配置的 QuantDex 收件人，带冷却/每日上限。

用途：Qwen4 在 601933 盘中监控中遇到关键情况时，调用 MCP 的 quantdex_send_alert，
把简短汇报发到 `.env` 的 REPORT_TO（复用 src.live.notifier 的 SMTP 配置）。

安全约束：
- 没有 `to` 参数，收件人只能是 notifier.config()["to"]；
- 不接受附件/HTML/任意自定义头；纯文本，主题/正文限长；
- 同一 (symbol, condition) 冷却 cooldown_minutes；每日总数上限 daily_limit；
- 发送前检查 notifier.is_configured()；失败如实返回，不伪装成功；
- 状态/审计写 data/store/real_watch/alert_mail_state.json（不含凭据）。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from config import STORE_DIR

STATE_PATH = STORE_DIR / "real_watch" / "alert_mail_state.json"
DEFAULT_COOLDOWN_MIN = 30
DEFAULT_DAILY_LIMIT = 12
MAX_SUBJECT = 160
MAX_BODY = 8000


def _mask_email(addr: str) -> str:
    a = str(addr or "")
    if "@" not in a:
        return "***"
    local, dom = a.split("@", 1)
    return (local[:2] + "***@" + dom) if len(local) > 2 else ("***@" + dom)


def _load(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("last", {})
            data.setdefault("days", {})
            return data
    except Exception:  # noqa: BLE001
        pass
    return {"last": {}, "days": {}}


def _save(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _clean_subject(s: str) -> str:
    s = re.sub(r"[\r\n\t]+", " ", str(s or "")).strip()
    if not s:
        raise ValueError("subject 不能为空")
    return s[:MAX_SUBJECT]


def send_alert(subject: str, body: str, condition: str, symbol: str = "",
               *, state_path: Path | str | None = None,
               now: datetime | None = None,
               send_fn=None) -> dict[str, Any]:
    """发一封监控汇报邮件；返回 {sent, skipped, reason, ...}，不抛网络异常。"""
    from src.live import notifier

    path = Path(state_path) if state_path else STATE_PATH
    now = now or datetime.now()
    subject = _clean_subject(subject)
    body = str(body or "").strip()
    if not body:
        raise ValueError("body 不能为空")
    if len(body) > MAX_BODY:
        body = body[:MAX_BODY] + "\n…（正文过长已截断）"
    condition = re.sub(r"[^a-zA-Z0-9_\-\.]", "_", str(condition or "manual").strip())[:64] or "manual"
    symbol = re.sub(r"[^0-9A-Za-z]", "", str(symbol or ""))[:12]
    key = f"{symbol}|{condition}"
    today = now.date().isoformat()
    state = _load(path)
    # prune old state
    state["days"] = {d: n for d, n in state["days"].items()
                     if d >= (now.date() - timedelta(days=7)).isoformat()}
    day_count = int(state["days"].get(today, 0) or 0)
    if day_count >= DEFAULT_DAILY_LIMIT:
        return {"sent": False, "skipped": True, "reason": "daily_limit",
                "daily_sent": day_count, "limit": DEFAULT_DAILY_LIMIT}
    last_iso = (state["last"].get(key) or {}).get("at")
    if last_iso:
        try:
            last = datetime.fromisoformat(last_iso)
            elapsed = (now - last).total_seconds() / 60.0
            if 0 <= elapsed < DEFAULT_COOLDOWN_MIN:
                return {"sent": False, "skipped": True, "reason": "cooldown",
                        "condition": condition, "remaining_minutes":
                        round(DEFAULT_COOLDOWN_MIN - elapsed, 1)}
        except Exception:  # noqa: BLE001
            pass
    if not notifier.is_configured():
        return {"sent": False, "skipped": False, "reason": "smtp_not_configured",
                "error": "SMTP/REPORT_TO 未配置，未发送"}
    c = notifier.config()
    to = c.get("to") or ""
    # 只允许配置的收件人；send_fn 注入用于测试，生产始终走 notifier.send_report。
    fn = send_fn or notifier.send_report
    try:
        ok = bool(fn(subject, body, to=to))
    except Exception as e:  # noqa: BLE001
        return {"sent": False, "skipped": False, "reason": "send_error",
                "error": f"{type(e).__name__}: {str(e)[:200]}"}
    if not ok:
        return {"sent": False, "skipped": False, "reason": "send_failed",
                "error": "notifier.send_report 返回 False（SMTP/网络失败，详见 mail.log/控制台）"}
    state["last"][key] = {"at": now.isoformat(timespec="seconds"),
                          "subject": subject, "to": _mask_email(to)}
    state["days"][today] = day_count + 1
    _save(path, state)
    return {"sent": True, "skipped": False, "to": _mask_email(to),
            "condition": condition, "daily_sent": day_count + 1,
            "cooldown_minutes": DEFAULT_COOLDOWN_MIN,
            "note": "邮件已发；同一 condition 30 分钟内不会重复发送，每日上限 12 封。"}
