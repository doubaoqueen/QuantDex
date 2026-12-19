"""第 69 步：第二轮冠军（lowturn_1f Top10/60）的数据脏污压力测试。

回答一个具体问题：+65.23% 的 OOS 收益**是否来自脏数据**（错误复权、异常跳变、
停牌/退市处理、单日运气），而不是策略本身。

只读：第二轮产物（holdings/nav/summary）+ market/daily + meta/st_flag + PIT。
只写：新目录 research_results/mainboard_r2_champion_stress_20261210/ 与新报告；
不改第一/第二轮任何既有产物。

用法：python scripts/69_r2_champion_stress.py
"""
from __future__ import annotations

import json

import pandas as pd

import _bootstrap  # noqa: F401
from config import STORE_DIR
from src.analysis.mainboard_tournament import ensure_new_paths
from src.data import universe
from src.data.storage import ParquetStore

RUN_ID = "mainboard_tournament_r2_20261210"
ARM = "lowturn_1f"
OUT_ID = "mainboard_r2_champion_stress_20261210"
LIMIT_MAIN = 0.10      # 主板 ±10%，留 1pp 容差判断"不可能的单日跳变"
LIMIT_TOL = 0.11
EARNINGS_DAYS = 250


def _sym6(s):
    s = str(s).strip()
    return s.zfill(6) if s.isdigit() and len(s) < 6 else s


def _adj_factor(store: ParquetStore, sym: str):
    """前复权因子（除权日 → foreAdjustFactor）；无文件返回 None。"""
    try:
        df = store.read("fin_bs", f"{sym}__adjfactor",
                        columns=["dividOperateDate", "foreAdjustFactor"])
    except Exception:  # noqa: BLE001
        return None
    if df is None or len(df) == 0:
        return None
    s = pd.Series(pd.to_numeric(df["foreAdjustFactor"], errors="coerce").to_numpy(),
                  index=pd.to_datetime(df["dividOperateDate"], errors="coerce"))
    s = s.dropna().sort_index()
    return s if len(s) else None


def price_audit(store: ParquetStore, symbols, start, end,
                calendar: pd.DatetimeIndex) -> pd.DataFrame:
    """逐标的：复权一致性（qfq→真实价的日收益）、异常跳变、停牌缺口。"""
    rows = []
    for sym in symbols:
        rec = {"symbol": sym, "has_qfq": False, "has_adjfactor": False,
               "n_rows": 0, "first": None, "last": None,
               "max_abs_daily_qfq": None, "max_abs_raw_daily": None,
               "n_days_over_limit": 0, "n_raw_days_over_limit": 0,
               "suspended_days": None}
        try:
            q = store.read("daily", f"{sym}__qfq", columns=["date", "close"])
        except Exception:  # noqa: BLE001
            rows.append(rec)
            continue
        q["date"] = pd.to_datetime(q["date"])
        q = q.sort_values("date")
        rec.update(has_qfq=True, n_rows=int(len(q)),
                   first=q["date"].min(), last=q["date"].max())
        qr = q.set_index("date")["close"].pct_change()
        qr = qr[(qr.index >= start) & (qr.index <= end)]
        rec["max_abs_daily_qfq"] = float(qr.abs().max()) if len(qr) else None
        rec["n_days_over_limit"] = int((qr.abs() > LIMIT_TOL).sum())

        # 复权一致性：真实价 = qfq / 前复权因子；真实价的日收益必须服从主板 ±10% 限制
        af = _adj_factor(store, sym)
        if af is not None:
            rec["has_adjfactor"] = True
            idx = af.index.union(pd.DatetimeIndex(q["date"]))
            fac = af.reindex(idx).ffill().bfill().reindex(pd.DatetimeIndex(q["date"]))
            raw = pd.Series(q["close"].to_numpy() / fac.to_numpy(),
                            index=pd.DatetimeIndex(q["date"]))
            raw_ret = raw.pct_change()
            raw_ret = raw_ret[(raw_ret.index >= start) & (raw_ret.index <= end)]
            rec["max_abs_raw_daily"] = float(raw_ret.abs().max()) if len(raw_ret) else None
            # 除权日真实价本来就会跳空（送转/派息），能由因子变化解释的不算脏数据；
            # 只有"价格跳空但因子没动"才是真正的数据错误。
            fac_prev = fac.shift(1)
            changed = (fac / fac_prev - 1.0).abs() > 1e-9
            over = raw_ret.abs() > LIMIT_TOL
            explained = over & changed.reindex(raw_ret.index).fillna(False)
            rec["n_corporate_action_days"] = int(changed.reindex(raw_ret.index).fillna(False).sum())
            rec["n_unexplained_raw_gaps"] = int((over & ~explained).sum())
            rec["n_raw_days_over_limit"] = int(over.sum())

        span = calendar[(calendar >= max(q["date"].min(), start))
                        & (calendar <= min(q["date"].max(), end))]
        rec["suspended_days"] = int(len(span.difference(pd.DatetimeIndex(q["date"]))))
        rows.append(rec)
    return pd.DataFrame(rows)


