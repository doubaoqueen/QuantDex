"""信息简报：确定性筛选 + 可选 Qwen4 叙述 + 引用/数字/禁语校验（D-130）。

边界：
  - 只有公告标题/类型（标题级证据），不假装读过全文；
  - LLM 只组织语言，所有事实必须带 [E#] 引用；校验不过 → 回退确定性模板；
  - 不构成投资建议；不自动进邮件；不触发交易。
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

from config import STORE_DIR
from src.evidence import notices
from src.evidence import store as evidence_store
from src.llm import qwen4

TYPE_WEIGHT = {
    "重大事项": 5, "财务报告": 4, "风险提示": 5, "资产重组": 5,
    "持股变动": 3, "融资公告": 3, "信息变更": 2, "召开股东大会通知": 1,
}
KEYWORDS: dict[str, int] = {
    "回购": 4, "增持": 3, "减持": 3, "业绩预告": 4, "业绩快报": 4,
    "重大合同": 4, "中标": 3, "监管": 5, "处罚": 5, "问询": 4,
    "立案": 5, "退市": 5, "ST": 5, "重组": 5, "并购": 4, "分红": 2,
    "股权激励": 2, "解禁": 3, "诉讼": 4, "停牌": 4, "复牌": 2,
    "控制权": 4, "实控人": 4, "预亏": 4, "预增": 3, "计提": 3,
}
BANNED = (
    "建议买入", "建议卖出", "推荐买入", "推荐卖出", "目标价", "必涨", "必跌",
    "稳赚", "保证收益", "加仓", "减仓", "抄底", "止盈", "止损", "满仓", "清仓",
    "买入评级", "卖出评级",
)


def _score(doc: dict, holdings: set[str]) -> float:
    s = float(TYPE_WEIGHT.get(doc.get("doc_type", ""), 0))
    title = doc.get("title", "")
    for kw, w in KEYWORDS.items():
        if kw in title:
            s += w
    if doc.get("symbol") in holdings:
        s += 3
    if doc.get("url"):
        s += 0.2
    return s


def build_pack(date: str, *, symbols: list[str] | None = None,
               limit: int = 12, store_path: Path | str | None = None) -> dict:
    """构建某日证据包：目标池公告按重要性排序，赋 [E#] 引用号。"""
    date = str(date)[:10]
    holdings = set(notices.current_holdings())
    targets = sorted({str(s).zfill(6) for s in (symbols or notices.target_symbols())})
    docs = evidence_store.documents_for_date(date, targets, path=store_path)
    covered = {d["symbol"] for d in docs}
    # 目标池太大时只展示缺口数，不逐个列 300 个代码
    gaps = [s for s in targets if s not in covered]
    docs = sorted(docs, key=lambda d: (-_score(d, holdings), d.get("published_at", ""),
                                       d.get("id", "")))
    selected = []
    for i, d in enumerate(docs[:max(1, int(limit))], 1):
        item = dict(d)
        item["evidence_id"] = f"E{i}"
        item["score"] = round(_score(d, holdings), 1)
        item["is_holding"] = d.get("symbol") in holdings
        selected.append(item)
    return {
        "date": date, "as_of": f"{date}T23:59:59",
        "targets": targets, "target_count": len(targets),
        "holdings": sorted(holdings),
        "total_docs": len(docs), "covered_symbols": len(covered),
        "docs": selected, "gaps": gaps,
    }


def _link(e: dict) -> str:
    return f"[{e['evidence_id']}]" + (f"({e['url']})" if e.get("url") else "")


def deterministic_payload(pack: dict, *, max_items: int = 5) -> dict:
    must = []
    for e in pack["docs"][:max_items]:
        why = f"公告类型：{e.get('doc_type') or '未分类'}"
        why += "；属当前持仓" if e.get("is_holding") else "；属候选/观察池"
        must.append({
            "symbol": e.get("symbol", ""), "name": e.get("name", ""),
            "event": e.get("doc_type") or "公告",
            "why": why, "evidence_ids": [e["evidence_id"]],
        })
    return {"must_see": must, "portfolio_notes": [], "coverage_note": "",
            "method": "deterministic"}


def _markdown(pack: dict, payload: dict, model: str) -> str:
    lines = [
        f"# QuantDex 信息简报 {pack['date']}（影子草稿 · 未进邮件）",
        "",
        "> AI/规则生成的研究摘要，仅基于公告标题级证据，不构成投资建议；"
        "数字与事实请点引用核对原文，未经人工复核不得作为交易依据。",
        "",
        "## 今日必看",
    ]
    must = payload.get("must_see") or []
    if must:
        for i, it in enumerate(must, 1):
            ev = " ".join(f"[{eid}]" for eid in it.get("evidence_ids", []))
            name = it.get("name") or ""
            sym = it.get("symbol") or ""
            lines.append(f"{i}. {ev} {name}（{sym}）· {it.get('event', '公告')}：{it.get('why', '')}")
    else:
        lines.append("- 今日目标池无重大新增公告（或未生成）。")
    notes = payload.get("portfolio_notes") or []
    if notes:
        lines += ["", "## 组合/候选补充"]
        for it in notes:
            ev = " ".join(f"[{eid}]" for eid in it.get("evidence_ids", []))
            lines.append(f"- {ev} {it.get('name', '')}（{it.get('symbol', '')}）：{it.get('note', '')}")
    lines += ["", "## 覆盖与缺口",
              f"- 目标池 {pack['target_count']} 只；当日相关公告 {pack['total_docs']} 条"
              f"（覆盖 {pack['covered_symbols']} 只）；本简报展示前 {len(pack['docs'])} 条。",
              f"- 未覆盖 {len(pack['gaps'])} 只；仅标题/类型级证据，未抓取 PDF 全文，"
              "未做公告正文核验。"]
    if payload.get("coverage_note"):
        lines.append(f"- 模型说明：{payload['coverage_note']}")
    lines += ["", "## 证据清单"]
    for e in pack["docs"]:
        url = f" {e['url']}" if e.get("url") else ""
        lines.append(f"- [{e['evidence_id']}] {e.get('name', '')}（{e.get('symbol', '')}）"
                     f" {e.get('doc_type', '')} {e.get('title', '')}{url}")
    lines += ["", f"> 生成：{datetime.now():%Y-%m-%d %H:%M} · 模型：{model} · "
                  "状态：影子草稿；人工批准前不得进入邮件/信号/交易。"]
    return "\n".join(lines)


PROMPT_SYSTEM = """你是 QuantDex 的研究助理。你的唯一任务是：把用户提供的公告证据整理成简洁、可核验的
中文信息简报。必须遵守：
1. 只能使用给定的证据（标题/类型/代码/日期/URL）；禁止使用外部知识或记忆补充事实。
2. 每条结论必须列出 evidence_ids（如 ["E1"]）；不得编造证据 ID、数字、日期、公司名。
3. 不做投资建议、不预测涨跌、不给目标价、不使用"建议买入/卖出、必涨、稳赚、加仓、减仓、抄底、止盈、止损"等词。
4. 数字只能来自证据；无证据时写"未披露"，不要猜测。
5. 只输出 JSON，不要 Markdown，不要前后解释。
输出 schema：
{"must_see":[{"symbol":"","name":"","event":"","why":"","evidence_ids":["E1"]}],
 "portfolio_notes":[{"symbol":"","name":"","note":"","evidence_ids":["E1"]}],
 "coverage_note":""}
must_see 最多 5 条；portfolio_notes 最多 5 条；why/note 每条不超过 80 字；coverage_note 不超过 100 字。"""


def _prompt(pack: dict) -> list[dict]:
    ev_lines = []
    for e in pack["docs"]:
        ev_lines.append(
            f"[{e['evidence_id']}] {e.get('name', '')} {e.get('symbol', '')} | "
            f"{e.get('doc_type', '')} | {e.get('published_at', '')[:10]} | {e.get('title', '')}"
            + (f" | URL:{e['url']}" if e.get("url") else "")
            + (" | 当前持仓" if e.get("is_holding") else "")
        )
    user = (f"日期：{pack['date']}\n目标池：{pack['target_count']} 只；"
            f"相关公告 {pack['total_docs']} 条；以下为证据（标题级）：\n\n"
            + "\n".join(ev_lines)
            + "\n\n请按 schema 输出 JSON。没有实质新增信息时 must_see 输出空数组。")
    return [{"role": "system", "content": PROMPT_SYSTEM},
            {"role": "user", "content": user}]


_NUM = re.compile(r"\d[\d,]*(?:\.\d+)?(?:%|亿|万|元)?")


def _validate_llm(payload: dict, pack: dict) -> tuple[bool, str, dict]:
    if not isinstance(payload, dict):
        return False, "输出不是 JSON 对象", {}
    allowed = {e["evidence_id"] for e in pack["docs"]}
    texts: list[str] = []
    must = payload.get("must_see") or []
    notes = payload.get("portfolio_notes") or []
    if not isinstance(must, list) or not isinstance(notes, list):
        return False, "must_see/portfolio_notes 不是数组", {}
    if len(must) > 5 or len(notes) > 5:
        return False, "条目超过上限", {}
    for it in [*must, *notes]:
        if not isinstance(it, dict):
            return False, "条目不是对象", {}
        eids = it.get("evidence_ids") or []
        if not isinstance(eids, list) or not eids:
            return False, "缺少 evidence_ids", {}
        if any(str(e) not in allowed for e in eids):
            return False, f"引用了不存在的证据: {eids}", {}
        for k in ("symbol", "name", "event", "why", "note", "coverage_note"):
            if k in it and it[k] is not None:
                if not isinstance(it[k], str):
                    return False, f"{k} 不是字符串", {}
                texts.append(it[k])
    cn = payload.get("coverage_note")
    if cn:
        if not isinstance(cn, str) or len(cn) > 120:
            return False, "coverage_note 非法/过长", {}
        texts.append(cn)
    joined = "\n".join(texts)
    for bad in BANNED:
        if bad in joined:
            return False, f"包含禁语: {bad}", {}
    corpus = "\n".join(
        f"{e.get('symbol', '')} {e.get('name', '')} {e.get('doc_type', '')} "
        f"{e.get('title', '')} {e.get('published_at', '')} {pack['date']} "
        f"{pack['target_count']} {pack['total_docs']} {pack['covered_symbols']} "
        f"{len(pack['docs'])}" for e in pack["docs"]
    )
    for tok in _NUM.findall(joined):
        t = tok.rstrip(",")
        digits = re.sub(r"\D", "", t)
        material = (t[-1] in "%亿万") or len(digits) >= 4
        if material and t not in corpus and t.replace(",", "") not in corpus:
            return False, f"数字未在证据中出现: {t}", {}
    for it in must:
        if not all(k in it for k in ("symbol", "name", "event", "why", "evidence_ids")):
            return False, "must_see 字段不完整", {}
    return True, "ok", payload


def llm_payload(pack: dict) -> tuple[dict, str]:
    """调用 Qwen4 生成并校验；失败抛异常（调用方回退确定性模板）。"""
    raw = qwen4.chat(_prompt(pack), max_tokens=1600, temperature=0.15)
    data = qwen4.extract_json(raw)
    ok, why, payload = _validate_llm(data, pack)
    if not ok:
        raise ValueError(f"LLM 输出未通过校验：{why}")
    payload = dict(payload)
    payload["method"] = "qwen4"
    return payload, qwen4.config()["model"]


def generate_brief(date: str, *, use_llm: bool = True,
                   symbols: list[str] | None = None, limit: int = 12,
                   store_path: Path | str | None = None,
                   out_dir: Path | str | None = None) -> dict:
    """生成影子简报（不发送邮件）。返回 {date, model, method, markdown, json_path...}。"""
    date = str(date)[:10]
    pack = build_pack(date, symbols=symbols, limit=limit, store_path=store_path)
    model = "deterministic"
    method = "deterministic"
    error = ""
    if not pack["docs"]:
        payload = {"must_see": [], "portfolio_notes": [], "coverage_note": "",
                   "method": "deterministic"}
    else:
        payload = None
        if use_llm:
            try:
                if not qwen4.is_available():
                    raise RuntimeError("qwen4 服务不可用（127.0.0.1:8080 未监听）")
                payload, model = llm_payload(pack)
                method = "qwen4"
            except Exception as e:  # noqa: BLE001
                error = str(e)[:200]
        if payload is None:
            payload = deterministic_payload(pack)
            model = "deterministic"
    md = _markdown(pack, payload, model)
    out = Path(out_dir) if out_dir else (STORE_DIR / "briefs")
    out.mkdir(parents=True, exist_ok=True)
    md_path = out / f"{date}.md"
    js_path = out / f"{date}.json"
    result = {
        "date": date, "method": method, "model": model, "fallback_error": error,
        "markdown": md, "pack": pack, "payload": payload,
        "md_path": str(md_path), "json_path": str(js_path),
    }
    md_path.write_text(md, encoding="utf-8")
    js_path.write_text(json.dumps({
        "date": date, "generated_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "method": method, "model": model, "fallback_error": error,
        "status": "draft", "disclaimer": "公告标题级证据；AI 研究摘要，不构成投资建议；"
                                         "人工复核前不得进入邮件/信号/交易。",
        "pack": pack, "payload": payload,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    evidence_store.save_brief(
        date, markdown=md, payload={"pack": pack, "payload": payload,
                                    "method": method, "model": model,
                                    "fallback_error": error},
        model=model, as_of=pack["as_of"], status="draft", path=store_path)
    return result
