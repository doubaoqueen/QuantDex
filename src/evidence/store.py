"""证据存储：SQLite（docs + briefs），只读检索按 PIT 过滤。

MVP 只存公告元数据（标题/类型/代码/名称/日期/URL），不存正文——因此简报必须标注
"标题级证据"，不能声称读过公告全文。后续可把 PDF/正文作为同 doc_id 的 chunk 追加。
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from config import STORE_DIR

_SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
  id TEXT PRIMARY KEY,
  source TEXT NOT NULL,
  symbol TEXT NOT NULL DEFAULT '',
  name TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL,
  doc_type TEXT NOT NULL DEFAULT '',
  published_at TEXT NOT NULL,
  available_at TEXT NOT NULL,
  url TEXT NOT NULL DEFAULT '',
  body TEXT NOT NULL DEFAULT '',
  content_hash TEXT NOT NULL DEFAULT '',
  fetched_at TEXT NOT NULL DEFAULT '',
  raw_json TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_documents_date ON documents(published_at);
CREATE INDEX IF NOT EXISTS idx_documents_symbol ON documents(symbol);
CREATE INDEX IF NOT EXISTS idx_documents_available ON documents(available_at);

CREATE TABLE IF NOT EXISTS briefs (
  trade_date TEXT PRIMARY KEY,
  generated_at TEXT NOT NULL,
  model TEXT NOT NULL,
  as_of TEXT NOT NULL,
  markdown TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'draft'
);
"""


def default_path() -> Path:
    return STORE_DIR / "evidence" / "evidence.sqlite"


@contextmanager
def _connect(path: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    p = Path(path) if path else default_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(p))
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=5000")
    try:
        yield con
    finally:
        con.close()


def init(path: Path | str | None = None) -> None:
    with _connect(path) as con:
        con.executescript(_SCHEMA)
        con.commit()


def _norm_time(v: Any) -> str:
    """归一化为 ISO 'YYYY-MM-DDTHH:MM:SS'（无时区；本系统统一 Asia/Shanghai 本地日）。"""
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%dT%H:%M:%S")
    s = str(v).strip().replace("/", "-")
    if len(s) == 10:
        return f"{s}T00:00:00"
    if len(s) == 16:
        return f"{s}:00"
    return s[:19]


def _prepare_doc(doc: dict) -> dict:
    d = dict(doc)
    d.setdefault("source", "unknown")
    d.setdefault("symbol", "")
    d.setdefault("name", "")
    d.setdefault("title", "")
    d.setdefault("doc_type", "")
    d.setdefault("url", "")
    d.setdefault("body", "")
    d.setdefault("fetched_at", datetime.now().strftime("%Y-%m-%dT%H:%M:%S"))
    d["published_at"] = _norm_time(d.get("published_at"))
    d["available_at"] = _norm_time(d.get("available_at")) or d["published_at"]
    h = hashlib.sha256(
        f"{d['source']}|{d['url']}|{d['symbol']}|{d['title']}".encode()
    ).hexdigest()
    d.setdefault("content_hash", h)
    d["id"] = d.get("id") or h[:20]
    d["raw_json"] = d.get("raw_json") or json.dumps(doc, ensure_ascii=False, default=str)
    return d


def upsert_documents(docs: Iterable[dict], path: Path | str | None = None) -> int:
    """幂等写入（按 id 覆盖）。返回写入/更新条数。"""
    rows = [_prepare_doc(d) for d in docs]
    if not rows:
        return 0
    init(path)
    cols = ("id", "source", "symbol", "name", "title", "doc_type", "published_at",
            "available_at", "url", "body", "content_hash", "fetched_at", "raw_json")
    sql = (f"INSERT INTO documents ({','.join(cols)}) VALUES ({','.join('?' * len(cols))}) "
           "ON CONFLICT(id) DO UPDATE SET source=excluded.source, symbol=excluded.symbol, "
           "name=excluded.name, title=excluded.title, doc_type=excluded.doc_type, "
           "published_at=excluded.published_at, available_at=excluded.available_at, "
           "url=excluded.url, body=excluded.body, content_hash=excluded.content_hash, "
           "fetched_at=excluded.fetched_at, raw_json=excluded.raw_json")
    with _connect(path) as con:
        con.executemany(sql, [tuple(r.get(c, "") for c in cols) for r in rows])
        con.commit()
    return len(rows)


def _as_iso_end(date_or_ts: str) -> str:
    s = str(date_or_ts).strip()
    if len(s) == 10:
        return f"{s}T23:59:59"
    if len(s) == 16:
        return f"{s}:59"
    return s[:19]


