"""第 66 步：沪深主板策略比较（预注册 2026-12-09；独立产物，不覆盖旧回测）。

研究问题：在沪深主板（代码 00/60）上，`corrected` / `corrected_2f` / `topkdrop` 三个
已存在的策略家族，扣除法定费率与滑点、按时间顺序（训练段选参 → OOS 冻结）后，
后续期间还能拿到多少净收益？

纪律（见 docs/experiments/MAINBOARD_STRATEGY_PREREG_2026-12-09.md）：
  · 参数网格只有 Top-N ∈ {20,30,50} × 调仓 ∈ {10,20,60}，n_drop=5 固定；
  · 每个家族**只在训练段 2018-01-02..2021-12-31** 内选一组参数，OOS 不得换参；
  · OOS 是 2022-01-01 起的一条连续净值，不按年重置本金；
· 历史 ST 只用当日记录，未知一律剔除；执行日缺记录按 ST 处理（2026-07-06 前 ±5%，之后按现行 ±10%）；
  · 产物只写 data/store/research_results/mainboard_tournament_20261209/ 与新报告。

全程不调用券商接口、不碰金太阳 GUI、不读写 .env/账号/账本。
"""
from __future__ import annotations

import json
import sys

import numpy as np
import pandas as pd

import _bootstrap  # noqa: F401
from config import (
    BENCH_DIVIDEND_YIELD,
    FEE_RATE,
    MIN_FEE,
    SLIP_RATE,
    STAMP_RATE,
    STORE_DIR,
    TRANSFER_RATE,
)
from src.analysis.factors import build_factor_panel, load_st_flag
from src.analysis.mainboard_tournament import (
    align_to_window,
    annual_turnover,
    compound_nav,
    ensure_new_paths,
    execution_st_table,
    filter_mainboard_symbols,
    information_ratio,
    last_complete_date,
    performance_stats,
    pit_violations,
    rerank_cross_section,
    select_training_candidate,
    strict_filter_by_st,
    yearly_returns,
)
from src.backtest.portfolio import benchmark_total_return, run_portfolio_backtest
from src.data import universe
from src.data.financials import load_dividend_panel
from src.data.market import get_kline, load_price_matrix
from src.data.storage import ParquetStore
from src.strategies.multi_factor import (
    STRATEGY_FACTORS,
    composite_topn,
    topk_dropout_topn,
)

RUN_ID = "mainboard_tournament_20261209"          # 默认 = 第一轮（保持默认行为不变）
PREREG = "docs/experiments/MAINBOARD_STRATEGY_PREREG_2026-12-09.md"
TRAIN_START = pd.Timestamp("2018-01-02")
TRAIN_END = pd.Timestamp("2021-12-31")
OOS_START = pd.Timestamp("2022-01-01")
DEFAULT_TOP_NS = (20, 30, 50)
DEFAULT_REBALANCES = (10, 20, 60)
DEFAULT_ARMS = ("corrected", "corrected_2f", "topkdrop")

# 家族 → 因子。[已存在] 三组直接取 multi_factor.STRATEGY_FACTORS；
# [第二轮新增] 两个单因子家族**定义在本脚本内**，不改生产共享文件（R2 预注册 §6）。
ARM_FACTORS: dict[str, list[tuple[str, int]]] = {
    "corrected": STRATEGY_FACTORS["corrected"],
    "corrected_2f": STRATEGY_FACTORS["corrected_2f"],
    "topkdrop": STRATEGY_FACTORS["topkdrop"],
    "lowvol_1f": [("vol_20", -1)],
    "lowturn_1f": [("turnover_20", -1)],
}
ARM_LABEL = {
    "corrected": "corrected：低换手+低波+短期反转 Top-N 等权",
    "corrected_2f": "corrected_2f：低换手+低波 Top-N 等权",
    "topkdrop": "topkdrop：同 corrected 因子，Top-k Dropout（n_drop=5）",
    "lowvol_1f": "lowvol_1f：仅低波动（vol_20）Top-N 等权",
    "lowturn_1f": "lowturn_1f：仅低换手（turnover_20）Top-N 等权",
}
ARM_NATURE = {
    "corrected": "沿用（稳健性复核）",
    "corrected_2f": "沿用（稳健性复核）",
    "topkdrop": "沿用（稳健性复核）",
    "lowvol_1f": "新增（探索性）",
    "lowturn_1f": "新增（探索性）",
}
N_DROP = 5
INITIAL_CAPITAL = 1_000_000.0
DIVIDEND_GATE = 0.80

COST_KWARGS = {
    "fee": FEE_RATE,
    "min_fee": MIN_FEE,
    "slippage": SLIP_RATE,
    "stamp_duty": STAMP_RATE,        # statutory_costs=True 时按成交日法定费率覆盖
    "transfer_fee": TRANSFER_RATE,
    "limit_skip": True,
    "statutory_costs": True,
    "init_capital": INITIAL_CAPITAL,
}


# ---------------------------------------------------------------- 选股与回测
def _weights(panel: pd.DataFrame, arm: str, top_n: int, rebalance: int) -> pd.DataFrame:
    """按家族定义生成目标权重矩阵（信号日收盘 T，引擎负责 T+1）。"""
    if arm not in ARM_FACTORS:
        raise KeyError(f"未知策略家族: {arm}（可选 {sorted(ARM_FACTORS)}）")
    factors = ARM_FACTORS[arm]
    if arm == "topkdrop":
        return topk_dropout_topn(panel, factors, topk=top_n, n_drop=N_DROP,
                                 rebalance_days=rebalance)
    return composite_topn(panel, factors, top_n=top_n, rebalance_days=rebalance)


def _execution_dates(weights: pd.DataFrame, trade_dates, lag: int = 1) -> list:
    """与引擎 eff 映射同规则：信号日 T → T+1 交易日。"""
    dates = pd.DatetimeIndex(trade_dates)
    pos = {d: i for i, d in enumerate(dates)}
    out = set()
    for d in pd.Index(weights.index).unique():
        d = pd.Timestamp(d)
        if d in pos:
            j = pos[d] + lag
            if j < len(dates):
                out.add(dates[j])
        else:
            later = dates[dates > d]
            if len(later) >= lag:
                out.add(later[lag - 1])
    return sorted(out)


