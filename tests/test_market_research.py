"""D-140 市场调查工具：报价/分时解析、技术面与 MCP 注册的离线回归。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

from src.research import market as m

ROOT = Path(__file__).resolve().parent.parent

_SAMPLE_QUOTE = (
    'v_sh601825="1~沪农商行~601825~9.89~9.80~9.74~191726~110809~80917~9.88~6~9.87~108~'
    '9.86~271~9.85~35~9.84~117~9.89~218~9.90~388~9.91~392~9.92~929~9.93~620~~'
    '20261218161447~0.09~0.92~9.91~9.71~9.89/191726/188592155~191726~18859~0.20~7.68~~'
    '9.91~9.71~2.04~932.85~953.84~0.71~10.78~8.82~0.85~-2010~9.84~6.70~7.75~~~-0.14~'
    '18859.2155~6.5274~66~   A~GP-A~11.80~2.38~4.49~9.29~0.76~9.91~7.11~0.82~-0.10~'
    '17.18~9432299197~9644444445~-65.18~15.86~9432299197~~~10.92~-0.10~~CNY~0~'
    '___D__F__N~9.98~-1851~";'
)


def test_quote_parser_and_prefix():
    q = m.parse_tencent_quote(_SAMPLE_QUOTE)
    assert q["symbol"] == "601825" and q["name"] == "沪农商行"
    assert q["price"] == 9.89 and q["prev_close"] == 9.80
    assert q["pct"] == 0.92 and q["high"] == 9.91 and q["low"] == 9.71
    assert q["quote_time"] == "2026-12-18 16:14:47"
    assert q["data_date"] == "2026-12-18"
    assert q["limit_up"] == 10.78 and q["limit_down"] == 8.82
    assert q["volume_ratio"] == 0.85 and q["turnover_pct"] == 0.20
    # 指数代码必须保留显式 sh 前缀（不能被按 000xxx 当深市股票）
    assert m._quote_code("sh000300") == "sh000300"
    assert m._quote_code("000300") == "sz000300"
    assert m._quote_code("601825") == "sh601825"


def test_minute_rows_and_bucket_clock():
    node = {"data": {"date": "20261218", "data": [
        "0930 10.00 100 100000.00",
        "0931 10.10 250 252500.00",
        "0932 10.20 400 406500.00",
        "1500 10.30 500 509000.00",
        "1501 10.30 500 509000.00",
    ]}}
    date, rows = m._minute_rows(node)
    assert date == "2026-12-18"
    assert [r[0] for r in rows] == ["0930", "0931", "0932", "1500"]  # 盘后 1501 剔除
    bars = m._aggregate_minutes(rows, bucket=5)
    assert bars[0]["time"] == "09:30"       # 不是 05:70
    assert bars[0]["volume_hand"] == 400.0  # 累计→分段
    assert bars[0]["high"] == 10.20 and bars[0]["close"] == 10.20
    assert bars[-1]["time"] == "15:00" and bars[-1]["volume_hand"] == 100.0


def test_technicals_are_mechanical():
    rows = []
    for i in range(80):
        c = 10 + i * 0.1
        rows.append({"date": f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}",
                     "open": c - 0.05, "close": c, "high": c + 0.1,
                     "low": c - 0.1, "volume_hand": 1000.0 + i})
    t = m._technicals(rows)
    assert t["data_end"] == rows[-1]["date"]
    assert t["ret_1d"] > 0 and t["ret_20d"] > 0
    assert t["ma20"] is not None and t["ma60"] is not None
    assert 0 <= t["rsi14"] <= 100
    assert t["atr14"] is not None and t["atr14"] > 0
    assert t["ma_alignment"] == "多头排列"


def test_mcp_exposes_market_research_tools():
    spec = importlib.util.spec_from_file_location(
        "mcp_market_test", ROOT / "scripts" / "75_quantdex_mcp.py")
    mcp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mcp)
    tools = mcp.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})[
        "result"]["tools"]
    names = {t["name"] for t in tools}
    for n in ("quantdex_quote", "quantdex_intraday", "quantdex_daily",
              "quantdex_stock_dossier", "quantdex_stock_news", "quantdex_notices",
              "quantdex_financials", "quantdex_market_overview"):
        assert n in names
    assert all(t["inputSchema"].get("type") == "object" for t in tools)
    # 旧工具仍在
    assert {"quantdex_status", "quantdex_market_regime"} <= names
