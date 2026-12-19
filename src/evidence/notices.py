"""公告采集（MVP：东方财富公告索引，标题级证据）与目标池构建。

数据源：akshare.stock_notice_report（东方财富公告大全），字段：代码/名称/公告标题/
公告类型/公告日期/网址。**只有标题与类型，没有公告全文**——引用与结论必须注明
"标题级证据"；后续接入巨潮/交易所原文 PDF 后再升级为全文证据。

PIT 处理：公告日期只有"日"精度，无法判断盘前/盘后；统一记 available_at = 当日
23:59:00（保守：下一交易日才可用于交易），published_at = 当日 00:00:00。
"""
from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path

import pandas as pd

from config import STORE_DIR
from src.evidence import store as evidence_store
from src.strategies.multi_factor import STRATEGY_FACTORS
from src.strategies.registry import enabled_accounts

_SOURCE = "eastmoney_notice"


def _clean_date(v) -> str:
    ts = pd.to_datetime(v, errors="coerce")
    return "" if pd.isna(ts) else ts.strftime("%Y-%m-%d")


def normalize_notices(df: pd.DataFrame, *, source: str = _SOURCE) -> list[dict]:
    """把 akshare 公告表归一化为 documents（只保留元数据 + 标题级 body）。"""
    if df is None or len(df) == 0:
        return []
    docs: list[dict] = []
    seen: set[str] = set()
    for _, r in df.iterrows():
        sym = str(r.get("代码", "") or "").strip()
        if sym.isdigit():
            sym = sym.zfill(6)
        title = str(r.get("公告标题", "") or "").strip()
        if not title:
            continue
        date = _clean_date(r.get("公告日期"))
        if not date:
            continue
        url = str(r.get("网址", "") or r.get("公告链接", "") or "").strip()
        dtype = str(r.get("公告类型", "") or "").strip()
        name = str(r.get("名称", "") or "").strip()
        key = f"{sym}|{url}|{title}"
        if key in seen:
            continue
        seen.add(key)
        docs.append({
            "source": source,
            "symbol": sym,
            "name": name,
            "title": title,
            "doc_type": dtype,
            "published_at": f"{date}T00:00:00",
            "available_at": f"{date}T23:59:00",
            "url": url,
            "body": f"{name} {sym} {dtype} {title}",
            "raw_json": json.dumps({
                "代码": sym, "名称": name, "公告标题": title,
                "公告类型": dtype, "公告日期": date, "网址": url,
            }, ensure_ascii=False),
        })
    return docs


def fetch_notices(date: str) -> list[dict]:
    """抓取某日全部沪深京 A 股公告（网络）。失败抛异常，由调用方决定是否中断。"""
    import akshare as ak
    d = str(date).replace("-", "")[:8]
    df = ak.stock_notice_report(symbol="全部", date=d)
    return normalize_notices(df)


def target_symbols(include_watchlist: bool = True, top_n: int = 50) -> list[str]:
    """目标池 = 启用账户当前持仓 ∪ 各策略候选 TopN ∪ 手工观察池。"""
    syms: set[str] = set(current_holdings())
    # 2) 候选池（因子快照按策略方向排序；不调用 webapp，避免与 HTTP 服务耦合）
    snap_path = STORE_DIR / "cache" / "factor_snapshot.parquet"
    if snap_path.exists():
        try:
            snap = pd.read_parquet(snap_path)
            if "symbol" in snap.columns:
                snap = snap.set_index("symbol")
            for cfg in enabled_accounts().values():
                strat = str(cfg.get("strategy") or "corrected")
                factors = STRATEGY_FACTORS.get(strat, STRATEGY_FACTORS["corrected"])
                cols = [f for f, _ in factors if f in snap.columns]
                if not cols:
                    continue
                p = snap[cols].apply(pd.to_numeric, errors="coerce")
                score = None
                for f, direction in factors:
                    if f not in p.columns:
                        continue
                    r = p[f].rank(pct=True)
                    part = r if direction > 0 else (1.0 - r)
                    score = part if score is None else score + part
                if score is None:
                    continue
                top = score.dropna().sort_values(ascending=False).head(top_n).index
                syms.update(str(s).zfill(6) for s in top)
        except Exception:  # noqa: BLE001
            pass
    # 3) 手工观察池（可选 JSON 数组；放 data/store/evidence/watchlist.json）
    if include_watchlist:
        wl = STORE_DIR / "evidence" / "watchlist.json"
        if wl.exists():
            try:
                data = json.loads(wl.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    syms.update(str(s).zfill(6) for s in data if str(s).isdigit())
            except Exception:  # noqa: BLE001
                pass
    return sorted(s for s in syms if len(s) == 6 and s.isdigit())


def current_holdings() -> list[str]:
    """启用账户当前持仓代码（去重）。"""
    syms: set[str] = set()
    for cfg in enabled_accounts().values():
        db = STORE_DIR / "sim" / cfg["ledger"]
        if not db.exists():
            continue
        try:
            import sqlite3
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                rows = pd.read_sql(
                    "SELECT symbol FROM positions WHERE date=(SELECT MAX(date) FROM positions)",
                    con)
                syms.update(str(s).zfill(6) for s in rows["symbol"])
            finally:
                con.close()
        except Exception:  # noqa: BLE001
            continue
    return sorted(syms)


def ingest_date(date: str, *, target_only: bool = True,
                symbols: Iterable[str] | None = None,
                store_path: Path | str | None = None) -> dict:
    """抓取并入库某日公告。target_only=True 时只保留目标池标的（推荐）。"""
    targets = (list(symbols) if symbols is not None
               else (target_symbols() if target_only else []))
    tset = {str(s).zfill(6) for s in targets}
    all_docs = fetch_notices(date)
    if target_only:
        docs = [d for d in all_docs if d["symbol"] in tset]
    else:
        docs = all_docs
    n = evidence_store.upsert_documents(docs, path=store_path)
    return {"date": str(date)[:10], "fetched": len(all_docs), "target_symbols": len(tset),
            "kept": len(docs), "written": n,
            "covered_symbols": len({d["symbol"] for d in docs}),
            "store": str(store_path or evidence_store.default_path())}