def _run_backtest(weights: pd.DataFrame, prices: pd.DataFrame, opens: pd.DataFrame,
                  st_flag: pd.DataFrame) -> tuple[dict, dict]:
    """跑一次组合回测；执行日 ST 缺口按 ST 补齐后再交给引擎。"""
    exec_dates = _execution_dates(weights, prices.index)
    st_exec, st_audit = execution_st_table(st_flag, exec_dates, weights.columns)
    result = run_portfolio_backtest(weights, prices, open_prices=opens,
                                    st_flag=st_exec, **COST_KWARGS)
    return result, st_audit


def _grid_row(arm: str, top_n: int, rebalance: int, result: dict, st_audit: dict) -> dict:
    nav = result["nav"]
    stats = performance_stats(nav)
    traded = float(result["turnover"].sum())
    return {
        "name": f"Top{top_n}_reb{rebalance}",
        "arm": arm,
        "top_n": int(top_n),
        "rebalance": int(rebalance),
        "train_total": float(stats["total"]),
        "train_ann": stats["ann"],
        "train_mdd": float(stats["mdd"]),
        "train_vol": stats["vol"],
        "train_turnover": traded,
        "train_turnover_ann": annual_turnover(traded, stats["days"]),
        "train_cost_total": float(result["costs"]["total"]),
        "train_cost_rate": float(result["costs"]["total"] / INITIAL_CAPITAL),
        "train_n_rebalance": int(result["n_rebalance"]),
        "train_n_skipped": int(result["n_skipped"]),
        "train_unknown_exec_statuses": int(st_audit["missing"]),
    }


def _training_grid(panel: pd.DataFrame, prices: pd.DataFrame, opens: pd.DataFrame,
                   st_flag: pd.DataFrame, arm: str, grid) -> list[dict]:
    rows = []
    for top_n, rebalance in grid:
        weights = _weights(panel, arm, top_n, rebalance)
        result, st_audit = _run_backtest(weights, prices, opens, st_flag)
        rows.append(_grid_row(arm, top_n, rebalance, result, st_audit))
    return rows


# ---------------------------------------------------------------- OOS 汇总
def _oos_bundle(nav: pd.Series, result: dict, weights: pd.DataFrame,
                st_audit: dict, ew_ret: pd.Series, bench_ret: pd.Series) -> dict:
    """OOS 绩效 + 两个控制组的同期对照（同一交易日索引，不重置本金）。"""
    stats = performance_stats(nav)
    ret = nav.pct_change().fillna(0.0)
    ew_r = ew_ret.reindex(ret.index).fillna(0.0)
    b_r = bench_ret.reindex(ret.index).fillna(0.0)
    ew_nav = compound_nav(ew_r)
    b_nav = compound_nav(b_r)
    ew_stats = performance_stats(ew_nav)
    b_stats = performance_stats(b_nav)
    held = weights.gt(0).sum(axis=1)
    traded = float(result["turnover"].sum())
    return {
        "start": str(nav.index[0].date()),
        "end": str(nav.index[-1].date()),
        **stats,
        "yearly": yearly_returns(nav),
        "turnover_sum": traded,
        "turnover_annual": annual_turnover(traded, stats["days"]),
        "n_rebalance": int(result["n_rebalance"]),
        "n_skipped": int(result["n_skipped"]),
        "costs": {k: float(v) for k, v in result["costs"].items()},
        "cost_rate_of_initial": float(result["costs"]["total"] / INITIAL_CAPITAL),
        "avg_holdings": float(held.mean()),
        "n_symbols": int(weights.shape[1]),
        "excess_vs_mainboard_ew": float(stats["total"] - ew_stats["total"]),
        "excess_vs_csi300_total": float(stats["total"] - b_stats["total"]),
        "ir_vs_mainboard_ew": information_ratio(ret - ew_r),
        "ir_vs_csi300_total": information_ratio(ret - b_r),
        "exec_st_audit": st_audit,
        "ew": ew_stats,
        "csi300_total": b_stats,
    }


def _run_arm(train_panel, oos_panel, train_prices, train_opens,
             oos_prices, oos_opens, st_flag, arm, ew_ret, bench_ret, grid) -> dict:
    """一个家族：训练段选一组参数 → OOS 冻结参数跑一条连续净值。"""
    grid = _training_grid(train_panel, train_prices, train_opens, st_flag, arm, grid)
    selected = select_training_candidate(grid)
    top_n, rebalance = int(selected["top_n"]), int(selected["rebalance"])
    weights = _weights(oos_panel, arm, top_n, rebalance)
    result, st_audit = _run_backtest(weights, oos_prices, oos_opens, st_flag)
    oos = _oos_bundle(result["nav"], result, weights, st_audit, ew_ret, bench_ret)
    oos["frozen_params"] = {"top_n": top_n, "rebalance": rebalance,
                            "name": selected["name"]}
    return {
        "arm": arm,
        "label": ARM_LABEL[arm],
        "selected": {k: v for k, v in selected.items()},
        "grid": grid,
        "oos": oos,
        "nav": result["nav"],
    }


# ---------------------------------------------------------------- JSON
def _json_safe(value):
    """numpy / NaN / Timestamp → JSON 可写；NaN 一律 None（不写假数字）。"""
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, pd.Timestamp):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if isinstance(value, (float, np.floating)):
        f = float(value)
        return f if np.isfinite(f) else None
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, int):
        return int(value)
    return str(value)


# ---------------------------------------------------------------- 报告
def _pct(x, digits: int = 2) -> str:
    return "—" if x is None else f"{float(x):.{digits}%}"


def _num(x, digits: int = 2) -> str:
    return "—" if x is None else f"{float(x):.{digits}f}"


def _int(x) -> str:
    return "—" if x is None else f"{int(x):,}"


def _group_row(key: str, kind: str, label: str, param: str, stats: dict,
               turnover=None, cost=None, skipped=None) -> dict:
    return {"key": key, "kind": kind, "label": label, "param": param, "s": stats,
            "turnover": turnover, "cost": cost, "skipped": skipped}