def _row_dict(r: sqlite3.Row) -> dict:
    return {
        "id": r["id"], "source": r["source"], "symbol": r["symbol"], "name": r["name"],
        "title": r["title"], "doc_type": r["doc_type"], "published_at": r["published_at"],
        "available_at": r["available_at"], "url": r["url"], "body": r["body"],
        "content_hash": r["content_hash"], "fetched_at": r["fetched_at"],
    }


def documents_for_date(date: str, symbols: Iterable[str] | None = None,
                       path: Path | str | None = None) -> list[dict]:
    """取某日公告（PIT：available_at <= 当日 23:59:59）。"""
    init(path)
    syms = [str(s).zfill(6) for s in (symbols or [])]
    q = "SELECT * FROM documents WHERE substr(published_at,1,10)=? AND available_at<=?"
    args: list[Any] = [str(date)[:10], _as_iso_end(str(date)[:10])]
    if syms:
        q += f" AND symbol IN ({','.join('?' * len(syms))})"
        args.extend(syms)
    q += " ORDER BY published_at DESC, id"
    with _connect(path) as con:
        return [_row_dict(r) for r in con.execute(q, args)]


def search(query: str = "", *, symbols: Iterable[str] | None = None,
           date_from: str | None = None, date_to: str | None = None,
           as_of: str | None = None, limit: int = 20,
           path: Path | str | None = None) -> list[dict]:
    """按关键词 + 代码 + 日期 + PIT 截止检索公告标题/元数据。

    MVP 用 LIKE（中文 2 字词也可靠）；数据规模增长后再换 FTS5/embedding。
    """
    init(path)
    terms = [t for t in re.split(r"\s+", str(query or "").strip()) if t]
    conds: list[str] = []
    args: list[Any] = []
    for t in terms:
        conds.append("(title LIKE ? OR body LIKE ? OR doc_type LIKE ?)")
        like = f"%{t}%"
        args.extend([like, like, like])
    syms = [str(s).zfill(6) for s in (symbols or [])]
    if syms:
        conds.append(f"symbol IN ({','.join('?' * len(syms))})")
        args.extend(syms)
    if date_from:
        conds.append("substr(published_at,1,10) >= ?")
        args.append(str(date_from)[:10])
    if date_to:
        conds.append("substr(published_at,1,10) <= ?")
        args.append(str(date_to)[:10])
    if as_of:
        conds.append("available_at <= ?")
        args.append(_as_iso_end(as_of))
    q = "SELECT * FROM documents"
    if conds:
        q += " WHERE " + " AND ".join(conds)
    q += " ORDER BY published_at DESC, id LIMIT ?"
    args.append(max(1, min(int(limit), 200)))
    with _connect(path) as con:
        return [_row_dict(r) for r in con.execute(q, args)]


def stats(path: Path | str | None = None) -> dict:
    init(path)
    with _connect(path) as con:
        n = con.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        syms = con.execute("SELECT COUNT(DISTINCT symbol) FROM documents").fetchone()[0]
        dates = con.execute("SELECT MIN(substr(published_at,1,10)), MAX(substr(published_at,1,10)) FROM documents").fetchone()
        briefs = con.execute("SELECT COUNT(*) FROM briefs").fetchone()[0]
    return {"documents": n, "symbols": syms, "date_min": dates[0], "date_max": dates[1],
            "briefs": briefs}


def save_brief(trade_date: str, *, markdown: str, payload: dict, model: str,
               as_of: str, status: str = "draft", path: Path | str | None = None) -> None:
    init(path)
    with _connect(path) as con:
        con.execute(
            "INSERT INTO briefs (trade_date, generated_at, model, as_of, markdown, payload_json, status) "
            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(trade_date) DO UPDATE SET "
            "generated_at=excluded.generated_at, model=excluded.model, as_of=excluded.as_of, "
            "markdown=excluded.markdown, payload_json=excluded.payload_json, status=excluded.status",
            (str(trade_date)[:10], datetime.now().strftime("%Y-%m-%dT%H:%M:%S"), model,
             as_of, markdown, json.dumps(payload, ensure_ascii=False), status))
        con.commit()


def get_brief(trade_date: str | None = None,
              path: Path | str | None = None) -> dict | None:
    init(path)
    with _connect(path) as con:
        if trade_date:
            r = con.execute("SELECT * FROM briefs WHERE trade_date=?", (str(trade_date)[:10],)).fetchone()
        else:
            r = con.execute("SELECT * FROM briefs ORDER BY trade_date DESC LIMIT 1").fetchone()
    if not r:
        return None
    return {"trade_date": r["trade_date"], "generated_at": r["generated_at"],
            "model": r["model"], "as_of": r["as_of"], "markdown": r["markdown"],
            "payload": json.loads(r["payload_json"] or "{}"), "status": r["status"]}
