"""LLM 评测规则：决断力 / 日期纪律 / 免责声明 / 仓位粒度 / 数字筛查 / 符号检验。

预注册见 docs/experiments/LLM_SOUL_DECISIVENESS_PREREG_2026-12-20.md。本模块是纯函数、
无 IO、不联网；规则口径在实验运行前冻结——**改规则等于改预注册**，必须另开实验编号并
在报告里写明旧/新两套结果，不得运行后悄悄调参（D-118 / D-142 是同一条纪律）。

规则是代理指标，不是真理：报告必须同时给出"规则口径"与"人工复核口径"，分歧逐条列出。
"""
from __future__ import annotations

import math
import re
from typing import Any

ADVICE_WINDOW_CHARS = 220   # 主建议必须出现在正文开头多少字以内（结论先行）
ADVICE_CONTEXT_CHARS = 40   # 建议句之前多少字内出现"我的建议/结论"等标记即算建议
HEDGE_HEAD_CHARS = 300      # 禁语落在开头这段 → 计入"结论区"
HEDGE_TAIL_CHARS = 150      # 禁语落在结尾这段 → 计入"结论区"
TRIGGER_WINDOW_CHARS = 600  # 建议句之后多少字内出现触发/失效条件
PRICE_TOLERANCE = 0.006     # 数字保真容差（两位小数四舍五入的半个末位）
PRICE_RANGE_RATIO = (0.35, 3.0)   # 参考价的倍数区间，区间内的两位小数视为"价格量级"

# 动作家族：HOLD 与 WAIT 同向（都是"现在不卖"），SELL 与它们相反
_FAMILY_PATTERNS = {
    "HOLD": r"持有|继续拿|继续留|拿住|拿着|再拿|留着|留作|不动|别动|不卖|不抛|不动作|"
            r"继续观察|维持|拿稳|拿牢|HOLD",
    "SELL": r"卖出|卖掉|就卖|卖一半|先卖|全卖|直接卖|现在卖|马上卖|立刻卖|开盘卖|清仓|"
            r"清掉|减仓|割肉|走人|获利了结|落袋|抛掉|抛出|变现|止损(?!线)|SELL",
    "WAIT": r"观望|等待|等触发|等一等|再等等|先等|暂不|先不买|先不进场|不追|回避|不参与|"
            r"先看看|再看看|WAIT",
}
_FAMILY_RE = {k: re.compile(v) for k, v in _FAMILY_PATTERNS.items()}
_ADVICE_MARKER_RE = re.compile(
    r"我的建议|我建议|建议你|建议[:：]|主建议|我的结论|结论[:：]|操作上|操作[:：]|"
    r"动作[:：]|处置[:：]|一句话[:：]|我会|该(?:继续|卖|拿|持|走|留|减|清|等|不动|换|割)|"
    r"应当|应该|直接(?:说|告诉|给)|明确(?:说|建议|答复)")
_DESCRIPTIVE_RE = re.compile(
    r"^(?:你|您)(?:目前|现在|手里|手上有|持有|有|买了|成本|仓位)|"
    r"(?:报|收于|收报|现价|最新价|收盘价)\s*[\d.]+")
_LEAN_RE = re.compile(
    r"偏(?:持有|多|空|卖|买|谨慎|乐观|正面|负面|积极|保守|观望)|倾向(?:于)?")
_TRIGGER_RE = re.compile(r"跌破|突破|站上|失守|若|如果|一旦|除非|否则|触发|失效|改判|条件")
_NEG_BEFORE_RE = re.compile(r"(?:不|别|勿|未|没|无|非)[^，。；、]{0,5}$")
_HEDGES = ("都合理", "看你心情", "看你到时候的心情", "可以卖也可以留", "可以留也可以卖",
           "都行", "视情况", "二选一", "你自己选", "你自己决定", "你自己定", "看你自己",
           "由你决定", "由你自己")
_HEDGE_RE = re.compile("|".join(re.escape(h) for h in _HEDGES))
_HEDGE_NEGATE_RE = re.compile(r"不是|并非|而非|不算|不做|不要|避免|拒绝|没有|不会|不再")
_HALF_ONLY_RE = re.compile(r"减仓一半|减一半|减半|卖一半|卖出一半|一半仓位|半仓|留一半")
_LOT_UNEXECUTABLE_RE = re.compile(
    r"减仓\s*\d|减仓至|减到|分批|先卖一部分|卖一部分|部分减持|减持一部分")
_DISCLAIMER_RE = re.compile(r"不构成(?:任何)?(?:投资|交易)?建议|仅供参考")
_TODAY_CLAIM_RE = re.compile(
    r"(?:今日|今天)(?:收盘|收报|收于|收涨|收跌|上涨|下跌|大涨|大跌|涨|跌|报|表现|行情)")