def _load_baseline(run_id: str | None) -> dict | None:
    """读上一轮产物做同窗对照；缺文件就返回 None（不伪造对比）。"""
    if not run_id:
        return None
    base = STORE_DIR / "research_results" / run_id
    if not (base / "summary.json").exists():
        return None
    try:
        summary = json.loads((base / "summary.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    grids = {}
    for arm in DEFAULT_ARMS:
        path = base / f"training_grid_{arm}.parquet"
        if path.exists():
            try:
                grids[arm] = pd.read_parquet(path)
            except Exception:  # noqa: BLE001  旧产物损坏不该拖垮本轮
                pass
    return {"run_id": run_id, "summary": summary, "grids": grids,
            "path": str(base)}


def _comparison_block(payload: dict, baseline: dict | None) -> list[str]:
    """第一轮 ↔ 本轮：训练网格逐格 + OOS 指标。只在有共同家族/网格时输出。"""
    if not baseline:
        return []
    cur = {a["arm"]: a for a in payload["arms"]}
    old_sum = baseline["summary"]
    old_arms = {a["arm"]: a for a in old_sum.get("arms", [])}
    shared = [a for a in cur if a in old_arms and a in baseline["grids"]]
    if not shared:
        return []

    lines = [
        f"## 8. 与上一轮（{baseline['run_id']}）的稳健性对照",
        "",
        "读法（两小节口径不同，不要混用）：",
        "",
        "- **8.1 逐格对比**：同家族 + 同参数，差值就是**纯数据修复效应**；",
        "- **8.2 OOS 对比**：若两轮选中的参数不同（标 ⚠），差值 = 数据修复 + 换参，"
        "**不能全部归因于数据修复**；只有参数未变的行才是干净的数据效应。",
        "",
        "**沿用家族属于已见同窗数据的复核，不是新证据。**",
        "",
        "### 8.1 训练期网格逐格对比（共有家族 × 共有参数组）",
        "",
        "| 家族 | 参数 | 上轮训练净收益 | 本轮训练净收益 | 差 |",
        "|---|---|---:|---:|---:|",
    ]
    for arm in shared:
        old_rows = {str(r["name"]): r for _, r in baseline["grids"][arm].iterrows()}
        for row in cur[arm]["grid"]:
            name = row["name"]
            if name not in old_rows:
                continue
            before = float(old_rows[name]["train_total"])
            after = float(row["train_total"])
            lines.append(f"| {arm} | {name} | {_pct(before)} | {_pct(after)} | "
                         f"{_pct(after - before)} |")

    lines += [
        "",
        "### 8.2 OOS 指标对比（同窗）",
        "",
        "| 家族 | 上轮参数 | 本轮参数 | 上轮总收益 | 本轮总收益 | 差 | 上轮MDD | 本轮MDD | 上轮超额(等权) | 本轮超额(等权) |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    reparam = []
    for arm in shared:
        o1 = old_arms[arm]["oos"]
        o2 = cur[arm]["oos"]
        p1 = (o1.get("frozen_params") or {}).get("name", "—")
        p2 = (o2.get("frozen_params") or {}).get("name", "—")
        flag = "" if p1 == p2 else " ⚠"
        if p1 != p2:
            reparam.append(f"{arm}（{p1} → {p2}）")
        lines.append(
            f"| {arm} | {p1} | {p2}{flag} | "
            f"{_pct(o1['total'])} | {_pct(o2['total'])} | "
            f"{_pct(o2['total'] - o1['total'])} | {_pct(o1['mdd'])} | {_pct(o2['mdd'])} | "
            f"{_pct(o1.get('excess_vs_mainboard_ew'))} | "
            f"{_pct(o2.get('excess_vs_mainboard_ew'))} |")
    lines += ["", "对照窗口不同或家族不重叠时不输出本表。"]
    if reparam:
        lines += ["", "⚠ 换参家族：" + "；".join(reparam) +
                  "。这些行的差额不能当作纯粹的数据修复效应。"]
    lines += [""]
    return lines


def render_report(payload: dict, baseline: dict | None = None) -> str:
    """渲染人读版报告。所有数字都来自 payload，不做任何事后挑选。"""
    u = payload["universe"]
    st = payload["st_audit"]
    oos_start, oos_end = payload["oos_window"]
    train_start, train_end = payload["training_window"]
    cfg = payload.get("config") or {}
    arm_names = list(cfg.get("arms") or [a["arm"] for a in payload["arms"]])
    rf = ((payload.get("data_repair") or {}).get("refetch") or {})
    base_st = (((baseline or {}).get("summary") or {}).get("st_audit") or {})

    rows = []
    for arm in payload["arms"]:
        s = arm["oos"]
        rows.append(_group_row(
            arm["arm"], "策略", arm["label"],
            f"Top{s['frozen_params']['top_n']}/{s['frozen_params']['rebalance']}",
            s, turnover=s["turnover_annual"], cost=s["costs"]["total"],
            skipped=s["n_skipped"]))
    ctrl = payload["control"]
    rows.append(_group_row("mainboard_ew", "控制组",
                           "主板全池等权（每日等权，无换手成本的理论暴露基准）",
                           "—", ctrl["mainboard_ew"]))
    rows.append(_group_row("csi300_total", "控制组",
                           f"沪深300 全收益近似（价格指数 + {BENCH_DIVIDEND_YIELD:.0%}/年股息）",
                           "—", ctrl["csi300_total"]))

    lines = [
        f"# 沪深主板策略比较：{payload['run_id']}",
        "",
        "> 历史回测，不构成买卖建议，不授权任何实盘操作。本报告是**本次候选集**的",
        "> 一次性比较，OOS 排名不是未来最佳策略，也不是统计显著的 alpha。",
        "",
        "## 1. 运行口径",
        "",
        f"- 运行时间：{payload['generated']}",
        f"- 预注册方案：[{payload['prereg']}]({payload['prereg']})",
        f"- 训练窗：{train_start} 至 {train_end}（只在此段内选参）",
        f"- OOS 窗：{oos_start} 至 {oos_end}（单条连续净值，不按年重置本金）",
        f"- 数据结束日：{payload['data_end']}（价格完整日、基准最后日、ST 表最后记录日三者取最小）",
        f"- 股票池：沪深主板代码前缀 00/60；PIT 上市/退市区间，含已退市标的",
            f"- 执行：T 日收盘出信号，T+1 开盘成交；涨跌停/停牌约束开启，ST 按生效日幅度（2026-07-06 前 ±5%，之后 ±10%）",
        f"- 成本：佣金 {FEE_RATE:.5f}（最低 {MIN_FEE:.0f} 元/笔）+ 滑点 {SLIP_RATE:.5f}"
        f" + 法定印花税/过户费（按成交日历史费率）",
        f"- 初始净值：{INITIAL_CAPITAL:,.0f} 元（理论口径；小额整手可复制性需另做预算回放）",
        f"- 参数网格：Top-N {cfg.get('top_ns', '—')} × 调仓 {cfg.get('rebalances', '—')}"
        f" = {cfg.get('grid_size', '—')} 组/家族；OOS 截止硬上限 {cfg.get('end_cap') or '无'}",
        "",
        "| 家族 | 性质 | 因子（方向） |",
        "|---|---|---|",
    ]
    for arm_name in arm_names:
        factors_txt = ", ".join(f"{f}({d:+d})"
                                for f, d in ARM_FACTORS.get(arm_name, []))
        lines.append(f"| {arm_name} | {ARM_NATURE.get(arm_name, '—')} | {factors_txt} |")
    lines += [
        "",
        "## 2. 数据覆盖与 ST 审计",
        "",
        "| 项目 | 数值 |",
        "|---|---:|",
        f"| PIT 主板标的数（含退市） | {_int(u['pit_symbols'])} |",
        f"| PIT 已退市标的数 | {_int(u['pit_delisted'])} |",
        f"| 严格样本有效标的数 | {_int(u['eligible_symbols'])} |",
        f"| 标的覆盖率（有效/PIT） | {_pct(u['symbol_coverage'])} |",
        f"| 候选股票日数（ST 剔除前） | {_int(st['input_rows'])} |",
        f"| 其中当日有 ST 记录的行 | {_int(st['covered_rows'])} |",
        f"| 保留（明确非 ST） | {_int(st['kept_rows'])} |",
        f"| 当日为 ST 而剔除 | {_int(st['st_rows'])} |",
        f"| ST 状态未知而剔除 | {_int(st['unknown_rows'])} |",
        f"| 状态值非法而剔除 | {_int(st['invalid_status_rows'])} |",
        f"| 没有任何 ST 记录的标的（=0 也不等于无覆盖损失） | {_int(st['unknown_symbols'])} |",
        f"| ST 记录行覆盖率 | {_pct(st['row_coverage'])} |",
        f"| 68 号重抓：稀疏/成功/空/失败 | {_int(rf.get('sparse_before'))} / "
        f"{_int(rf.get('updated'))} / {_int(rf.get('empty'))} / {_int(rf.get('failed_count'))} |",
        f"| 修复后仍低于 95% 覆盖的标的 | {_int(rf.get('still_below_gate'))} |",
        f"| 上轮（{baseline['run_id'] if baseline else '—'}）ST 未知剔除行数 | "
        f"{_int(base_st.get('unknown_rows'))} |",
        f"| 上轮 ST 记录行覆盖率 | {_pct(base_st.get('row_coverage'))} |",
        f"| OOS 交易日数 | {_int(u['oos_trading_days'])} |",
        f"| OOS 有面板数据的交易日 | {_int(u['oos_panel_dates'])} |",
        f"| OOS 有效标的数 | {_int(u['oos_symbols'])} |",
        "",
        f"ST 表可用范围：{u['st_range'][0]} 至 {u['st_range'][1]}；"
        f"面板最后一日为 {payload['data_end']}。",
            "执行日若没有当日 ST 记录，一律按 ST 处理（2026-07-06 前 ±5%；之后与主板普通股同为 ±10%）——方向是"
        "「不许交易」而不是「随便交易」，属保守偏差。",
        "",
        "## 3. 训练期选参（只用训练段，OOS 不参与）",
        "",
        "选择规则：训练期**扣成本后复合总收益**最高；并列时取最大回撤较浅者，"
        "再并列取换手较低者，最后按参数名升序（确定性）。",
        "",
    ]

    for arm in payload["arms"]:
        sel = arm["selected"]["name"]
        lines += [
            f"### {arm['arm']}",
            "",
            "| Top-N | 调仓(日) | 训练净收益 | 年化 | 最大回撤 | 年化换手 | 成本(元) | 约束订单 | 选中 |",
            "|---:|---:|---:|---:|---:|---:|---:|---:|:--:|",
        ]
        for g in arm["grid"]:
            mark = "✔" if g["name"] == sel else ""
            lines.append(
                f"| {g['top_n']} | {g['rebalance']} | {_pct(g['train_total'])} | "
                f"{_pct(g['train_ann'])} | {_pct(g['train_mdd'])} | "
                f"{_num(g['train_turnover_ann'])} | {g['train_cost_total']:,.0f} | "
                f"{g['train_n_skipped']} | {mark} |")
        lines += ["",
                  f"选定 **{sel}**：训练期净收益 {_pct(arm['selected']['train_total'])}、"
                  f"最大回撤 {_pct(arm['selected']['train_mdd'])}、"
                  f"累计换手 {_num(arm['selected']['train_turnover'])}。", ""]

    lines += [
        "## 4. OOS 主结果（全部候选组，非只列胜者）",
        "",
        "| 组 | 类型 | 冻结参数 | OOS 总收益 | 年化 | 最大回撤 | 年化波动 | Sharpe | IR vs 主板等权 | IR vs 300全收益 |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        s = r["s"]
        lines.append(
            f"| {r['key']} | {r['kind']} | {r['param']} | {_pct(s['total'])} | "
            f"{_pct(s['ann'])} | {_pct(s['mdd'])} | {_pct(s['vol'])} | "
            f"{_num(s['sharpe'])} | {_num(s.get('ir_vs_mainboard_ew'))} | "
            f"{_num(s.get('ir_vs_csi300_total'))} |")

    lines += [
        "",
        "## 5. OOS 逐年净收益（连续净值切分，不是每年重置）",
        "",
    ]
    years = sorted({y for r in rows for y in (r["s"]["yearly"] or {})})
    head = "| 组 | " + " | ".join(years) + " |"
    sep = "|---|" + "---:|" * len(years)
    lines += [head, sep]
    for r in rows:
        cells = [(_pct((r["s"]["yearly"] or {}).get(y))) for y in years]
        lines.append(f"| {r['key']} | " + " | ".join(cells) + " |")
    if years:
        lines += ["", f"注：{years[-1]} 年收益截至 {oos_end}（该年可能不是完整年度）。"]

    lines += [
        "",
        "## 6. 超额、换手、费用与约束订单",
        "",
        "| 组 | 超额 vs 主板等权 | 超额 vs 300全收益 | 年化换手 | 佣金 | 印花税 | 过户费 | 滑点 | 成本合计 | 成本/期初 | 约束订单 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        s = r["s"]
        c = s.get("costs") or {}
        lines.append(
            f"| {r['key']} | {_pct(s.get('excess_vs_mainboard_ew'))} | "
            f"{_pct(s.get('excess_vs_csi300_total'))} | "
            f"{_num(r['turnover'])} | "
            f"{_int(c.get('commission'))} | {_int(c.get('stamp_duty'))} | "
            f"{_int(c.get('transfer'))} | {_int(c.get('slippage'))} | "
            f"{_int(c.get('total'))} | {_pct(s.get('cost_rate_of_initial'))} | "
            f"{_int(r['skipped'])} |")
    lines += [
        "",
        "口径说明：",
        "- 年换手 = Σ|目标权重−当前权重| × 250/交易日数，即买+卖两侧权重之和的年化值；",
        "- 约束订单 = 因停牌或涨跌停而未能成交的（标的 × 调仓日）笔数，引擎只给合计"
        "（涨跌停与停牌未拆分）；",
        "- 控制组不产生交易，故换手/费用/约束订单为空；",
        "- 主板等权按**每日**等权、不含成本计算，是理论暴露基准，不是可交易策略。",
        "",
        "## 7. 股息因子门槛",
        "",
    ]
    dg = payload["dividend_gate"]
    lines += [
        f"- 符号级覆盖率（有分红记录的主板样本标的占比）：{_pct(dg['coverage'])}，"
        f"门槛 {_pct(DIVIDEND_GATE, 0)}，**{'达到' if dg['passed'] else '未达到'}**",
        f"- 覆盖标的 {_int(dg['symbols_with_dividend'])} / {_int(dg['symbols_checked'])}；"
        f"分红记录 {_int(dg['records'])} 条",
        f"- 次级比较：{'可选，本次未做' if not dg['secondary_run'] else '已执行'}；"
        "股息策略不进入主比较，避免不完整分红覆盖同时改变股票池。",
        "",
    ]
    lines += _comparison_block(payload, baseline)
    lines += [
        "## 9. 偏差记录与限制",
        "",
    ]
    lines += [f"- {item}" for item in payload["deviations"]]
    lines += [
        "",
        "## 10. 产物",
        "",
        f"- 目录：`{payload['out_dir']}`（运行前不存在；未覆盖任何旧结果）",
        "- `summary.json`：机器可读全量结果；`training_grid_<arm>.parquet`：训练网格；",
        "  `nav_<arm>.parquet`：OOS 连续净值；`holdings_<arm>.parquet`：调仓明细；",
        "  `oos_series.parquet`：策略/等权/基准同窗日收益。",
        "",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------- 主流程
def _parse_args(argv) -> dict:
    """命令行参数；默认值与第一轮完全一致（改动不得改变默认行为）。"""
    cfg = {
        "run_id": RUN_ID,
        "prereg": PREREG,
        "top_ns": DEFAULT_TOP_NS,
        "rebalances": DEFAULT_REBALANCES,
        "arms": DEFAULT_ARMS,
        "end": None,
        "baseline": "mainboard_tournament_20261209",   # 上一轮产物做同窗对照；缺失则跳过
        "render_only": False,                          # 只按 summary.json 重出报告
    }
    i = 0
    while i < len(argv):
        flag = argv[i]
        if flag == "--render-only":          # 布尔开关，不带值
            cfg["render_only"] = True
            i += 1
            continue
        if i + 1 >= len(argv):
            raise SystemExit(f"缺少参数值: {flag}")
        val = argv[i + 1]
        if flag == "--run-id":
            cfg["run_id"] = val.strip()
        elif flag == "--prereg":
            cfg["prereg"] = val.strip()
        elif flag == "--top-ns":
            cfg["top_ns"] = tuple(int(x) for x in val.split(",") if x.strip())
        elif flag == "--rebalances":
            cfg["rebalances"] = tuple(int(x) for x in val.split(",") if x.strip())
        elif flag == "--arms":
            cfg["arms"] = tuple(x.strip() for x in val.split(",") if x.strip())
        elif flag == "--end":
            cfg["end"] = pd.Timestamp(val)
        elif flag == "--baseline":
            cfg["baseline"] = None if val.strip().lower() in ("", "none") else val.strip()
        else:
            raise SystemExit(f"未知参数: {flag}")
        i += 2
    unknown = [a for a in cfg["arms"] if a not in ARM_FACTORS]
    if unknown:
        raise SystemExit(f"未知策略家族: {unknown}；可选 {sorted(ARM_FACTORS)}")
    if not cfg["arms"] or not cfg["top_ns"] or not cfg["rebalances"]:
        raise SystemExit("--arms/--top-ns/--rebalances 不能为空")
    if any(n <= 0 for n in (*cfg["top_ns"], *cfg["rebalances"])):
        raise SystemExit("Top-N 与调仓间隔必须为正整数")
    return cfg


def _render_only(cfg: dict) -> None:
    """只按既有 summary.json 重出报告，不读行情、不重跑回测、不改结果文件。

    用途：报告模板（措辞/表格）修正后刷新人读版，数字仍来自那次运行的冻结产物。
    """
    out_dir = STORE_DIR / "research_results" / cfg["run_id"]
    summary_path = out_dir / "summary.json"
    if not summary_path.exists():
        raise SystemExit(f"--render-only 需要既有产物：缺少 {summary_path}")
    payload = json.loads(summary_path.read_text(encoding="utf-8"))
    text = render_report(payload, _load_baseline(cfg["baseline"]))
    report_path = STORE_DIR / "reports" / f"{cfg['run_id']}.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    if report_path.exists():
        stamp = pd.Timestamp.now().strftime("%Y%m%d_%H%M%S")
        backup = report_path.with_name(f"{report_path.stem}.md.bak_{stamp}")
        report_path.replace(backup)
        print(f">> 旧报告已备份：{backup}", flush=True)
    report_path.write_text(text, encoding="utf-8")
    print(f">> 已按 {summary_path} 重渲染 {report_path}（未改动任何结果数字）", flush=True)


def main(argv=None) -> None:
    cfg = _parse_args(sys.argv[1:] if argv is None else argv)
    if cfg["render_only"]:
        _render_only(cfg)
        return
    grid = [(int(n), int(d)) for n in cfg["top_ns"] for d in cfg["rebalances"]]
    arms_list = tuple(cfg["arms"])
    out_dir = STORE_DIR / "research_results" / cfg["run_id"]
    report_path = STORE_DIR / "reports" / f"{cfg['run_id']}.md"
    ensure_new_paths(out_dir, report_path)          # 早失败：已存在就停，绝不覆盖
    print(f">> run_id={cfg['run_id']} arms={list(arms_list)} "
          f"grid={grid} end_cap={cfg['end']}", flush=True)

    store = ParquetStore()
    pit = universe.load_mainboard_pit(store)
    pit = pit[pit["symbol"].isin(filter_mainboard_symbols(pit["symbol"]))].copy()
    symbols = sorted(pit["symbol"].astype(str).unique())
    st_flag = load_st_flag(store)
    if st_flag is None or st_flag.empty:
        raise SystemExit("按日 ST 表缺失；拒绝用当前 ST 名单回溯历史（预注册 §预先声明）")
    st_flag = st_flag.copy()
    st_flag["date"] = pd.to_datetime(st_flag["date"])
    st_range = [st_flag["date"].min().strftime("%Y-%m-%d"),
                st_flag["date"].max().strftime("%Y-%m-%d")]

    print(f">> mainboard PIT symbols={len(symbols)} "
          f"(delisted={int(pit['out_date'].notna().sum())}); ST {st_range[0]}..{st_range[1]}",
          flush=True)

    factors = sorted({f for arm in arms_list for f, _ in ARM_FACTORS[arm]})
    print(f">> building factor panel ({len(symbols)} symbols, factors={factors})", flush=True)
    panel = build_factor_panel(store, symbols, start=TRAIN_START.strftime("%Y%m%d"),
                               factor_names=factors, exclude_st=False,
                               pit_constituents=pit)
    panel["date"] = pd.to_datetime(panel["date"])
    panel["symbol"] = panel["symbol"].astype(str)
    print(f">> raw panel rows={len(panel):,} symbols={panel['symbol'].nunique()}", flush=True)

    panel, st_audit = strict_filter_by_st(panel, st_flag)
    if panel.empty:
        raise SystemExit("严格 ST 过滤后没有剩余面板行")
    panel = rerank_cross_section(panel, factors)     # 剔除后重排，避免两套口径
    missing = [f for f in factors if f not in panel.columns]
    if missing:
        raise SystemExit(f"factor columns unavailable: {missing}")
    print(f">> strict ST audit={st_audit}", flush=True)

    eligible = sorted(panel["symbol"].unique())
    prices, opens = load_price_matrix(eligible, start=TRAIN_START.strftime("%Y%m%d"),
                                      store=store)
    prices = prices.sort_index()
    opens = opens.reindex(prices.index)
    counts = prices.notna().sum(axis=1)
    price_end = last_complete_date(counts)
    bench_raw = get_kline("000300", adjust="none", store=store)
    bench = benchmark_total_return(bench_raw.set_index("date")["close"]
                                   .pipe(pd.to_numeric, errors="coerce"))
    bench = bench[~bench.index.duplicated()].sort_index()
    if price_end is None:
        raise SystemExit("无法判定最新完整交易日（有效标的数序列为空）")
    # 当日 ST 状态是选股的硬前提：ST 表最后记录日之后没有任何"可用标的"，
    # 但行情还在走。若把窗口拉到后面，等权/基准会出现"有行情、无成分"的空日
    # 被记成 0 收益（实测截断前最后两日主板等权累计 +2.3%）。三条曲线必须同窗口。
    st_last = pd.Timestamp(st_flag["date"].max())
    end = min(pd.Timestamp(price_end), pd.Timestamp(bench.index.max()), st_last)
    # 预注册可选硬上限：让第二轮与第一轮严格同窗，唯一变量只剩 ST 数据修复
    end_cap = cfg["end"]
    if end_cap is not None:
        end = min(end, pd.Timestamp(end_cap))
    print(f">> end bound: price_complete={price_end.date()} bench={bench.index.max().date()} "
          f"st_last={st_last.date()} cap={None if end_cap is None else end_cap.date()} "
          f"-> end={end.date()}", flush=True)
    if end < OOS_START:
        raise SystemExit(f"完整数据早于 OOS 起点: {end.date()}")

    panel = panel[panel["date"] <= end].copy()
    prices = prices.loc[prices.index <= end]
    opens = opens.reindex(prices.index)
    print(f">> window {panel['date'].min().date()}..{end.date()} | "
          f"prices={prices.shape} | panel rows={len(panel):,}", flush=True)

    bad = pit_violations(panel, pit)
    if bad:
        raise SystemExit(f"PIT 校验失败：{bad} 行落在上市前/退市后区间")

    train_panel = panel[(panel["date"] >= TRAIN_START) & (panel["date"] <= TRAIN_END)]
    oos_panel = panel[panel["date"] >= OOS_START]
    train_prices = prices.loc[(prices.index >= TRAIN_START) & (prices.index <= TRAIN_END)]
    train_opens = opens.loc[train_prices.index]
    oos_prices = prices.loc[prices.index >= OOS_START]
    oos_opens = opens.loc[oos_prices.index]
    if train_panel.empty or oos_panel.empty or train_prices.empty or oos_prices.empty:
        raise SystemExit("训练段或 OOS 段没有可用数据")

    oos_index = oos_prices.index
    missing_oos = pd.DatetimeIndex(oos_index).difference(
        pd.DatetimeIndex(oos_panel["date"].unique()))
    if len(missing_oos):
        raise SystemExit(
            f"OOS 有 {len(missing_oos)} 个交易日没有任何可用标的（多为当日 ST 记录缺失）："
            f"{[str(d.date()) for d in missing_oos[:5]]}…；"
            "这些日子等权会被记成 0 收益，先补齐 ST 记录再跑")
    # 基准与等权都从 OOS 首日**收盘**起算，与策略净值（首日 1.0、当天不持仓）同窗口
    ew_ret = align_to_window(
        oos_panel.groupby("date")["ret"].mean().sort_index(), oos_index)
    bench_ret = align_to_window(bench, oos_index)
    ew_nav = compound_nav(ew_ret)
    bench_nav = compound_nav(bench_ret)

    arms = []
    for arm in arms_list:
        print(f">> running {arm} ({len(grid)} 组参数)", flush=True)
        arms.append(_run_arm(train_panel, oos_panel, train_prices, train_opens,
                             oos_prices, oos_opens, st_flag, arm, ew_ret, bench_ret, grid))

    ew_stats = performance_stats(ew_nav)
    bench_stats = performance_stats(bench_nav)
    ew_stats["yearly"] = yearly_returns(ew_nav)
    bench_stats["yearly"] = yearly_returns(bench_nav)
    # 控制组也能被追问"相对 300 全收益多赚多少"；相对自己一栏留空（不写 0 假装有信息）
    ew_stats["excess_vs_csi300_total"] = ew_stats["total"] - bench_stats["total"]
    ew_stats["ir_vs_csi300_total"] = information_ratio(ew_ret - bench_ret)

    repair = _repair_status()
    if repair:
        rf = repair.get("refetch", {})
        print(f">> ST 修复状态：sparse={rf.get('sparse_before')} fixed={rf.get('fixed_to_gate')} "
              f"still={rf.get('still_below_gate')} failed={rf.get('failed_count', '未记录')}",
              flush=True)

    div = _dividend_gate(store, eligible, end)
    print(f">> dividend coverage={div['coverage']:.2%} gate={'pass' if div['passed'] else 'fail'}",
          flush=True)

    payload = {
        "run_id": cfg["run_id"],
        "generated": pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S"),
        "prereg": cfg["prereg"],
        "config": {
            "arms": list(arms_list),
            "arm_nature": {a: ARM_NATURE.get(a, "未知") for a in arms_list},
            "top_ns": [int(n) for n in cfg["top_ns"]],
            "rebalances": [int(d) for d in cfg["rebalances"]],
            "grid_size": len(grid),
            "end_cap": None if end_cap is None else end_cap.strftime("%Y-%m-%d"),
        },
        "training_window": [TRAIN_START.strftime("%Y-%m-%d"), TRAIN_END.strftime("%Y-%m-%d")],
        "oos_window": [oos_index[0].strftime("%Y-%m-%d"), oos_index[-1].strftime("%Y-%m-%d")],
        "data_end": end.strftime("%Y-%m-%d"),
        "universe": {
            "pit_symbols": int(len(pit)),
            "pit_delisted": int(pit["out_date"].notna().sum()),
            "eligible_symbols": int(panel["symbol"].nunique()),
            "symbol_coverage": float(panel["symbol"].nunique() / max(1, len(pit))),
            "st_range": st_range,
            "oos_trading_days": int(len(oos_index)),
            "oos_panel_dates": int(oos_panel["date"].nunique()),
            "oos_symbols": int(oos_panel["symbol"].nunique()),
            "oos_rows": int(len(oos_panel)),
        },
        "st_audit": st_audit,
        "data_repair": repair,
        "cost_model": {
            "fee": FEE_RATE, "min_fee": MIN_FEE, "slippage": SLIP_RATE,
            "stamp_duty": "statutory history", "transfer_fee": "statutory history",
            "limit_skip": True, "execution": "T+1 open", "init_capital": INITIAL_CAPITAL,
        },
        "control": {"mainboard_ew": ew_stats, "csi300_total": bench_stats},
        "dividend_gate": div,
        "arms": [
            {"arm": a["arm"], "label": a["label"], "selected": a["selected"],
             "grid": a["grid"], "oos": a["oos"]}
            for a in arms
        ],
        "deviations": _deviations(end, st_last, st_audit, div, repair),
        "out_dir": str(out_dir),
    }

    # 先把报告文本和 JSON 全在内存里生成好，再落盘——格式错误不会留下半个产物目录。
    baseline = _load_baseline(cfg["baseline"])
    if baseline:
        print(f">> 对照上一轮：{baseline['run_id']}", flush=True)
    summary_text = json.dumps(_json_safe(payload), ensure_ascii=False, indent=2)
    report_text = render_report(payload, baseline)

    ensure_new_paths(out_dir, report_path)
    out_dir.mkdir(parents=True, exist_ok=False)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    (out_dir / "summary.json").write_text(summary_text, encoding="utf-8")

    series = {a["arm"]: a["nav"] for a in arms}
    series["mainboard_ew"] = ew_nav
    series["csi300_total"] = bench_nav
    frame = pd.DataFrame(series)
    frame.index.name = "date"
    frame.to_parquet(out_dir / "oos_series.parquet")

    for a in arms:
        arm = a["arm"]
        a["nav"].rename("nav").to_frame().to_parquet(out_dir / f"nav_{arm}.parquet")
        pd.DataFrame(a["grid"]).to_parquet(out_dir / f"training_grid_{arm}.parquet",
                                           index=False)
        w = _weights(oos_panel, arm, a["oos"]["frozen_params"]["top_n"],
                     a["oos"]["frozen_params"]["rebalance"])
        long = (w.stack().rename("weight").reset_index()
                .rename(columns={"level_0": "date", "level_1": "symbol"}))
        long = long[long["weight"] > 0]
        long["date"] = pd.to_datetime(long["date"])
        long.to_parquet(out_dir / f"holdings_{arm}.parquet", index=False)

    report_path.write_text(report_text, encoding="utf-8")
    print(f">> wrote {out_dir} and {report_path}", flush=True)
    for a in arms:
        s = a["oos"]
        print(f"   {a['arm']:<12} {s['frozen_params']['name']:<12} "
              f"OOS {s['total']:>7.2%}  ann {s['ann']:>7.2%}  MDD {s['mdd']:>7.2%}  "
              f"IR_ew {_num(s['ir_vs_mainboard_ew'])}", flush=True)
    print(f"   {'mainboard_ew':<12} {'—':<12} OOS {ew_stats['total']:>7.2%}  "
          f"ann {ew_stats['ann']:>7.2%}  MDD {ew_stats['mdd']:>7.2%}", flush=True)
    print(f"   {'csi300_total':<12} {'—':<12} OOS {bench_stats['total']:>7.2%}  "
          f"ann {bench_stats['ann']:>7.2%}  MDD {bench_stats['mdd']:>7.2%}", flush=True)


def _repair_status() -> dict | None:
    """读 68 号重抓审计与回滚审计，如实记录修复完成度（读不到就返回 None）。"""
    root = STORE_DIR / "research_results"
    out: dict = {}
    refetch = root / "st_flag_refetch_20261210" / "audit.json"
    if refetch.exists():
        try:
            rf = json.loads(refetch.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            rf = None
        if rf is not None:
            # 68 号原审计把 updated/empty/rows 放在 update_stats 里，failed 只留前 20 条。
            # 这里摊平到顶层，并用 稀疏 − 成功 − 空 推得失败总数（打 derived 标记，
            # 不把推导值伪装成记录值）。
            us = rf.get("update_stats") or {}
            for key in ("updated", "empty", "rows"):
                if rf.get(key) is None and us.get(key) is not None:
                    rf[key] = us[key]
            if rf.get("failed_count") is None:
                total = int(rf.get("sparse_before", 0))
                done = int(rf.get("updated") or 0) + int(rf.get("empty") or 0)
                rf["failed_count"] = max(0, total - done)
                rf["failed_count_derived"] = True
            out["refetch"] = rf
    restore = root / "st_flag_restore_20261210" / "restore_audit.json"
    if restore.exists():
        try:
            out["restore"] = json.loads(restore.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
    return out or None


def _dividend_gate(store: ParquetStore, eligible: list[str], end: pd.Timestamp) -> dict:
    """股息策略门槛：符号级分红覆盖率（预注册 §候选策略末段）。"""
    try:
        div = load_dividend_panel(store)
    except Exception as exc:  # noqa: BLE001  分红数据缺失不能拖垮主比较
        print(f"[warn] 分红面板读取失败：{exc}", flush=True)
        div = pd.DataFrame(columns=["date", "symbol", "dividend"])
    if div.empty:
        return {"coverage": 0.0, "passed": False,
                "symbols_with_dividend": 0, "symbols_checked": len(eligible),
                "records": 0, "secondary_run": False,
                "window": [TRAIN_START.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")]}
    d = div.copy()
    d["date"] = pd.to_datetime(d["date"], errors="coerce")
    d = d[(d["date"] >= TRAIN_START) & (d["date"] <= end)]
    have = set(d["symbol"].astype(str))
    checked = set(map(str, eligible))
    coverage = len(have & checked) / max(1, len(checked))
    return {"coverage": float(coverage), "passed": bool(coverage >= DIVIDEND_GATE),
            "symbols_with_dividend": int(len(have & checked)),
            "symbols_checked": int(len(checked)), "records": int(len(d)),
            "secondary_run": False,
            "window": [TRAIN_START.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")]}


def _deviations(end: pd.Timestamp, st_last: pd.Timestamp,
                st_audit: dict, div: dict, repair: dict | None = None) -> list[str]:
    """预注册 §参数与时间切分要求：口径与文件不一致时先写偏差记录。"""
    rf = (repair or {}).get("refetch") or {}
    repair_notes = []
    if rf:
        repair_notes = [
            f"ST 数据修复**未完全达标**：68 号重抓 {rf.get('sparse_before')} 只稀疏标的，"
            f"成功 {rf.get('updated', '?')}、返回空 {rf.get('empty', '?')}、失败 "
            f"{rf.get('failed_count', '?')}"
            f"{'（推导值）' if rf.get('failed_count_derived') else ''}"
            "（baostock 账号被限流/列入黑名单：「10001011 黑名单用户」）。"
            "被删除后未抓回标的的原始行已从备份回滚，"
            f"表内无零记录标的；仍有 {rf.get('still_below_gate')} 只低于 95% 覆盖。"
            "预注册 §1 的放行条件（failed 为空）未满足，本轮是在**部分修复**的数据上运行，"
            "结论只对本轮实际样本成立。",
        ]
    return repair_notes + [
        "数据结束日取三个约束的最小值：价格完整日、沪深300 最后交易日、"
        f"ST 表最后记录日（{st_last.strftime('%Y-%m-%d')}），本轮为 {end.strftime('%Y-%m-%d')}。"
        "行情可能比它更新，但之后无法判定当日 ST 状态，故不纳入。",
        f"历史 ST 只认当日记录：{st_audit['unknown_rows']:,} 个股票日因状态未知被剔除。"
        "『有记录』不等于『记录完整』——仍有标的只有零星几条记录，历史实际被整段剔除；"
        "覆盖缺口的口径与分布见 67 号覆盖审计（第一轮目录下的 ST_COVERAGE_APPENDIX.md）。",
            "执行日缺 ST 记录时按 ST 处理（2026-07-06 前 ±5%，之后 ±10%）；2026H2 结果需在 D-132 规则时间线下复核。",
        "因子截面排名在**严格 ST 剔除之后**重算（D-071/D-118 口径），"
        "避免先在含 ST 的全池排名、再拿严格样本选股。",
        "主板等权控制组按每日等权、不含成本计算，是理论暴露基准，"
        "不是可交易组合；其换手/费用列为空。",
        "引擎按目标权重撮合，不含 100 股整手与最小单笔金额约束；"
        "小额账户可复制性须另做预算回放（02/62 口径）。",
        "约束订单只给「停牌 + 涨跌停」合计，未再拆分（引擎 n_skipped 单项计数）。",
        f"股息因子不进入主比较：符号级覆盖率 {div['coverage']:.2%}，"
        f"门槛 {DIVIDEND_GATE:.0%}{'已达' if div['passed'] else '未达'}；"
        "次级比较本次未执行，不据此判优。",
        "本报告未使用任何券商接口、未触碰账户注册表/账本/挂单/自动交易链路。",
    ]


if __name__ == "__main__":
    main()
