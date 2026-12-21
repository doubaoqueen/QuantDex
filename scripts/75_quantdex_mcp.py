"""QuantDex 只读 MCP server（D-130）。

给 Hermes Agent 等 MCP 客户端提供"窄菜单"只读工具：
  A. QuantDex 影子盘：账户/策略/候选/日报/公告证据/信息简报/市场状态；
  B. 市场调查（D-140）：实时报价/分时/日线技术/调查包/公告/资讯/财务/指数概览。
**没有任何写工具**：不能挂单、不能改账本、不能发邮件、不能改配置。

协议：MCP stdio（换行分隔 JSON-RPC 2.0）。stdout 只输出协议消息；日志/异常走 stderr。
启动：
    D:\\conda\\miniconda3\\envs\\QuantDex\\python.exe scripts\\75_quantdex_mcp.py
Hermes 配置（~/.hermes/config.yaml）：
    mcp_servers:
      quantdex:
        command: "D:\\conda\\miniconda3\\envs\\QuantDex\\python.exe"
        args: ["D:\\MeineArbeit\\QuantDex\\scripts\\75_quantdex_mcp.py"]
        timeout: 180
"""
from __future__ import annotations

import contextlib
import importlib.util
import json
import math
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

# Windows 子进程默认 locale 可能是 GBK；MCP 协议按 UTF-8 传输 JSON，stdin/stdout/stderr
# 都必须强制 UTF-8（否则 Hermes 发来的中文 query 会被按 GBK 解码成乱码 → 检索 0 命中）。
for _stream in (sys.stdin, sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

_W = None


def _webapp():
    """延迟加载 16_webapp.py（只读复用其查询函数；不启动 HTTP 服务）。"""
    global _W
    if _W is None:
        with contextlib.redirect_stdout(sys.stderr):
            spec = importlib.util.spec_from_file_location(
                "_quantdex_webapp_mcp", ROOT / "scripts" / "16_webapp.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        _W = mod
    return _W


def _clean(v: Any) -> Any:
    """递归转成可 JSON 序列化对象（NaN/NaT→None，numpy→Python）。"""
    if v is None:
        return None
    if isinstance(v, dict):
        return {str(k): _clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set)):
        return [_clean(x) for x in v]
    if isinstance(v, float):
        return None if (math.isnan(v) or math.isinf(v)) else v
    if isinstance(v, (str, int, bool)):
        return v
    try:
        import numpy as np
        if isinstance(v, np.integer):
            return int(v)
        if isinstance(v, np.floating):
            return None if not np.isfinite(v) else float(v)
        if isinstance(v, np.bool_):
            return bool(v)
    except Exception:  # noqa: BLE001
        pass
    try:
        import pandas as pd
        if pd.isna(v):
            return None
    except Exception:  # noqa: BLE001
        pass
    return str(v)


def _active(acc: str | None) -> str:
    from src.strategies.registry import default_account, enabled_accounts
    active = list(enabled_accounts())
    a = str(acc or default_account())
    if a not in active:
        raise ValueError(f"账户 {a} 未启用或不存在；当前启用账户：{active}。"
                         f"归档账户历史报告可用 quantdex_report(account, date)。")
    return a


def _tool_status(args: dict) -> str:
    import pandas as pd

    from config import STORE_DIR
    from src.strategies.registry import (
        all_accounts,
        archived_accounts,
        default_account,
        enabled_accounts,
    )
    w = _webapp()
    cal = pd.DatetimeIndex(pd.to_datetime(pd.read_parquet(
        STORE_DIR / "meta" / "trade_calendar.parquet", columns=["date"])["date"]).unique())
    today = pd.Timestamp.now().normalize()
    accounts = []
    for key, cfg in enabled_accounts().items():
        db = STORE_DIR / "sim" / cfg["ledger"]
        last_fill = None
        pending = 0
        try:
            import sqlite3
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                lf = pd.read_sql("SELECT MAX(fill_date) d FROM trade_log WHERE status='filled'", con)
                last_fill = str(lf["d"].iloc[0]) if len(lf) and lf["d"].iloc[0] else None
                pn = pd.read_sql("SELECT COUNT(*) n FROM trade_log WHERE status='pending'", con)
                pending = int(pn["n"].iloc[0]) if len(pn) else 0
            finally:
                con.close()
        except Exception:  # noqa: BLE001
            pass
        timing = w._rebalance_timing(cal, today, last_fill=last_fill, rebalance=20)
        reps = w.reports(key)
        accounts.append({
            "account": key, "label": cfg["label"], "strategy": cfg.get("strategy"),
            "last_fill": last_fill, "pending": pending,
            "held_days": timing.get("held_days"),
            "next_sched": str(timing["next_sched"].date()) if timing.get("next_sched") is not None else None,
            "next_rebalance": str(timing["next_rebalance"].date()) if timing.get("next_rebalance") is not None else None,
            "rebalance_today": timing.get("rebalance_today"),
            "next_sched_skipped": timing.get("next_sched_skipped"),
            "latest_report": reps[0] if reps else None,
        })
    ev = {}
    try:
        from src.evidence import store as ev_store
        ev = ev_store.stats()
    except Exception as e:  # noqa: BLE001
        ev = {"error": str(e)[:120]}
    try:
        fresh = w.freshness_info()
    except Exception as e:  # noqa: BLE001
        fresh = {"error": str(e)[:120]}
    out = {
        "today": str(today.date()),
        "default_account": default_account(),
        "enabled_accounts": accounts,
        "archived_accounts": {k: {"label": v["label"], "archived_at": v.get("archived_at")}
                              for k, v in archived_accounts().items()},
        "all_accounts": {k: v["label"] for k, v in all_accounts().items()},
        "freshness": fresh,
        "evidence": ev,
        "notes": [
            "只读：本 server 不挂单、不改账本、不发邮件、不改配置。",
            "账户决策/买卖建议不在本工具范围；请把数据当事实，把判断留给用户。",
            "日报与公告存在数据滞后；交易日前请核对 freshness。",
        ],
    }
    return json.dumps(_clean(out), ensure_ascii=False, indent=2)


def _tool_portfolio(args: dict) -> str:
    w = _webapp()
    acc = _active(args.get("account"))
    ov = w.overview(acc)
    pos = w.positions(acc)
    orders = w.orders(acc)
    out = {"account": acc, "overview": ov,
           "positions": pos, "orders": orders,
           "disclaimer": "影子盘数据，仅研究/审计用途。"}
    return json.dumps(_clean(out), ensure_ascii=False, indent=2)


def _tool_candidates(args: dict) -> str:
    w = _webapp()
    acc = _active(args.get("account"))
    with contextlib.redirect_stdout(sys.stderr):
        out = w.candidates(acc)
    return json.dumps(_clean(out), ensure_ascii=False, indent=2)


def _tool_outlook(args: dict) -> str:
    w = _webapp()
    acc = _active(args.get("account"))
    with contextlib.redirect_stdout(sys.stderr):
        out = w.strategy_outlook(acc)
    if isinstance(out, dict) and not out.get("err"):
        out = dict(out)
        out["rows_new"] = (out.get("rows_new") or [])[:15]
        out["rows_exit"] = (out.get("rows_exit") or [])[:15]
    return json.dumps(_clean(out), ensure_ascii=False, indent=2)


def _tool_report(args: dict) -> str:
    from src.strategies.registry import all_accounts
    w = _webapp()
    acc = str(args.get("account") or "")
    if not acc:
        from src.strategies.registry import default_account
        acc = default_account()
    if acc not in all_accounts():
        return f"未找到日报：账户 {acc} 不存在。全部账户：{list(all_accounts())}"
    date = str(args.get("date") or "")
    if not date:
        rs = w.reports(acc)
        if not rs:
            return f"账户 {acc} 没有日报。"
        date = rs[0]
    txt = w.report_text(acc, date)
    if txt.startswith("未找到"):
        return txt
    return f"# 日报 {acc} {date}\n\n{txt}"


def _tool_search(args: dict) -> str:
    from src.evidence import store as ev_store
    q = str(args.get("query") or "")
    syms = args.get("symbols")
    if isinstance(syms, str):
        syms = [s.strip() for s in syms.split(",") if s.strip()]
    docs = ev_store.search(
        q, symbols=syms or None,
        date_from=args.get("date_from"), date_to=args.get("date_to"),
        as_of=args.get("as_of"), limit=int(args.get("limit") or 20))
    out = {"count": len(docs), "documents": docs,
           "evidence_level": "标题级公告证据（来源：东方财富公告索引；未抓取全文）",
           "note": "引用请用 id + url；PIT 以 available_at 为准。"}
    return json.dumps(_clean(out), ensure_ascii=False, indent=2)


def _tool_brief(args: dict) -> str:
    from src.evidence import store as ev_store
    b = ev_store.get_brief(args.get("date") or None)
    if not b:
        return ("尚无信息简报。请先运行 scripts/71_evidence_ingest.py 与 "
                "scripts/72_evidence_brief.py 生成影子草稿（当前不会自动发送/进信号）。")
    return (f"# 信息简报 {b['trade_date']}（{b['status']}，模型 {b['model']}）\n\n"
            + b["markdown"])


def _tool_regime(args: dict) -> str:
    w = _webapp()
    return json.dumps(_clean(w.regime()), ensure_ascii=False, indent=2)


def _mkt():
    from src.research import market
    return market


def _tool_quote(args: dict) -> str:
    syms = args.get("symbols") or args.get("symbol") or ""
    return json.dumps(_clean(_mkt().quote(syms)), ensure_ascii=False, indent=2)


def _tool_intraday(args: dict) -> str:
    sym = str(args.get("symbol") or "")
    bucket = int(args.get("bucket_minutes") or 5)
    tail = int(args.get("tail") or 24)
    return json.dumps(_clean(_mkt().intraday(sym, bucket=bucket, tail=tail)),
                      ensure_ascii=False, indent=2)


def _tool_daily(args: dict) -> str:
    sym = str(args.get("symbol") or "")
    return json.dumps(_clean(_mkt().daily(sym, days=int(args.get("days") or 320))),
                      ensure_ascii=False, indent=2)


def _tool_dossier(args: dict) -> str:
    sym = str(args.get("symbol") or "")
    return json.dumps(_clean(_mkt().stock_dossier(
        sym, news_limit=int(args.get("news_limit") or 8),
        notice_limit=int(args.get("notice_limit") or 10),
        fundflow=bool(args.get("fundflow", True)))), ensure_ascii=False, indent=2)


def _tool_stock_news(args: dict) -> str:
    sym = str(args.get("symbol") or "")
    return json.dumps(_clean(_mkt().news(sym, limit=int(args.get("limit") or 10))),
                      ensure_ascii=False, indent=2)


def _tool_notices(args: dict) -> str:
    sym = str(args.get("symbol") or "")
    return json.dumps(_clean(_mkt().notices(
        sym, days=int(args.get("days") or 90), limit=int(args.get("limit") or 20))),
        ensure_ascii=False, indent=2)


def _tool_financials(args: dict) -> str:
    sym = str(args.get("symbol") or "")
    return json.dumps(_clean(_mkt().financials(sym, periods=int(args.get("periods") or 4))),
                      ensure_ascii=False, indent=2)


def _tool_overview(args: dict) -> str:
    return json.dumps(_clean(_mkt().market_overview()), ensure_ascii=False, indent=2)


def _tool_send_alert(args: dict) -> str:
    from src.research import alerts
    out = alerts.send_alert(
        subject=str(args.get("subject") or ""),
        body=str(args.get("body") or ""),
        condition=str(args.get("condition") or "manual"),
        symbol=str(args.get("symbol") or ""),
    )
    return json.dumps(_clean(out), ensure_ascii=False, indent=2)


_SYMBOL = {"type": "string", "description": "6 位 A 股代码，如 601825"}


TOOLS: list[dict] = [
    {
        "name": "quantdex_status",
        "description": "QuantDex 只读总览：启用/归档账户、持仓天数、下一次调仓日、"
                       "待成交数、数据新鲜度、证据库统计。回答'现在系统/账户什么状态'时先用它。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "quantdex_portfolio",
        "description": "只读查询某启用账户的净值/现金/持仓/待成交订单/累计费用（影子盘）。"
                       "account 缺省为默认主账户（topk）。不提供买卖建议。",
        "inputSchema": {
            "type": "object",
            "properties": {"account": {"type": "string", "description": "账户 key，如 topk / div"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "quantdex_candidates",
        "description": "只读查询某启用账户当前策略候选池（Top15，与流水线同分口径；可能耗时数秒）。"
                       "含持仓状态/分数/行业/整手成本。不是买入建议。",
        "inputSchema": {
            "type": "object",
            "properties": {"account": {"type": "string"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "quantdex_strategy_outlook",
        "description": "只读查询策略动向：持有天数/下一排程日/影子 Top50 与当前持仓重合度、"
                       "行业分布、拟新增/退出（仅打分展示，不构成调仓建议）。",
        "inputSchema": {
            "type": "object",
            "properties": {"account": {"type": "string"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "quantdex_report",
        "description": "读取某账户某日的只读日报（Markdown）。account 缺省默认主账户；"
                       "date 缺省最新报告。归档账户（large/small）历史也可读，用于审计。",
        "inputSchema": {
            "type": "object",
            "properties": {"account": {"type": "string"}, "date": {"type": "string",
                                                                  "description": "YYYY-MM-DD"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "quantdex_search_announcements",
        "description": "只读检索本地公告证据（标题级；来源东方财富公告索引）。支持关键词、"
                       "代码、日期范围、PIT as_of。返回 id/title/url 等；引用请给 id+url。"
                       "没有全文，不得把标题当全文结论。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "关键词（空格分隔，AND）"},
                "symbols": {"type": "array", "items": {"type": "string"},
                            "description": "限定股票代码（6 位）"},
                "date_from": {"type": "string"}, "date_to": {"type": "string"},
                "as_of": {"type": "string", "description": "PIT 截止（含）；缺省不限"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "quantdex_brief",
        "description": "读取最近/指定日期的 QuantDex 信息简报（影子草稿；需要先由 CLI 生成）。"
                       "简报含 [E#] 引用与覆盖缺口说明；未进邮件/信号。",
        "inputSchema": {
            "type": "object",
            "properties": {"date": {"type": "string", "description": "YYYY-MM-DD；缺省最新"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "quantdex_market_regime",
        "description": "只读市场状态：沪深300 近 20/60/120 日收益、均线位置、回撤、市场宽度。"
                       "仅描述，不预测、不构成择时建议。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "quantdex_quote",
        "description": "市场调查（公开数据）：腾讯实时/最近收盘报价，可多个代码。"
                       "含价格/涨跌/开高低/量额/换手/PE/PB/市值/涨跌停价/量比/买卖一/行情时间。"
                       "盘前/周末是最近收盘；先看 quote_time/data_date，不要把最近收盘写成今日。",
        "inputSchema": {
            "type": "object",
            "properties": {"symbols": {
                "description": "一个 6 位代码、逗号分隔或多个代码组成的数组",
                "oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]},
                "symbol": {"type": "string", "description": "单代码别名（可选）"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "quantdex_intraday",
        "description": "市场调查：腾讯当日分时聚合（OHLCV 桶/VWAP/日内高低/区间位置）。"
                       "盘前或周末返回最近交易日，带 data_date；可发现放量/跳水/拉升/承接。",
        "inputSchema": {
            "type": "object",
            "properties": {"symbol": _SYMBOL,
                           "bucket_minutes": {"type": "integer", "minimum": 1, "maximum": 30,
                                              "default": 5},
                           "tail": {"type": "integer", "minimum": 1, "maximum": 240,
                                    "default": 24}},
            "required": ["symbol"], "additionalProperties": False,
        },
    },
    {
        "name": "quantdex_daily",
        "description": "市场调查：腾讯前复权日线 + 机械技术面（MA5/10/20/60/120、20/60/250日区间、"
                       "回撤、量比、RSI14、ATR14、相对沪深300超额）。技术指标不是买卖信号。",
        "inputSchema": {
            "type": "object",
            "properties": {"symbol": _SYMBOL,
                           "days": {"type": "integer", "minimum": 60, "maximum": 600,
                                    "default": 320}},
            "required": ["symbol"], "additionalProperties": False,
        },
    },
    {
        "name": "quantdex_stock_dossier",
        "description": "市场调查：个股一站式调查包——报价、分时、日线技术、近期公告（标题级）、"
                       "资讯搜索、财务摘要、资金流、公司信息；各块独立失败不拖垮。"
                       "较慢（约5-15秒），适合开盘前/事件后/关键节点；盘中快查用 quote/intraday。",
        "inputSchema": {
            "type": "object",
            "properties": {"symbol": _SYMBOL,
                           "news_limit": {"type": "integer", "minimum": 1, "maximum": 20,
                                          "default": 8},
                           "notice_limit": {"type": "integer", "minimum": 1, "maximum": 50,
                                            "default": 10},
                           "fundflow": {"type": "boolean", "default": True}},
            "required": ["symbol"], "additionalProperties": False,
        },
    },
    {
        "name": "quantdex_stock_news",
        "description": "市场调查：东方财富个股资讯搜索（标题+摘要+来源+时间+URL）。"
                       "是搜索摘要，可能重复/过时，不是公告原文；重要结论需回原文核实。",
        "inputSchema": {
            "type": "object",
            "properties": {"symbol": _SYMBOL,
                           "limit": {"type": "integer", "minimum": 1, "maximum": 30,
                                     "default": 10}},
            "required": ["symbol"], "additionalProperties": False,
        },
    },
    {
        "name": "quantdex_notices",
        "description": "市场调查：个股公告索引（东方财富，标题/类型/日期/URL，含近90天）。"
                       "标题级证据，非巨潮原文；重大事项必须点开 URL/交易所原文核实。",
        "inputSchema": {
            "type": "object",
            "properties": {"symbol": _SYMBOL,
                           "days": {"type": "integer", "minimum": 1, "maximum": 365,
                                    "default": 90},
                           "limit": {"type": "integer", "minimum": 1, "maximum": 50,
                                     "default": 20}},
            "required": ["symbol"], "additionalProperties": False,
        },
    },
    {
        "name": "quantdex_financials",
        "description": "市场调查：东财财务摘要关键指标（营收/归母净利/扣非/经营现金流/EPS/"
                       "ROE/毛利率/负债率/同比增速等）最近 N 个报告期。报告期口径以原始为准。",
        "inputSchema": {
            "type": "object",
            "properties": {"symbol": _SYMBOL,
                           "periods": {"type": "integer", "minimum": 1, "maximum": 8,
                                       "default": 4}},
            "required": ["symbol"], "additionalProperties": False,
        },
    },
    {
        "name": "quantdex_market_overview",
        "description": "市场调查：主要 A 股指数快照（上证/深成/创业板/沪深300/中证500/1000/科创50）"
                       "+ QuantDex 日级市场状态（均线/回撤/宽度）。只描述，不预测；无宽度时不编造。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "quantdex_send_alert",
        "description": "发送监控汇报邮件：只发给 QuantDex .env 配置的 REPORT_TO（不能指定收件人），"
                       "纯文本，无附件。用于盘中关键情况（跌破离场线/主建议改为卖出/重大新公告/"
                       "急跌放量）或 14:50 最终决策、15:05 收盘复盘，不要每轮都发。"
                       "同一 symbol+condition 30 分钟冷却，每日最多 12 封；返回 sent/skipped/reason。"
                       "调用前先确认条件真的触发；不要把 Inbox 原文整段灌入邮件。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "subject": {"type": "string", "description": "邮件主题（≤160字）"},
                "body": {"type": "string", "description": "纯文本正文（≤8000字），含时间/主建议/依据/触发"},
                "condition": {"type": "string", "description": "去重键，如 break_260 / sell_signal / major_news / final_1450 / close_1505"},
                "symbol": {"type": "string", "description": "股票代码，如 601933"},
            },
            "required": ["subject", "body", "condition"],
            "additionalProperties": False,
        },
    },
]

_HANDLERS = {
    "quantdex_status": _tool_status,
    "quantdex_portfolio": _tool_portfolio,
    "quantdex_candidates": _tool_candidates,
    "quantdex_strategy_outlook": _tool_outlook,
    "quantdex_report": _tool_report,
    "quantdex_search_announcements": _tool_search,
    "quantdex_brief": _tool_brief,
    "quantdex_market_regime": _tool_regime,
    "quantdex_quote": _tool_quote,
    "quantdex_intraday": _tool_intraday,
    "quantdex_daily": _tool_daily,
    "quantdex_stock_dossier": _tool_dossier,
    "quantdex_stock_news": _tool_stock_news,
    "quantdex_notices": _tool_notices,
    "quantdex_financials": _tool_financials,
    "quantdex_market_overview": _tool_overview,
    "quantdex_send_alert": _tool_send_alert,
}


def _call_tool(name: str, args: dict) -> tuple[bool, str]:
    if name not in _HANDLERS:
        return True, f"未知工具：{name}；可用：{list(_HANDLERS)}"
    try:
        with contextlib.redirect_stdout(sys.stderr):
            text = _HANDLERS[name](args or {})
        return False, text
    except Exception as e:  # noqa: BLE001
        return True, f"工具 {name} 执行失败：{type(e).__name__}: {str(e)[:300]}"


def handle_request(req: dict) -> dict | None:
    """处理一条 JSON-RPC 请求；通知返回 None（不回复）。"""
    if not isinstance(req, dict):
        return {"jsonrpc": "2.0", "id": None,
                "error": {"code": -32600, "message": "Invalid Request"}}
    method = req.get("method")
    rid = req.get("id")
    params = req.get("params") or {}
    if rid is None and method and method.startswith("notifications/"):
        return None
    if method == "initialize":
        pv = str(params.get("protocolVersion") or "2024-11-05")
        if not (len(pv) == 10 and pv[4] == "-" and pv[7] == "-"):
            pv = "2024-11-05"
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": pv,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "quantdex", "version": "0.1.0"},
            "instructions": "只读研究工具箱：QuantDex 影子盘账户/策略/报告，以及公开市场"
                            "调查（报价/分时/日线/公告/资讯/财务/指数）。账户是影子盘研究数据；"
                            "无写/交易权限；quantdex_send_alert 仅向配置的 REPORT_TO 发监控邮件"
                            "（带冷却/上限），不能选收件人/加附件。公告/资讯是标题/摘要级，"
                            "引用请给 URL；先看数据时间，勿把缺失当事实。",
        }}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return {"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": "arguments 必须是对象"}], "isError": True}}
        is_err, text = _call_tool(name, args)
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "content": [{"type": "text", "text": text}], "isError": bool(is_err)}}
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"resources": []}}
    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"prompts": []}}
    if rid is None:
        return None
    return {"jsonrpc": "2.0", "id": rid,
            "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main() -> int:
    print("QuantDex MCP server ready (read-only, stdio)", file=sys.stderr, flush=True)
    for line in sys.stdin:
        s = line.strip()
        if not s:
            continue
        try:
            req = json.loads(s)
        except Exception as e:  # noqa: BLE001
            out = {"jsonrpc": "2.0", "id": None,
                   "error": {"code": -32700, "message": f"Parse error: {e}"}}
            print(json.dumps(out, ensure_ascii=False), flush=True)
            continue
        resp = handle_request(req)
        if resp is not None:
            print(json.dumps(resp, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
