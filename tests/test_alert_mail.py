"""D-144 监控汇报邮件：固定收件人、冷却、每日上限、失败不伪装。"""
from __future__ import annotations

import importlib.util
import shutil
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from src.live import notifier
from src.research import alerts

ROOT = Path(__file__).resolve().parent.parent


def test_alert_sends_to_configured_only_and_cooldown():
    tmp_path = Path(tempfile.mkdtemp(prefix="qd_alert_"))
    sent = []
    orig_cfg, orig_ok = notifier.config, notifier.is_configured
    notifier.config = lambda: {"to": "user@example.com", "user": "bot@example.com"}
    notifier.is_configured = lambda: True
    state = tmp_path / "state.json"
    try:
        def fn(s, b, to=None):
            sent.append((s, b, to))
            return True

        now = datetime(2026, 12, 21, 10, 0, 0)
        r1 = alerts.send_alert("跌破了", "正文", "break_260", "601933",
                               state_path=state, now=now, send_fn=fn)
        assert r1["sent"] is True and r1["to"] == "us***@example.com"
        assert sent == [("跌破了", "正文", "user@example.com")]
        r2 = alerts.send_alert("又跌破", "正文2", "break_260", "601933",
                               state_path=state, now=now + timedelta(minutes=5), send_fn=fn)
        assert r2["sent"] is False and r2["skipped"] is True and r2["reason"] == "cooldown"
        assert len(sent) == 1
        r3 = alerts.send_alert("新情况", "正文3", "major_news", "601933",
                               state_path=state, now=now + timedelta(minutes=5), send_fn=fn)
        assert r3["sent"] is True and len(sent) == 2  # 不同 condition 不受同一冷却
        r4 = alerts.send_alert("再发", "正文4", "break_260", "601933",
                               state_path=state, now=now + timedelta(minutes=31), send_fn=fn)
        assert r4["sent"] is True and len(sent) == 3  # 冷却结束
    finally:
        notifier.config, notifier.is_configured = orig_cfg, orig_ok
        shutil.rmtree(tmp_path, ignore_errors=True)


def test_alert_daily_limit_and_failure():
    tmp_path = Path(tempfile.mkdtemp(prefix="qd_alert_"))
    orig_cfg, orig_ok = notifier.config, notifier.is_configured
    notifier.config = lambda: {"to": "user@example.com"}
    notifier.is_configured = lambda: True
    state = tmp_path / "state.json"
    try:
        now = datetime(2026, 12, 21, 10, 0, 0)
        for i in range(alerts.DEFAULT_DAILY_LIMIT):
            r = alerts.send_alert("s", "b", f"c{i}", "601933", state_path=state,
                                  now=now, send_fn=lambda *a, **k: True)
            assert r["sent"] is True
        r = alerts.send_alert("s", "b", "c_extra", "601933", state_path=state,
                              now=now, send_fn=lambda *a, **k: True)
        assert r["sent"] is False and r["reason"] == "daily_limit"
        # 失败不记录“已发”：新的一天 send_fn 失败应 returned send_failed
        r2 = alerts.send_alert("s", "b", "c0", "601933", state_path=state,
                               now=now + timedelta(days=1), send_fn=lambda *a, **k: False)
        assert r2["sent"] is False and r2["reason"] == "send_failed"
    finally:
        notifier.config, notifier.is_configured = orig_cfg, orig_ok
        shutil.rmtree(tmp_path, ignore_errors=True)


def test_mcp_alert_tool_schema_has_no_arbitrary_recipient():
    spec = importlib.util.spec_from_file_location(
        "mcp_alert_test", ROOT / "scripts" / "75_quantdex_mcp.py")
    mcp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mcp)
    tools = mcp.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})[
        "result"]["tools"]
    t = next(x for x in tools if x["name"] == "quantdex_send_alert")
    props = t["inputSchema"]["properties"]
    assert "to" not in props and "recipient" not in props
    assert {"subject", "body", "condition"} <= set(t["inputSchema"]["required"])