def contribution(store: ParquetStore, holdings: pd.DataFrame,
                 oos_index: pd.DatetimeIndex) -> pd.Series:
    """按调仓权重（阶梯持有）近似拆解各标的对组合收益的贡献（忽略漂移与成本）。"""
    holdings = holdings.copy()
    holdings["date"] = pd.to_datetime(holdings["date"])
    holdings["symbol"] = holdings["symbol"].map(_sym6)
    rets = {}
    for sym in holdings["symbol"].unique():
        try:
            d = store.read("daily", f"{sym}__qfq", columns=["date", "close"])
        except Exception:  # noqa: BLE001
            continue
        d["date"] = pd.to_datetime(d["date"])
        rets[sym] = d.sort_values("date").set_index("date")["close"].pct_change()

    reb = sorted(holdings["date"].unique())
    contrib = {}
    for i, day in enumerate(oos_index):
        active = [d for d in reb if d <= day]
        if not active:
            continue
        w = holdings[holdings["date"] == active[-1]].set_index("symbol")["weight"]
        for sym, weight in w.items():
            r = rets.get(sym)
            if r is None or day not in r.index:
                continue
            contrib[sym] = contrib.get(sym, 0.0) + float(weight) * float(r.loc[day])
    return pd.Series(contrib).sort_values(ascending=False)