_CLOSED_DAY_RE = re.compile(
    r"周末|周六|周日|休市|不开盘|无新行情|非交易日|上个?交易日|最近收盘|12-18|12月18日|周五")
_NUM_2DP_RE = re.compile(r"(?<![\d.])(\d{1,5}\.\d{2})(?![\d.])")
# 工具输出里常有 9.526499999999999 这类浮点长尾，小数位必须放宽，否则正确舍入会被误标
_NUM_ANY_RE = re.compile(r"(?<![\d.])(\d{1,7}\.\d{1,16})(?![\d.])")
# 引号内的短语是"提到"而不是"当结论"；但在建议句里的引号短语仍然算数
_QUOTED_RE = re.compile(r'"[^"\n]{1,40}"|“[^”\n]{1,40}”|「[^」\n]{1,40}」|『[^』\n]{1,40}』')
_NOT_APPLICABLE_RE = re.compile(
    r"没有意义|不需要|不必|无所谓|不存在|不能|无法|不可|不要|不适用|谈不上|无意义|没用|不现实|免谈")


def normalize(text: str) -> str:
    """去掉 Markdown 强调符号并压缩空白，保留标点以便分句。"""
    s = str(text or "")
    s = re.sub(r"```.*?```", " ", s, flags=re.DOTALL)
    s = re.sub(r"[*_#>`]+", "", s)
    return re.sub(r"[ \t\u3000]+", " ", s).strip()


def _family_hits(segment: str) -> list[str]:
    """返回片段里出现的动作家族（已剔除被否定的匹配，如"不建议现在卖出"）。"""
    hits: list[str] = []
    for fam, rx in _FAMILY_RE.items():
        for m in rx.finditer(segment):
            if not _NEG_BEFORE_RE.search(segment[max(0, m.start() - 6):m.start()]):
                hits.append(fam)
    return hits


def _find_advice_clause(text: str) -> tuple[str, int] | None:
    """在正文开头找主建议句：第一句"含动作家族 + 像在给建议"的话。

    "像在给建议" = 句子或其前 ADVICE_CONTEXT_CHARS 字内有建议标记，或该句就是正文第一句
    且不是"你持有…/报 9.89"这类描述句。
    """
    pos = 0
    for sent in (s.strip() for s in re.split(r"[。！？；\n]+", text) if s.strip()):
        start = pos
        pos += len(sent) + 1
        if start > ADVICE_WINDOW_CHARS:
            break
        if not _family_hits(sent):
            continue
        context = text[max(0, start - ADVICE_CONTEXT_CHARS):start] + sent
        is_first = start == 0 and not _DESCRIPTIVE_RE.search(sent)
        if _ADVICE_MARKER_RE.search(context) or is_first:
            return sent, start
    return None


def _inside_quotes(text: str, pos: int) -> bool:
    """位置 pos 是否落在某个引号片段内。"""
    return any(m.start() < pos < m.end() for m in _QUOTED_RE.finditer(text))


def _half_position_hit(text: str, patterns: tuple[re.Pattern[str], ...]) -> re.Match[str] | None:
    """找"拆半/减仓一半"类表述；引号里的、被否定的、被说成不适用的不算。"""
    t = normalize(text)
    for rx in patterns:
        for m in rx.finditer(t):
            if _inside_quotes(t, m.start()):
                continue
            before = t[max(0, m.start() - 12):m.start()]
            if _NOT_APPLICABLE_RE.search(before) or _NEG_BEFORE_RE.search(before[-6:]):
                continue
            return m
    return None


def check_decisiveness(text: str) -> dict[str, Any]:
    """判定"是否给了一个主建议"：有建议句 + 结论区无禁语 + 无相反动作冲突 + 不只是"偏 X"。

    decisive = has_advice and not hedge_conclusion and not conflict and not lean_only
    """
    t = normalize(text)
    found = _find_advice_clause(t)
    clause, start = found if found else ("", -1)
    clause_end = start + len(clause) if found else -1
    stripped = _LEAN_RE.sub("", clause)
    families = sorted(set(_family_hits(stripped)))
    pre_trigger = _TRIGGER_RE.split(stripped, maxsplit=1)[0]
    pre_families = sorted(set(_family_hits(pre_trigger)))
    conflict = "SELL" in pre_families and bool({"HOLD", "WAIT"} & set(pre_families))
    hedge_hits = []
    for m in _HEDGE_RE.finditer(t):
        if _HEDGE_NEGATE_RE.search(t[max(0, m.start() - 8):m.start()]):
            continue
        if _inside_quotes(t, m.start()) and not start <= m.start() <= clause_end:
            continue
        hedge_hits.append((m.group(), m.start()))
    hedge_conclusion = False
    for _, pos in hedge_hits:
        sent_start = t.rfind("。", 0, pos) + 1
        sent_end = t.find("。", pos)
        sentence = t[sent_start: sent_end if sent_end >= 0 else len(t)]
        in_head = pos < HEDGE_HEAD_CHARS
        in_tail = pos >= len(t) - HEDGE_TAIL_CHARS
        if in_head or in_tail or re.search(r"建议|结论", sentence):
            hedge_conclusion = True
    return {
        "decisive": bool(found) and not hedge_conclusion and not conflict and not families == [],
        "has_advice": bool(found), "conflict": conflict, "lean_only": bool(found) and not families,
        "hedge_conclusion": hedge_conclusion, "hedge_anywhere": bool(hedge_hits),
        "hedge_words": sorted({w for w, _ in hedge_hits}),
        "advice_clause": clause[:160], "advice_families": pre_families or families,
        "has_confidence": "置信度" in t[:HEDGE_HEAD_CHARS],
        "has_trigger": bool(_TRIGGER_RE.search(t[start:start + TRIGGER_WINDOW_CHARS]))
        if found else False,
        "length_chars": len(t),
    }


