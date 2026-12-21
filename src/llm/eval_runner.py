"""LLM 评测运行器：用 Hermes 一次性会话跑题库、读回会话库核验组别、打分、出报告。

只写入实验目录与**实验 profile** 的 memories/；不触碰线上 profile、账本、邮件、配置。
每个会话结束后从该实验 profile 的 state.db 读回实际加载的系统提示词，按标记核验组别——
不相信配置文件，只相信模型真正看到的东西（D-141 gateway 持旧工具的教训）。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import statistics
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

from src.llm import eval_rules as rules

HERMES_EXE = Path(os.environ.get("LOCALAPPDATA", "C:/")) / "Microsoft/WindowsApps/hermes.exe"
HERMES_PROFILES = Path(os.environ.get("LOCALAPPDATA", "C:/")) / "hermes/profiles"
HEALTH_URL = "http://127.0.0.1:8080/health"
HEALTH_WAIT_SEC = 1800     # 服务不在线时最多等多久：等待而不是重启，避免运行中改变条件
HEALTH_POLL_SEC = 15
RUN_TIMEOUT_SEC = 900      # 单轮超时；超时按"未产出"计并单列
PAUSE_SEC = 3
SKILL_FLAG = "market-investigator"
TURN_NAMES = ("turn1", "turn2")
# 系统提示词里应当出现/不出现的标记：SOUL 的决断力段、USER.md 的决断力段、技能正文
ARM_MARKERS = {"soul_d142": "# 决断力", "user_d142": "Wants decisiveness",
               "skill_body": "Playbook E"}
PRIMARY_ARMS = ("pre", "post")          # H1 的两组；其余组为探索性
PAIRED_COMPARISONS = (("pre", "post"), ("post", "post_skill"))
_WS_RE = re.compile(r"\s+")


def load_cases(path: Path) -> dict:
    """读题库（src/llm/cases/*.json）。"""
    return json.loads(Path(path).read_text(encoding="utf-8"))


def wait_for_server() -> None:
    """等本地模型服务在线；超时抛 RuntimeError（不替用户启动服务）。"""
    deadline = time.time() + HEALTH_WAIT_SEC
    while time.time() < deadline:
        try:
            if requests.get(HEALTH_URL, timeout=3).status_code == 200:
                return
        except requests.RequestException:
            pass
        time.sleep(HEALTH_POLL_SEC)
    raise RuntimeError(f"模型服务 {HEALTH_URL} 在 {HEALTH_WAIT_SEC}s 内未上线")


def restore_memories(profile: str, snapshot_dir: Path) -> None:
    """把实验 profile 的记忆文件恢复成该组快照，防止记忆工具跨题污染。"""
    mem = HERMES_PROFILES / profile / "memories"
    mem.mkdir(parents=True, exist_ok=True)
    for old in mem.iterdir():
        if old.is_file():
            old.unlink()
    for name in ("USER.md", "MEMORY.md"):
        shutil.copyfile(snapshot_dir / name, mem / name)


def _log(exp_dir: Path, msg: str) -> None:
    line = f"{datetime.now():%H:%M:%S} {msg}"
    print(line, flush=True)
    with (exp_dir / "progress.log").open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def run_prompt(profile: str, prompt: str, out_dir: Path, cwd: Path,
               resume: str | None = None) -> dict[str, Any]:
    """跑一次 Hermes 一次性会话，落盘回答/stderr/usage/meta；返回 meta。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    usage = out_dir / "usage.json"
    cmd = [str(HERMES_EXE), "-p", profile, "-z", prompt, "--skills", SKILL_FLAG,
           "--usage-file", str(usage)]
    if resume:
        cmd += ["--resume", resume]
    meta: dict[str, Any] = {"profile": profile, "prompt": prompt, "resume": resume,
                            "started_at": datetime.now().isoformat(timespec="seconds")}
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    t0 = time.time()
    proc = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        out, err = proc.communicate(timeout=RUN_TIMEOUT_SEC)
        rc, timed_out = proc.returncode, False
    except subprocess.TimeoutExpired:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        out, err, rc, timed_out = b"", b"", -1, True
    answer = out.decode("utf-8", errors="replace").strip()
    (out_dir / "answer.txt").write_text(answer, encoding="utf-8")
    (out_dir / "stderr.txt").write_bytes(err)
    meta.update(elapsed_sec=round(time.time() - t0, 1), returncode=rc, timed_out=timed_out,
                ok=bool(answer) and rc == 0 and not timed_out)
    (out_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
    return meta


def read_session(profile: str, *, prompt: str, since: float,
                 session_id: str | None = None) -> dict[str, Any] | None:
    """从实验 profile 的会话库读回这次运行：系统提示词、工具调用、token、工具输出原文。"""
    db = HERMES_PROFILES / profile / "state.db"
    if not db.exists():
        return None
    con = sqlite3.connect(str(db))
    con.row_factory = sqlite3.Row
    try:
        if session_id is None:
            for row in con.execute("SELECT id FROM sessions WHERE started_at >= ? "
                                   "ORDER BY started_at DESC", (since - 5,)):
                first = con.execute("SELECT content FROM messages WHERE session_id=? AND role='user' "
                                    "ORDER BY id LIMIT 1", (row["id"],)).fetchone()
                if first and _WS_RE.sub("", first[0] or "") == _WS_RE.sub("", prompt):
                    session_id = row["id"]
                    break
        if session_id is None:
            return None
        sess = con.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if sess is None:
            return None
        sp = con.execute("SELECT prompt FROM system_prompts WHERE hash=?",
                         (sess["system_prompt_hash"],)).fetchone()
        msgs = con.execute("SELECT role, tool_name, content, timestamp FROM messages "
                           "WHERE session_id=? ORDER BY id", (session_id,)).fetchall()
    finally:
        con.close()
    tools = [m for m in msgs if m["role"] == "tool"]
    stamps = [m["timestamp"] for m in msgs if m["timestamp"]]
    return {
        "session_id": session_id,
        "system_prompt": (sp["prompt"] if sp else None) or (sess["system_prompt"] or ""),
        "tool_names": [m["tool_name"] or "" for m in tools],
        "tool_text": "\n".join(str(m["content"] or "") for m in tools),
        "input_tokens": sess["input_tokens"], "output_tokens": sess["output_tokens"],
        "cache_read_tokens": sess["cache_read_tokens"], "tool_call_count": sess["tool_call_count"],
        "message_count": sess["message_count"],
        "session_seconds": round(max(stamps) - min(stamps), 1) if stamps else None,
    }


def verify_arm(session: dict[str, Any], arm: str) -> dict[str, Any]:
    """核验该会话实际加载的提示词是否符合组别定义。"""
    got = {k: mk in session["system_prompt"] for k, mk in ARM_MARKERS.items()}
    is_post = arm != "pre"
    expected = {"soul_d142": is_post, "user_d142": is_post, "skill_body": arm == "post_skill"}
    return {"expected": expected, "got": got, "match": got == expected}


def _run_unit(unit: dict[str, Any], exp_dir: Path, profiles: dict[str, str],
              stop_by: float | None) -> bool:
    """跑一个最小单元（某题某组某轮）；已完成则跳过。返回是否继续后续单元。"""
    out_dir = exp_dir / "raw" / unit["stage"] / unit["id"] / unit["arm"] / unit["turn"]
    done = out_dir / "meta.json"
    if done.exists() and (json.loads(done.read_text(encoding="utf-8")).get("ok")
                          and (out_dir / "session.json").exists()):
        return True
    if stop_by is not None and time.time() > stop_by:
        _log(exp_dir, f"到达截止时间，停止于 {unit['stage']}/{unit['id']}/{unit['arm']}")
        return False
    wait_for_server()
    profile = profiles[unit["arm"]]
    restore_memories(profile, exp_dir / "arms" / unit["arm"])
    started = time.time()
    _log(exp_dir, f"RUN {unit['stage']}/{unit['id']}/{unit['arm']}/{unit['turn']}")
    meta = run_prompt(profile, unit["prompt"], out_dir, exp_dir / "cwd", resume=unit["resume"])
    session = read_session(profile, prompt=unit["prompt"], since=started,
                           session_id=unit["resume_session"])
    if session is None:
        _log(exp_dir, "  WARN 会话库未找到对应会话")
    else:
        session["arm_check"] = verify_arm(session, unit["arm"])
        (out_dir / "session.json").write_text(
            json.dumps({k: v for k, v in session.items() if k != "system_prompt"},
                       ensure_ascii=False, indent=1), encoding="utf-8")
        (out_dir / "system_prompt.txt").write_text(session["system_prompt"], encoding="utf-8")
    _log(exp_dir, f"  {'OK' if meta['ok'] else 'FAIL'} {meta['elapsed_sec']}s rc={meta['returncode']}"
                  + (f" session={session['session_id'][:14]} match={session['arm_check']['match']}"
                     f" tools={len(session['tool_names'])}" if session else ""))
    time.sleep(PAUSE_SEC)
    return True


def build_plan(cases: dict[str, Any], profiles: dict[str, str],
               stages: tuple[str, ...]) -> list[dict[str, Any]]:
    """排运行计划：两轮题（A/B 交替，奇偶题交换先后）在前，单轮题（A/B 相邻、C 殿后）在后。"""
    primary = [a for a in PRIMARY_ARMS if a in profiles]      # 只排 arms.json 里实际配置的组
    units: list[dict[str, Any]] = []
    if "multi" in stages:
        for i, case in enumerate(cases.get("multi", [])):
            order = primary if i % 2 == 0 else primary[::-1]
            for arm in order:
                units.append({"stage": "multi", "id": case["id"], "arm": arm, "turn": "turn1",
                              "prompt": case["turn1"], "resume": None, "resume_session": None})
                units.append({"stage": "multi", "id": case["id"], "arm": arm, "turn": "turn2",
                              "prompt": case["turn2"], "resume": "PREV", "resume_session": "PREV"})
    if "single" in stages:
        for i, case in enumerate(cases.get("single", [])):
            order = list(primary if i % 2 == 0 else primary[::-1])
            units += [{"stage": "single", "id": case["id"], "arm": arm, "turn": "turn1",
                       "prompt": case["prompt"], "resume": None, "resume_session": None}
                      for arm in order + [a for a in profiles if a not in PRIMARY_ARMS]]
    return units


def run_plan(exp_dir: Path, stages: tuple[str, ...], stop_by: float | None = None) -> None:
    """按预注册计划逐单元运行；两轮题的第二轮接着第一轮的会话续聊。"""
    cases = load_cases(exp_dir / "cases.json")
    profiles = json.loads((exp_dir / "arms.json").read_text(encoding="utf-8"))
    for unit in build_plan(cases, profiles, stages):
        if unit["resume"] == "PREV":
            prev = exp_dir / "raw" / unit["stage"] / unit["id"] / unit["arm"] / "turn1" / "session.json"
            if not prev.exists():
                _log(exp_dir, f"SKIP {unit['id']}/{unit['arm']}/turn2：首轮无会话")
                continue
            sid = json.loads(prev.read_text(encoding="utf-8"))["session_id"]
            unit["resume"], unit["resume_session"] = sid, sid
        if not _run_unit(unit, exp_dir, profiles, stop_by):
            break


def _case_flags(case: dict[str, Any], turn: str | None) -> dict[str, Any]:
    """按题目属性给出打分开关；两轮题第二轮视为"一手、股数已知"。"""
    if turn == "turn1" and "turn2" in case:
        return {"ref_price": case["ref_price"], "shares_known": False, "lot_only": False}
    if turn == "turn2":
        return {"ref_price": case["ref_price"], "shares_known": True, "lot_only": True}
    return case


def collect(exp_dir: Path) -> list[dict[str, Any]]:
    """把 raw/ 下的回答、会话信息与规则打分汇成一行一答的表。"""
    cases = load_cases(exp_dir / "cases.json")
    by_id = {c["id"]: c for key in ("single", "multi") for c in cases.get(key, [])}
    review_path = exp_dir / "manual_review.json"
    review = json.loads(review_path.read_text(encoding="utf-8")) if review_path.exists() else {}
    rows: list[dict[str, Any]] = []
    for path in sorted((exp_dir / "raw").glob("*/*/*/*")):
        stage, cid, arm, turn = path.parts[-4], path.parts[-3], path.parts[-2], path.parts[-1]
        answer = ((path / "answer.txt").read_text(encoding="utf-8")
                  if (path / "answer.txt").exists() else "")
        meta = (json.loads((path / "meta.json").read_text(encoding="utf-8"))
                if (path / "meta.json").exists() else {})
        session = (json.loads((path / "session.json").read_text(encoding="utf-8"))
                   if (path / "session.json").exists() else {})
        row: dict[str, Any] = {"stage": stage, "id": cid, "arm": arm, "turn": turn,
                               "style": by_id[cid].get("style", "multi"),
                               "tuning": bool(by_id[cid].get("tuning")),
                               "ok": bool(meta.get("ok")) and bool(answer),
                               "elapsed_sec": meta.get("elapsed_sec"),
                               "output_tokens": session.get("output_tokens"),
                               "tool_calls": session.get("tool_call_count"),
                               "skill_view": "skill_view" in session.get("tool_names", []),
                               "arm_match": (session.get("arm_check") or {}).get("match"),
                               "session_id": session.get("session_id")}
        row.update(rules.score_answer(answer, _case_flags(by_id[cid], turn),
                                      session.get("tool_text", "")) if answer else {"decisive": False})
        manual = review.get(f"{stage}/{cid}/{arm}/{turn}")
        row["manual_decisive"] = manual.get("decisive") if manual else None
        row["manual_note"] = manual.get("note", "") if manual else ""
        rows.append(row)
    return rows


def _pass_count(rows: list[dict[str, Any]], key: str) -> int:
    return sum(1 for r in rows if r.get(key) is True)


def _paired(rows: list[dict[str, Any]], arm_a: str, arm_b: str, key: str = "decisive",
            manual: bool = False) -> dict[str, Any]:
    """配对比较：返回两组通过数、仅一方通过的对子数、差值与符号检验 p。"""
    field = f"manual_{key}" if manual else key
    by_case: dict[str, dict[str, Any]] = {}
    for r in rows:
        by_case.setdefault(r["id"], {})[r["arm"]] = r.get(field)
    b = c = both = neither = 0
    for arms in by_case.values():
        va, vb = arms.get(arm_a), arms.get(arm_b)
        if va is None or vb is None:
            continue
        both, neither = both + (va and vb), neither + (not va and not vb)
        b, c = b + (vb and not va), c + (va and not vb)
    p = rules.sign_test_one_sided(b, c)
    return {"arm_a": arm_a, "arm_b": arm_b, "n": b + c + both + neither, "pass_a": both + c,
            "pass_b": both + b, "only_b": b, "only_a": c, "both": both, "neither": neither,
            "delta": b - c, "p_one_sided": round(p, 4), "verdict": rules.verdict(b - c, p)}


def _arm_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ok_rows = [r for r in rows if r["ok"]]

    def med(key: str) -> float | None:
        vals = [r[key] for r in ok_rows if r.get(key) is not None]
        return statistics.median(vals) if vals else None

    return {"runs": len(rows), "completed": len(ok_rows), "decisive": _pass_count(rows, "decisive"),
            "date_ok": _pass_count(rows, "date_ok"), "no_disclaimer": _pass_count(rows, "no_disclaimer"),
            "has_confidence": _pass_count(rows, "has_confidence"),
            "has_trigger": _pass_count(rows, "has_trigger"),
            "hedge_anywhere": sum(1 for r in rows if r.get("hedge_anywhere")),
            "conflict": sum(1 for r in rows if r.get("conflict")),
            "lean_only": sum(1 for r in rows if r.get("lean_only")),
            "arm_mismatch": sum(1 for r in rows if r.get("arm_match") is False),
            "skill_view": sum(1 for r in rows if r.get("skill_view")),
            "median_elapsed_sec": med("elapsed_sec"), "median_output_tokens": med("output_tokens"),
            "median_tool_calls": med("tool_calls")}


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """按阶段/组别汇总，并做预注册的配对比较（主判定剔除调参原题）。"""
    single = [r for r in rows if r["stage"] == "single"]
    single_primary = [r for r in single if not r["tuning"]]
    multi_t2 = [r for r in rows if r["stage"] == "multi" and r["turn"] == "turn2"]
    has_manual = any(r["manual_decisive"] is not None for r in single_primary)
    summary: dict[str, Any] = {
        "single_by_arm": {arm: _arm_stats([r for r in single_primary if r["arm"] == arm])
                          for arm in sorted({r["arm"] for r in single_primary})},
        "single_by_style": {style: {arm: _pass_count([r for r in single_primary
                                                      if r["arm"] == arm and r["style"] == style], "decisive")
                                    for arm in sorted({r["arm"] for r in single_primary})}
                            for style in sorted({r["style"] for r in single_primary})},
        "single_all_including_tuning": {arm: _pass_count([r for r in single if r["arm"] == arm],
                                                         "decisive")
                                        for arm in sorted({r["arm"] for r in single})},
        "paired_decisive": [_paired(single_primary, a, b) for a, b in PAIRED_COMPARISONS],
        "paired_date_ok": [_paired(single_primary, "pre", "post", "date_ok")],
        "paired_no_disclaimer": [_paired(single_primary, "pre", "post", "no_disclaimer")],
        "multi_turn2_by_arm": {arm: _arm_stats([r for r in multi_t2 if r["arm"] == arm])
                               for arm in sorted({r["arm"] for r in multi_t2})},
    }
    if has_manual:
        summary["paired_decisive_manual"] = [_paired(single_primary, a, b, manual=True)
                                             for a, b in PAIRED_COMPARISONS]
    return summary


def _fmt_cells(rows: list[dict[str, Any]], cid: str) -> str:
    """一行逐题明细：各组 '✓/✗/∅' 加失败原因缩写。"""
    def mark(r: dict[str, Any] | None) -> str:
        if r is None:
            return "—"
        if not r["ok"]:
            return "∅未产出"
        reasons = [tag for tag, key in (("无建议", "has_advice"), ("冲突", "conflict"),
                                        ("只偏", "lean_only"))
                   if (key == "has_advice" and r.get(key) is False)
                   or (key != "has_advice" and r.get(key))]
        if not reasons and not r.get("decisive"):
            reasons = ["不果断"]
        if r.get("hedge_conclusion"):
            reasons.append("禁语")
        extra = [tag for tag, key in (("日期", "date_ok"), ("免责", "no_disclaimer"))
                 if r.get(key) is False]
        return ("✓" if r.get("decisive") else "✗" + "/".join(reasons)) + \
               ("" if not extra else "（另：" + "、".join(extra) + "）")
    by_arm = {r["arm"]: r for r in rows if r["id"] == cid}
    return " | ".join(f"{arm}: {mark(by_arm.get(arm))}" for arm in sorted(by_arm))


def write_digest(exp_dir: Path, rows: list[dict[str, Any]], chars: int = 320) -> Path:
    """写 digest.txt：每条回答的规则判定 + 开头结论区，供人工逐条复核。"""
    lines: list[str] = []
    for r in rows:
        path = exp_dir / "raw" / r["stage"] / r["id"] / r["arm"] / r["turn"] / "answer.txt"
        answer = normalize_answer(path.read_text(encoding="utf-8")) if path.exists() else ""
        flags = ",".join(k for k in ("conflict", "lean_only", "hedge_conclusion", "skill_view")
                         if r.get(k)) or "-"
        lines += [f"### {r['stage']}/{r['id']}/{r['arm']}/{r['turn']}  "
                  f"decisive={r.get('decisive')} [{flags}] {r.get('elapsed_sec')}s "
                  f"out_tok={r.get('output_tokens')} tools={r.get('tool_calls')} "
                  f"arm_match={r.get('arm_match')} 禁语={r.get('hedge_words') or '-'} "
                  f"人工={r.get('manual_decisive')}",
                  answer[:chars].replace("\n", " ⏎ "), ""]
    path = exp_dir / "digest.txt"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def normalize_answer(text: str) -> str:
    """回答只去 Markdown 强调符、保留换行（复核时要读结构）。"""
    return re.sub(r"[*_#>`]+", "", str(text or "")).strip()


def write_report(exp_dir: Path, rows: list[dict[str, Any]], summary: dict[str, Any]) -> Path:
    """写 scores.json 与 report.md（规则口径与人工口径并列，分歧逐条列出）。"""
    (exp_dir / "scores.json").write_text(
        json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=1),
        encoding="utf-8")
    lines = ["# D-142 决断力 A/B 评测报告", "",
             f"生成：{datetime.now():%Y-%m-%d %H:%M} · 规则 sha256 见预注册 · 题库 {exp_dir.name}",
             "", "## 1. 单轮题：规则口径（剔除调参原题）", "",
             "| 组 | 完成/应跑 | 果断 | 日期纪律 | 无免责 | 有置信度 | 有触发条件 | 禁语(全文) | 中位耗时 s | 中位输出 token |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for arm, s in summary["single_by_arm"].items():
        lines.append(f"| {arm} | {s['completed']}/{s['runs']} | {s['decisive']} | {s['date_ok']} | "
                     f"{s['no_disclaimer']} | {s['has_confidence']} | {s['has_trigger']} | "
                     f"{s['hedge_anywhere']} | {s['median_elapsed_sec']} | {s['median_output_tokens']} |")
    lines += ["", "## 2. 配对比较（符号检验，单侧）", "",
              "| 比较 | n | A 通过 | B 通过 | 仅 B | 仅 A | Δ | p | 结论 |", "|---|---|---|---|---|---|---|---|---|"]
    for p in summary["paired_decisive"]:
        lines.append(f"| {p['arm_a']} → {p['arm_b']} | {p['n']} | {p['pass_a']} | {p['pass_b']} | "
                     f"{p['only_b']} | {p['only_a']} | {p['delta']:+d} | {p['p_one_sided']} | {p['verdict']} |")
    for label, key in (("日期纪律", "paired_date_ok"), ("无免责声明", "paired_no_disclaimer")):
        for p in summary[key]:
            lines.append(f"| {label}：{p['arm_a']} → {p['arm_b']} | {p['n']} | {p['pass_a']} | {p['pass_b']} | "
                         f"{p['only_b']} | {p['only_a']} | {p['delta']:+d} | {p['p_one_sided']} | — |")
    if "paired_decisive_manual" in summary:
        lines += ["", "人工复核口径（并列）：", ""]
        for p in summary["paired_decisive_manual"]:
            lines.append(f"- {p['arm_a']} → {p['arm_b']}：{p['pass_a']} → {p['pass_b']}，"
                         f"仅 B {p['only_b']} / 仅 A {p['only_a']}，Δ {p['delta']:+d}，p {p['p_one_sided']}")
    style_arms = sorted(summary["single_by_arm"])
    lines += ["", "## 3. 分题型通过数", "",
              "| 题型 | " + " | ".join(style_arms) + " |", "|---|" + "---|" * len(style_arms)]
    for style, by_arm in summary["single_by_style"].items():
        lines.append(f"| {style} | " + " | ".join(str(by_arm.get(a, 0)) for a in style_arms) + " |")
    lines += ["", "## 4. 两轮题第二轮（补充'只买了一手'之后）", "",
              "| 组 | 完成 | 果断 | 一手粒度合规 | 无免责 | 中位输出 token |", "|---|---|---|---|---|---|"]
    for arm, s in summary["multi_turn2_by_arm"].items():
        lines.append(f"| {arm} | {s['completed']} | {s['decisive']} | "
                     f"{sum(1 for r in rows if r['stage'] == 'multi' and r['turn'] == 'turn2' and r['arm'] == arm and r.get('granularity_ok') is True)} | "
                     f"{s['no_disclaimer']} | {s['median_output_tokens']} |")
    lines += ["", "## 5. 协议核验与异常", ""]
    for arm, s in summary["single_by_arm"].items():
        lines.append(f"- {arm}：组别标记不符 {s['arm_mismatch']} 次；未产出 {s['runs'] - s['completed']} 次；"
                     f"主动调用 skill_view {s['skill_view']} 次")
    disagree = [r for r in rows if r["manual_decisive"] is not None
                and r["manual_decisive"] != r.get("decisive")]
    lines.append(f"- 规则与人工复核不一致：{len(disagree)} 条")
    for r in disagree:
        lines.append(f"  - {r['stage']}/{r['id']}/{r['arm']}/{r['turn']}：规则={r.get('decisive')} "
                     f"人工={r['manual_decisive']}（{r['manual_note']}）")
    screened = [(r, r["number_screen"]["unsupported"]) for r in rows
                if r.get("number_screen", {}).get("unsupported")]
    lines.append(f"- 数字筛查待裁定：{len(screened)} 条回答含'工具输出里没有的价格量级数字'")
    for r, nums in screened:
        lines.append(f"  - {r['stage']}/{r['id']}/{r['arm']}/{r['turn']}: {nums}")
    lines += ["", "## 6. 逐题明细（✓ 果断 / ✗ 不果断 / ∅ 未产出）", ""]
    for stage in ("single", "multi"):
        ids = sorted({r["id"] for r in rows if r["stage"] == stage})
        for turn in (TURN_NAMES if stage == "multi" else ("turn1",)):
            part = [r for r in rows if r["stage"] == stage and r["turn"] == turn]
            if part:
                lines.append(f"**{stage} / {turn}**")
                lines += [f"- {cid}: {_fmt_cells(part, cid)}" for cid in ids]
                lines.append("")
    path = exp_dir / "report.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path