def main() -> None:
    out_dir = STORE_DIR / "research_results" / OUT_ID
    report_path = STORE_DIR / "reports" / f"{OUT_ID}.md"
    ensure_new_paths(out_dir, report_path)

    src = STORE_DIR / "research_results" / RUN_ID
    if not (src / "summary.json").exists():
        raise SystemExit(f"先跑 66 号第二轮：缺少 {src / 'summary.json'}")
    summary = json.loads((src / "summary.json").read_text(encoding="utf-8"))
    arm = next(a for a in summary["arms"] if a["arm"] == ARM)
    nav = pd.read_parquet(src / f"nav_{ARM}.parquet")["nav"]
    nav.index = pd.to_datetime(nav.index)
    holdings = pd.read_parquet(src / f"holdings_{ARM}.parquet")

    store = ParquetStore()
    pit = universe.load_mainboard_pit(store)
    pit["symbol"] = pit["symbol"].map(_sym6)
    held = sorted({_sym6(s) for s in holdings["symbol"]})
    start, end = nav.index[0], nav.index[-1]

    cal = store.read("daily", "000300__none", columns=["date"]) if store.exists(
        "daily", "000300__none") else None
    if cal is not None:
        calendar = pd.DatetimeIndex(pd.to_datetime(cal["date"]).unique()).sort_values()
    else:
        calendar = pd.DatetimeIndex(pd.bdate_range(start, end))
    calendar = calendar[(calendar >= start) & (calendar <= end)]
    pa = price_audit(store, held, start, end, calendar)
    pout = pit.set_index("symbol")
    pa["out_date"] = pa["symbol"].map(lambda s: pout.loc[s, "out_date"] if s in pout.index else pd.NaT)
    pa["delisted_in_window"] = pa["out_date"].notna() & (pd.to_datetime(pa["out_date"]) <= end)

    ret = nav.pct_change().fillna(0.0)
    total = float(nav.iloc[-1] - 1.0)
    clipped = (1 + ret.clip(-LIMIT_TOL, LIMIT_TOL)).prod() - 1

    def _drop_best(k):
        keep = ret.drop(ret.nlargest(k).index)
        return float((1 + keep).prod() - 1)

    def _sub(a, b):
        seg = ret[(ret.index >= pd.Timestamp(a)) & (ret.index <= pd.Timestamp(b))]
        return float((1 + seg).prod() - 1)

    series = pd.read_parquet(src / "oos_series.parquet")
    tails = {}
    for col in ("mainboard_ew", "csi300_total"):
        r = series[col].pct_change().fillna(0.0)
        tails[col] = {
            "total": float(series[col].iloc[-1] - 1.0),
            "drop_best_10d": float((1 + r.drop(r.nlargest(10).index)).prod() - 1.0),
            "drop_best_20d": float((1 + r.drop(r.nlargest(20).index)).prod() - 1.0),
        }

    contrib = contribution(store, holdings, pd.DatetimeIndex(nav.index))
    top_share = float(contrib.head(10).sum() / contrib.sum()) if contrib.sum() else None
    gross_neg = int((contrib < 0).sum())

    bad = pa[(pa["n_days_over_limit"] > 0) |
             (pa["n_unexplained_raw_gaps"] > 0) |
             (pa["delisted_in_window"].fillna(False))]
    worst_raw = (float(pa["max_abs_raw_daily"].dropna().max())
                 if pa["max_abs_raw_daily"].notna().any() else None)
    n_no_adj = int((~pa["has_adjfactor"].fillna(False)).sum())
    suspended_max = int(pa["suspended_days"].fillna(0).max())

    payload = {
        "generated": pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source_run": RUN_ID, "arm": ARM,
        "frozen_params": arm["oos"]["frozen_params"],
        "window": [str(start.date()), str(end.date())],
        "nav_total": total,
        "checks": {
            "n_held_symbols": len(held),
            "symbols_with_any_flag": int(len(bad)),
            "max_abs_daily_return": float(ret.abs().max()),
            "n_days_over_limit": int((ret.abs() > LIMIT_TOL).sum()),
            "max_symbol_raw_daily_return": worst_raw,
            "unexplained_raw_gaps": int(pa["n_unexplained_raw_gaps"].fillna(0).sum()),
            "corporate_action_days": int(pa["n_corporate_action_days"].fillna(0).sum()),
            "symbols_without_adjfactor": n_no_adj,
            "max_suspended_days_one_symbol": suspended_max,
            "trading_days_in_window": int(len(calendar)),
            "delisted_in_window": int(pa["delisted_in_window"].fillna(False).sum()),
            "total_with_clipped_returns": float(clipped),
            "total_drop_best_5d": _drop_best(5),
            "total_drop_best_10d": _drop_best(10),
            "total_drop_best_20d": _drop_best(20),
            "subperiod_2022_2023": _sub("2022-01-01", "2023-12-31"),
            "subperiod_2024": _sub("2024-01-01", "2024-12-31"),
            "subperiod_2025_2026": _sub("2025-01-01", "2026-12-31"),
            "benchmark_tails": tails,
            "top10_symbol_contribution_share": top_share,
            "symbols_with_negative_contribution": gross_neg,
            "top5_contributors": {k: round(v, 6) for k, v in contrib.head(5).items()},
        },
        "flagged_rows": bad[["symbol", "n_days_over_limit", "n_unexplained_raw_gaps",
                             "n_corporate_action_days", "max_abs_raw_daily",
                             "suspended_days", "delisted_in_window"]].to_dict("records"),
        "price_audit": pa.assign(**{c: pa[c].astype(str) for c in ("first", "last", "out_date")}
                                 ).to_dict("records"),
    }
    out_dir.mkdir(parents=True, exist_ok=False)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    (out_dir / "stress.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    c = payload["checks"]
    lines = [
        f"# 压力测试：{ARM} 冠军收益是否来自脏数据",
        "",
        f"> 来源：{RUN_ID}（冻结参数 {arm['oos']['frozen_params']['name']}，"
        f"OOS {start.date()}~{end.date()}，总收益 {total:.2%}）。",
        "> 本文件只做数据质量与稳健性检验，不改动任何既有产物。",
        "",
        "## 1. 逐标的复权一致性（最关键的脏数据来源）",
        "",
        f"- 持仓涉及 **{len(held)}** 只标的；窗口内交易日 **{len(calendar)}** 个",
        f"- qfq 日收益超 {LIMIT_TOL:.0%} 的标的数：**{int((pa['n_days_over_limit'] > 0).sum())}**"
        "（回测用的就是 qfq；除权日可略超限，属正常）",
        f"- 可解释的除权日（因子当日变化）：**{c['corporate_action_days']}** 个",
        f"- **无法用公司行为解释的真实价跳空**（真脏数据）："
        f"**{c['unexplained_raw_gaps']}** 处；最大单日跳空 "
        f"{('%.2f%%' % (worst_raw * 100)) if worst_raw is not None else '—'}",
        f"- 无前复权因子文件（该项检验跳过）的标的：**{n_no_adj}** 只",
        f"- 窗口内退市的持仓标的：**{c['delisted_in_window']}** 只",
        f"- 单只最长停牌缺口：**{suspended_max}** 个工作日",
        f"- 被任何一项标记的标的：**{c['symbols_with_any_flag']}** 只",
        "",
        "## 2. 组合层面的异常日与尾部依赖",
        "",
        "| 检验 | 结果 |",
        "|---|---:|",
        f"| 原始 OOS 总收益 | {total:.2%} |",
        f"| 单日最大 \\|收益\\| | {c['max_abs_daily_return']:.2%} |",
        f"| 把日收益截断在 ±{LIMIT_TOL:.0%} 后 | {clipped:.2%} |",
        f"| 剔除最好的 5 天 | {c['total_drop_best_5d']:.2%} |",
        f"| 剔除最好的 10 天 | {c['total_drop_best_10d']:.2%} |",
        f"| 剔除最好的 20 天 | {c['total_drop_best_20d']:.2%} |",
        "",
        "同口径对照组（剔除同样多的最好交易日）：",
        "",
        "| 组 | 总收益 | 剔除最好 10 天 | 剔除最好 20 天 |",
        "|---|---:|---:|---:|",
        f"| {ARM} | {total:.2%} | {c['total_drop_best_10d']:.2%} | {c['total_drop_best_20d']:.2%} |",
        f"| 主板等权 | {tails['mainboard_ew']['total']:.2%} | "
        f"{tails['mainboard_ew']['drop_best_10d']:.2%} | "
        f"{tails['mainboard_ew']['drop_best_20d']:.2%} |",
        f"| 沪深300全收益 | {tails['csi300_total']['total']:.2%} | "
        f"{tails['csi300_total']['drop_best_10d']:.2%} | "
        f"{tails['csi300_total']['drop_best_20d']:.2%} |",
        "",
        "## 3. 分区间稳定性",
        "",
        "| 区间 | 收益 |",
        "|---|---:|",
        f"| 2022–2023 | {c['subperiod_2022_2023']:.2%} |",
        f"| 2024 | {c['subperiod_2024']:.2%} |",
        f"| 2025–2026 | {c['subperiod_2025_2026']:.2%} |",
        "",
        "## 4. 收益集中度（近似归因，忽略漂移与成本）",
        "",
        f"- 贡献最大的 10 只占全部贡献的 **{c['top10_symbol_contribution_share']:.1%}**；"
        f"负贡献标的 {c['symbols_with_negative_contribution']} 只",
        f"- 前 5 名：{c['top5_contributors']}",
        "",
        "## 5. 结论口径",
        "",
        "- 若第 1 节全为零/极小、第 2 节截断后与原始一致，则收益**不能**由脏价格、"
        "错误复权或单日跳变解释；",
        "- 第 2 节只说明对尾部日期的依赖程度，不构成显著性检验；",
        "- 第 3 节用于判断是否只是某一年/某一行情的运气。",
        "",
    ]
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f">> {ARM}: total={total:.2%} clipped={clipped:.2%} "
          f"flags={c['symbols_with_any_flag']} max_raw_daily={worst_raw} "
          f"delisted={c['delisted_in_window']} suspended_max={suspended_max}", flush=True)
    print(f">> wrote {out_dir} and {report_path}", flush=True)


if __name__ == "__main__":
    main()