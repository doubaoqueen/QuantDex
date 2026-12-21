"""79 号：LLM 提示词 A/B 评测编排（题库运行 / 打分 / 报告 / 冒烟）。

只做编排：逻辑全部在 src/llm/eval_rules.py（规则）与 src/llm/eval_runner.py（运行与报表）。
用法:
    python scripts/79_llm_eval.py prepare  --exp <实验目录> --cases src/llm/cases/decisiveness_d142.json
    python scripts/79_llm_eval.py run      --exp <实验目录> --stage multi,single [--stop-by 08:50]
    python scripts/79_llm_eval.py score    --exp <实验目录>      # 打分并出 report.md / scores.json
实验目录需有 arms.json（{"pre": "profile名", "post": ..., "post_skill": ...}）与
arms/<组>/{USER.md,MEMORY.md} 记忆快照；profile 必须是专用实验 profile，不得指向线上 profile。
预注册：docs/experiments/LLM_SOUL_DECISIVENESS_PREREG_2026-12-20.md
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.llm import eval_runner as runner  # noqa: E402

FORBIDDEN_PROFILES = ("quantdex", "default")   # 线上 profile 一律拒绝，防止误写到生产记忆
STAGES = ("multi", "single")


def _check_profiles(exp: Path) -> dict:
    arms = json.loads((exp / "arms.json").read_text(encoding="utf-8"))
    for arm, profile in arms.items():
        if profile in FORBIDDEN_PROFILES or not profile.startswith("eval-"):
            raise SystemExit(f"拒绝：组 {arm} 指向非实验 profile '{profile}'")
        if not (runner.HERMES_PROFILES / profile / "config.yaml").exists():
            raise SystemExit(f"组 {arm} 的 profile '{profile}' 不存在")
        if not (exp / "arms" / arm / "USER.md").exists():
            raise SystemExit(f"缺少记忆快照 arms/{arm}/USER.md")
    return arms


def main() -> int:
    ap = argparse.ArgumentParser(description="LLM 提示词 A/B 评测")
    ap.add_argument("command", choices=("prepare", "run", "score", "smoke"))
    ap.add_argument("--exp", required=True)
    ap.add_argument("--cases", default="src/llm/cases/decisiveness_d142.json")
    ap.add_argument("--stage", default="multi,single")
    ap.add_argument("--stop-by", default="", help="HH:MM，此后不再启动新的运行")
    ap.add_argument("--arm", default="post", help="smoke 用：用哪一组的 profile")
    ap.add_argument("--prompt", default="", help="smoke 用：非题库的冒烟问题")
    args = ap.parse_args()
    exp = (ROOT / args.exp).resolve() if not Path(args.exp).is_absolute() else Path(args.exp)
    exp.mkdir(parents=True, exist_ok=True)
    (exp / "cwd").mkdir(exist_ok=True)
    if args.command == "prepare":
        target = exp / "cases.json"
        target.write_bytes((ROOT / args.cases).read_bytes())
        print(f"题库已复制到 {target}（运行以该副本为准）")
        return 0
    arms = _check_profiles(exp)
    if args.command == "run":
        stop_by = None
        if args.stop_by:
            stop_by = time.mktime(time.strptime(f"{time.strftime('%Y-%m-%d')} {args.stop_by}",
                                                "%Y-%m-%d %H:%M"))
        runner.run_plan(exp, tuple(s for s in args.stage.split(",") if s in STAGES), stop_by)
        return 0
    if args.command == "smoke":
        profile = arms[args.arm]
        runner.wait_for_server()
        runner.restore_memories(profile, exp / "arms" / args.arm)
        out = exp / "smoke" / args.arm
        meta = runner.run_prompt(profile, args.prompt, out, exp / "cwd")
        session = runner.read_session(profile, prompt=args.prompt, since=time.time() - 1200)
        print("meta:", meta["ok"], meta["elapsed_sec"], "s")
        print("session:", None if session is None else runner.verify_arm(session, args.arm))
        return 0
    rows = runner.collect(exp)
    summary = runner.summarize(rows)
    report = runner.write_report(exp, rows, summary)
    digest = runner.write_digest(exp, rows)
    print(f"报告：{report}")
    print(f"复核清单：{digest}")
    for p in summary["paired_decisive"]:
        print(f"  {p['arm_a']} → {p['arm_b']}: {p['pass_a']} → {p['pass_b']}  "
              f"Δ{p['delta']:+d}  p={p['p_one_sided']}  {p['verdict']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
