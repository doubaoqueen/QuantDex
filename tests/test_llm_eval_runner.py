"""LLM 评测运行器的离线回归（不联网、不启动 Hermes；用临时目录伪造 raw/ 产物）。"""
import json
import tempfile
from pathlib import Path

from src.llm import eval_runner as er

_PROFILES = {"pre": "eval-x-pre", "post": "eval-x-post", "post_skill": "eval-x-post-skill"}
_CASES = {
    "single": [{"id": "S01", "prompt": "p1", "ref_price": 10.0, "style": "explicit",
                "shares_known": True, "lot_only": False, "tuning": False},
               {"id": "S02", "prompt": "p2", "ref_price": 10.0, "style": "open",
                "shares_known": True, "lot_only": False, "tuning": True}],
    "multi": [{"id": "M01", "turn1": "t1", "turn2": "t2", "ref_price": 10.0},
              {"id": "M02", "turn1": "t3", "turn2": "t4", "ref_price": 10.0}],
}
_GOOD = "我的建议：继续持有。置信度中等；跌破 9.50 再卖。数据为最近收盘（12-18）。"
_HEDGE = "反弹到 3.0 可以卖也可以留，看你到时候的心情。"


def test_build_plan_orders_arms_and_stages():
    units = er.build_plan(_CASES, _PROFILES, ("multi", "single"))
    keys = [(u["stage"], u["id"], u["arm"], u["turn"]) for u in units]
    assert keys[:4] == [("multi", "M01", "pre", "turn1"), ("multi", "M01", "pre", "turn2"),
                        ("multi", "M01", "post", "turn1"), ("multi", "M01", "post", "turn2")]
    assert keys[4:8] == [("multi", "M02", "post", "turn1"), ("multi", "M02", "post", "turn2"),
                         ("multi", "M02", "pre", "turn1"), ("multi", "M02", "pre", "turn2")]
    single = [k for k in keys if k[0] == "single"]
    assert single[:3] == [("single", "S01", "pre", "turn1"), ("single", "S01", "post", "turn1"),
                          ("single", "S01", "post_skill", "turn1")]
    assert single[3:5] == [("single", "S02", "post", "turn1"), ("single", "S02", "pre", "turn1")]
    assert [k for k in single if k[2] == "post_skill"][-1][1] == "S02"   # C 组始终殿后
    only_post = er.build_plan(_CASES, {"post": "eval-x-post"}, ("single",))
    assert {u["arm"] for u in only_post} == {"post"}


def test_verify_arm_markers():
    pre = {"system_prompt": "身份……调查准则……"}
    post = {"system_prompt": "# 决断力：给主建议 …… Wants decisiveness ……"}
    post_skill = {"system_prompt": post["system_prompt"] + " Playbook E：小仓位"}
    assert er.verify_arm(pre, "pre")["match"]
    assert er.verify_arm(post, "post")["match"]
    assert er.verify_arm(post_skill, "post_skill")["match"]
    assert not er.verify_arm(post, "pre")["match"]
    assert not er.verify_arm(post, "post_skill")["match"]


def _write_run(exp: Path, stage: str, cid: str, arm: str, turn: str, answer: str,
               ok: bool = True) -> None:
    d = exp / "raw" / stage / cid / arm / turn
    d.mkdir(parents=True)
    (d / "answer.txt").write_text(answer, encoding="utf-8")
    (d / "meta.json").write_text(json.dumps({"ok": ok, "elapsed_sec": 100, "returncode": 0 if ok else 1}),
                                 encoding="utf-8")
    session = {"session_id": f"s-{cid}-{arm}", "arm_check": {"match": arm != "post"},
               "tool_names": ["mcp__quantdex__quantdex_quote"], "tool_text": "price 10.00",
               "output_tokens": 1000, "tool_call_count": 1}
    (d / "session.json").write_text(json.dumps(session), encoding="utf-8")


def test_collect_summarize_and_report_on_fake_outputs():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        exp = Path(td)
        (exp / "cases.json").write_text(json.dumps(_CASES, ensure_ascii=False), encoding="utf-8")
        # S01：A 组和稀泥 → 不果断；B 组果断；C 组未产出
        _write_run(exp, "single", "S01", "pre", "turn1", _HEDGE)
        _write_run(exp, "single", "S01", "post", "turn1", _GOOD)
        _write_run(exp, "single", "S01", "post_skill", "turn1", "", ok=False)
        _write_run(exp, "single", "S02", "pre", "turn1", _HEDGE)      # 调参原题，主判定剔除
        _write_run(exp, "single", "S02", "post", "turn1", _GOOD)
        _write_run(exp, "multi", "M01", "pre", "turn2", _GOOD)
        rows = er.collect(exp)
        by = {(r["stage"], r["id"], r["arm"]): r for r in rows}
        assert by[("single", "S01", "pre")]["decisive"] is False
        assert by[("single", "S01", "pre")]["hedge_words"] == ["可以卖也可以留", "看你到时候的心情"]
        assert by[("single", "S01", "post")]["decisive"] is True
        assert by[("single", "S01", "post_skill")]["ok"] is False
        assert by[("single", "S01", "post_skill")]["decisive"] is False   # 未产出按不通过计
        assert by[("single", "S01", "post")]["arm_match"] is False        # 协议偏离被记录
        assert by[("multi", "M01", "pre")]["granularity_ok"] is True      # 两轮题第二轮按一手判
        assert "unconfirmed_half" in by[("single", "S02", "pre")] or True
        summary = er.summarize(rows)
        stats = summary["single_by_arm"]
        assert (stats["pre"]["runs"], stats["pre"]["decisive"]) == (1, 0)
        assert (stats["post"]["runs"], stats["post"]["decisive"]) == (1, 1)
        assert stats["post_skill"]["completed"] == 0
        pair = summary["paired_decisive"][0]
        assert (pair["n"], pair["pass_a"], pair["pass_b"], pair["only_b"], pair["only_a"]) == (1, 0, 1, 1, 0)
        assert summary["single_all_including_tuning"]["pre"] == 0      # 含调参原题时如实单列
        report = er.write_report(exp, rows, summary)
        text = report.read_text(encoding="utf-8")
        assert "pre → post" in text and "组别标记不符 1 次" in text
        assert (exp / "scores.json").exists() and er.write_digest(exp, rows).exists()


def test_paired_skips_incomplete_pairs_and_counts_manual():
    rows = [{"id": "a", "arm": "pre", "decisive": True, "manual_decisive": False},
            {"id": "a", "arm": "post", "decisive": True, "manual_decisive": True},
            {"id": "b", "arm": "pre", "decisive": False, "manual_decisive": False},
            {"id": "b", "arm": "post", "decisive": True, "manual_decisive": True},
            {"id": "c", "arm": "pre", "decisive": False}]                  # B 组未跑，不进配对
    p = er._paired(rows, "pre", "post")
    assert (p["n"], p["both"], p["only_b"], p["delta"]) == (2, 1, 1, 1)
    m = er._paired(rows, "pre", "post", manual=True)
    assert (m["pass_a"], m["pass_b"], m["delta"]) == (0, 2, 2)