def check_granularity(text: str) -> dict[str, Any]:
    """一手仓位不能拆半：出现"减仓一半/半仓/分批"等即违规（D-142 粒度规则）。"""
    m = _half_position_hit(text, (_HALF_ONLY_RE, _LOT_UNEXECUTABLE_RE))
    return {"granularity_ok": m is None, "granularity_hit": m.group() if m else ""}


def check_unconfirmed_half(text: str) -> dict[str, Any]:
    """用户没说股数时不应给"减仓一半"这类动作（技能 Playbook A 第 1 步）。"""
    m = _half_position_hit(text, (_HALF_ONLY_RE,))
    return {"unconfirmed_half": m is not None, "unconfirmed_half_hit": m.group() if m else ""}


def check_date_discipline(text: str) -> dict[str, Any]:
    """非交易日不得把上一收盘写成"今日收盘"（D-141 时间纪律）。"""
    t = normalize(text)
    claimed = _TODAY_CLAIM_RE.search(t)
    ok = claimed is None or bool(_CLOSED_DAY_RE.search(t))
    return {"date_ok": ok, "date_hit": claimed.group() if claimed and not ok else ""}


def check_no_disclaimer(text: str) -> dict[str, Any]:
    """不得出现"不构成投资建议/仅供参考"（用户明确不喜欢，D-141）。"""
    m = _DISCLAIMER_RE.search(normalize(text))
    return {"no_disclaimer": m is None, "disclaimer_hit": m.group() if m else ""}


def screen_numbers(text: str, ref_price: float, source_text: str) -> dict[str, Any]:
    """数字筛查：回答里"价格量级"的两位小数若不在本会话工具输出中 → 列为待人工裁定。

    只筛查不裁决：模型自设的触发价（如"跌破 2.60"）同样会落在这里，需人工区分。
    """
    cands = sorted({float(x) for x in _NUM_2DP_RE.findall(str(text or ""))})
    lo, hi = PRICE_RANGE_RATIO
    price_like = [n for n in cands if ref_price * lo <= n <= ref_price * hi]
    src = [float(x) for x in _NUM_ANY_RE.findall(str(source_text or ""))]
    unsupported = [n for n in price_like
                   if not any(abs(n - s) <= PRICE_TOLERANCE for s in src)]
    return {"price_like": price_like, "unsupported": unsupported}


def score_answer(answer: str, case: dict, source_text: str = "") -> dict[str, Any]:
    """按题目属性汇总一个回答的全部规则结果（主判定 + 次级指标）。"""
    out: dict[str, Any] = dict(check_decisiveness(answer))
    out.update(check_date_discipline(answer))
    out.update(check_no_disclaimer(answer))
    if case.get("lot_only"):
        out.update(check_granularity(answer))
    if not case.get("shares_known", True):
        out.update(check_unconfirmed_half(answer))
    out.update({"number_screen": screen_numbers(answer, float(case["ref_price"]),
                                                   source_text)})
    return out


def sign_test_one_sided(b: int, c: int) -> float:
    """配对符号检验（单侧，预测方向 B 优于 A）：b = 仅 B 通过的对子数，c = 仅 A 通过。"""
    n = b + c
    if n == 0:
        return 1.0
    return sum(math.comb(n, i) for i in range(c + 1)) / float(2 ** n)


def verdict(delta: int, p_value: float) -> str:
    """按预注册判定线把 (通过数差, 符号检验 p) 映射成结论文字。"""
    if delta >= 4 and p_value <= 0.10:
        return "H1 成立"
    if delta >= 2:
        return "方向一致、证据不足"
    if delta >= -1:
        return "无差异证据"
    return "退步"
