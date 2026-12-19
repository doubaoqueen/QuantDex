"""D-130 证据层 / MCP 协议单元测试（不联网、不调用 qwen4）。"""
import importlib.util
import json
import tempfile
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from src.evidence import brief, notices, store


def _md(sym, name, title, dtype="重大事项", date="2026-12-16"):
    return {
        "symbol": sym, "name": name, "title": title, "doc_type": dtype,
        "published_at": f"{date}T00:00:00", "available_at": f"{date}T23:59:00",
        "url": f"https://example.com/{sym}/{date}", "source": "test",
        "body": f"{name} {sym} {dtype} {title}",
    }


def test_normalize_notices_is_pit_and_dedup():
    df = pd.DataFrame([
        {"代码": "600655", "名称": "豫园股份", "公告标题": "关于股东部分股份质押的公告",
         "公告类型": "股份质押、冻结", "公告日期": "2026-12-16",
         "网址": "https://example.com/a"},
        {"代码": "600655", "名称": "豫园股份", "公告标题": "关于股东部分股份质押的公告",
         "公告类型": "股份质押、冻结", "公告日期": "2026-12-16",
         "网址": "https://example.com/a"},
    ])
    docs = notices.normalize_notices(df)
    assert len(docs) == 1
    d = docs[0]
    assert d["symbol"] == "600655"
    assert d["available_at"] == "2026-12-16T23:59:00"
    assert "质押" in d["body"]


def test_store_search_and_pit():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        p = Path(td) / "ev.sqlite"
        store.upsert_documents([
            _md("600655", "豫园股份", "关于股东部分股份质押的公告", "股份质押、冻结"),
            _md("600221", "海航控股", "关于股东质押公司股份的公告", "股份质押、冻结"),
            _md("600519", "贵州茅台", "关于回购股份的公告", "重大事项"),
        ], path=p)
        assert len(store.search("质押", path=p, limit=10)) == 2
        assert len(store.search("质押", symbols=["600655"], path=p)) == 1
        # PIT：公告日期 12-16，available_at=23:59；12-16 00:00 不应可见
        assert len(store.search("质押", as_of="2026-12-16T00:00:00", path=p)) == 0
        assert len(store.search("质押", as_of="2026-12-16", path=p)) == 2
        # 幂等 upsert
        store.upsert_documents([_md("600519", "贵州茅台", "关于回购股份的公告", "重大事项")], path=p)
        assert store.stats(path=p)["documents"] == 3


def test_brief_deterministic_and_citations():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        p = Path(td) / "ev.sqlite"
        out = Path(td) / "briefs"
        store.upsert_documents([
            _md("600655", "豫园股份", "关于股东部分股份质押的公告", "股份质押、冻结"),
            _md("600221", "海航控股", "关于股东质押公司股份的公告", "股份质押、冻结"),
        ], path=p)
        r = brief.generate_brief("2026-12-16", use_llm=False, symbols=["600655", "600221"],
                                 store_path=p, out_dir=out)
        assert r["method"] == "deterministic"
        assert "[E1]" in r["markdown"] and "不构成投资建议" in r["markdown"]
        assert "标题级" in r["markdown"]
        assert (out / "2026-12-16.md").exists() and (out / "2026-12-16.json").exists()
        b = store.get_brief("2026-12-16", path=p)
        assert b and b["status"] == "draft"
        assert len(r["pack"]["docs"]) == 2


def test_llm_payload_validation_rejects_bad_output():
    pack = {"date": "2026-12-16", "target_count": 2, "total_docs": 1,
            "covered_symbols": 1, "gaps": ["600221"],
            "docs": [{"evidence_id": "E1", "symbol": "600655", "name": "豫园股份",
                      "doc_type": "股份质押、冻结", "title": "关于股东部分股份质押的公告",
                      "published_at": "2026-12-16T00:00:00", "url": "https://x", "is_holding": False}]}
    good = {"must_see": [{"symbol": "600655", "name": "豫园股份", "event": "质押",
                          "why": "股东部分股份质押", "evidence_ids": ["E1"]}],
            "portfolio_notes": [], "coverage_note": ""}
    ok, why, _ = brief._validate_llm(good, pack)
    assert ok, why
    bad_id = json.loads(json.dumps(good))
    bad_id["must_see"][0]["evidence_ids"] = ["E9"]
    assert not brief._validate_llm(bad_id, pack)[0]
    banned = json.loads(json.dumps(good))
    banned["must_see"][0]["why"] = "建议买入"
    assert not brief._validate_llm(banned, pack)[0]
    fake_num = json.loads(json.dumps(good))
    fake_num["must_see"][0]["why"] = "质押 1200 万股"
    assert not brief._validate_llm(fake_num, pack)[0]


def _load_mcp():
    p = Path(__file__).resolve().parent.parent / "scripts" / "75_quantdex_mcp.py"
    spec = importlib.util.spec_from_file_location("qdx_mcp_test", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_mcp_protocol_and_search():
    mcp = _load_mcp()
    init = mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                               "params": {"protocolVersion": "2025-03-26"}})
    assert init["result"]["serverInfo"]["name"] == "quantdex"
    assert mcp.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    tools = mcp.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
    names = {t["name"] for t in tools}
    assert {"quantdex_status", "quantdex_report", "quantdex_search_announcements",
            "quantdex_brief"} <= names
    # 只读：工具表中不应出现任何写/交易入口
    assert not any(k in n for n in names for k in ("add_order", "cancel", "trade", "write", "ingest"))
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        p = Path(td) / "ev.sqlite"
        store.upsert_documents([
            _md("600655", "豫园股份", "关于股东部分股份质押的公告", "股份质押、冻结")], path=p)
        with patch.object(store, "default_path", return_value=p):
            r = mcp.handle_request({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                    "params": {"name": "quantdex_search_announcements",
                                               "arguments": {"query": "质押", "symbols": ["600655"],
                                                             "as_of": "2026-12-16", "limit": 3}}})
        text = r["result"]["content"][0]["text"]
        data = json.loads(text)
        assert data["count"] == 1 and data["documents"][0]["symbol"] == "600655"
        bad = mcp.handle_request({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                                  "params": {"name": "nope", "arguments": {}}})
        assert bad["result"]["isError"] is True


def test_evidence_daily_latest_closed_date():
    p = Path(__file__).resolve().parent.parent / "scripts" / "73_evidence_daily.py"
    spec = importlib.util.spec_from_file_location("qdx_evdaily_test", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # 2026-12-17 凌晨：12-17 尚未收盘 → 取 12-16
    assert mod.latest_closed_date(datetime(2026, 12, 17, 1, 0)) == "2026-12-16"
    # 12-28 收盘后：当日已收盘 → 取 12-28
    assert mod.latest_closed_date(datetime(2026, 12, 28, 20, 0)) == "2026-12-28"
