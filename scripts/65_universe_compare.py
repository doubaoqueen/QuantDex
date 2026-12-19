"""第 65 步：两池回测对比——沪深300 成分 vs 无门槛主板全池（D-124，2026-12-08）。

回答的问题（用户 2026-12-08 指认）：项目长期把「沪深300」当股票池，被误读成
「沪深两市 300 只」；真正能买的是**无门槛主板**（~3000 只）。同一策略、同一
Top50/20、同一成本口径，两个池子差多少？差在哪？

口径（与 05/06 完全一致）：
  - 策略线：05 的 nav_*.parquet（全样本）、06 的 nav_oos_*.parquet（walk-forward 样本外）；
  - 池内等权：ew_*.parquet（同 PIT + 同日 ST 剔除）——区分"选股 alpha"与"宽池 beta"；
  - 基准：沪深300 全收益近似（价格指数 + 2%/年股息），两池同基准才可比；
  - 对比窗口取两条净值曲线的交集（两池终点可能差一天）。

产物：
  research_results/universe_compare.parquet   长表（每池每指标一行）
  research_results/universe_compare.json      前端 /api/universe_compare 直接读
  reports/universe_compare.md                 人读版（含结论与风险提示）

用法：python scripts/65_universe_compare.py [top_n] [rebalance] [strategy]
"""
import json
import sys
from pathlib import Path

import _bootstrap  # noqa: F401
import numpy as np
import pandas as pd

from config import STORE_DIR
from src.backtest.portfolio import benchmark_total_return
from src.data.market import get_kline
from src.data.storage import ParquetStore

UNIVERSES = [
    ("csi300", "沪深300 成分（D-028 旧口径）", ""),
    ("mainboard", "无门槛主板全池（D-124）", "_mb"),
]
DOWNSAMPLE = 600


def _read_nav(path: Path):
    """读净值文件。05/06 写的是 date 索引 + nav 列；兼容 date 列的老格式。"""
    if not path.exists():
        return None
    df = pd.read_parquet(path)
    if "date" in df.columns:
        idx = pd.to_datetime(df["date"])
    else:
        idx = pd.to_datetime(df.index)
    col = "nav" if "nav" in df.columns else df.columns[0]
    return pd.Series(df[col].to_numpy(float), index=idx).sort_index()


def _read_ret(path: Path):
    """读池内等权日收益（05 写的 date+ret 长表）。"""
    if not path.exists():
        return None
    df = pd.read_parquet(path)
    if "date" in df.columns:
        idx = pd.to_datetime(df["date"])
    else:
        idx = pd.to_datetime(df.index)
    col = "ret" if "ret" in df.columns else df.columns[0]
    return pd.Series(df[col].to_numpy(float), index=idx).sort_index()


def _num(v):
    """numpy/NaN → JSON 安全的 float/None（default=str 会把数字变成字符串）。"""
    if v is None:
        return None
    try:
        f = float(v)
        return None if not np.isfinite(f) else f
    except (TypeError, ValueError):
        return v


def _rows_json(df: pd.DataFrame) -> list:
    out = []
    for r in df.to_dict("records"):
        row = {}
        for k, v in r.items():
            if isinstance(v, (bool, str)) or v is None:
                row[k] = v
            elif isinstance(v, (int, np.integer)):
                row[k] = int(v)
            else:
                row[k] = _num(v)
        out.append(row)
    return out


def _stats(nav: pd.Series) -> dict:
    r = nav.pct_change().dropna()
    n = len(r)
    if n < 2:
        return {}
    total = float(nav.iloc[-1] / nav.iloc[0] - 1)
    ann = float((1 + total) ** (250 / n) - 1)
    vol = float(r.std() * np.sqrt(250))
    dd = (nav / nav.cummax() - 1).min()
    return {"total": total, "ann": ann, "vol": vol,
            "sharpe": float((ann - 0.018) / vol) if vol > 0 else float("nan"),
            "mdd": float(dd), "calmar": float(ann / abs(dd)) if dd < 0 else float("nan"),
            "days": int(n)}


def _yearly(nav: pd.Series) -> dict:
    out = {}
    for y, g in nav.groupby(nav.index.year):
        if len(g) > 2:
            out[int(y)] = float(g.iloc[-1] / g.iloc[0] - 1)
    return out


def _downsample(idx, series: dict):
    n = len(idx)
    step = max(1, int(np.ceil(n / DOWNSAMPLE)))
    keep = list(range(0, n, step))
    if keep[-1] != n - 1:
        keep.append(n - 1)
    return {
        "dates": [str(idx[i].date()) for i in keep],
        **{k: [None if v is None else round(float(v[i]), 4) for i in keep]
           for k, v in series.items()},
    }


def main() -> None:
    top_n = int(sys.argv[1]) if len(sys.argv) > 1 else 50
    reb = int(sys.argv[2]) if len(sys.argv) > 2 else 20
    strategy = sys.argv[3] if len(sys.argv) > 3 else "corrected"
    strat_suffix = {"dividend": "_div", "topkdrop": "_tk"}.get(strategy, "")
    store = ParquetStore()
    base_tag = f"000300_top{top_n}_reb{reb}{strat_suffix}"

    # ---- 基准（沪深300 全收益近似）----
    bench_ret = None
    try:
        b = get_kline("000300", adjust="none", store=store)
        bench_ret = benchmark_total_return(b.set_index("date")["close"])
    except Exception as e:  # noqa: BLE001
        print(f"[warn] 基准加载失败: {e}")

    # ---- 读两条主净值 ----
    navs = {}
    for key, label, sfx in UNIVERSES:
        navs[key] = _read_nav(STORE_DIR / "portfolio_results" / f"nav_{base_tag}{sfx}.parquet")
        if navs[key] is None:
            print(f"[warn] 缺少 {key} 全样本净值（nav_{base_tag}{sfx}.parquet）——先跑 05")
    if any(v is None for v in navs.values()):
        raise SystemExit("两池净值不全，先跑：\n"
                         f"  python scripts/05_portfolio_backtest.py 000300 {top_n} {reb} {strategy}\n"
                         f"  python scripts/05_portfolio_backtest.py 000300 {top_n} {reb} {strategy} --universe mainboard")

    start = max(s.index[0] for s in navs.values())
    end = min(s.index[-1] for s in navs.values())
    print(f">> 对比窗口 {start.date()} ~ {end.date()}（两池交集）")

    rows = []
    yearly = {}
    series = {}
    for key, label, sfx in UNIVERSES:
        nav = navs[key]
        nav = nav[(nav.index >= start) & (nav.index <= end)]
        nav = nav / nav.iloc[0]
        st = _stats(nav)
        yearly[key] = _yearly(nav)
        # 池内等权（同窗口、同起点归一）
        ew = _read_ret(STORE_DIR / "portfolio_results" / f"ew_{base_tag}{sfx}.parquet")
        ew_st = {}
        if ew is not None:
            ew = ew[(ew.index >= start) & (ew.index <= end)]
            ew = (1 + ew).cumprod()
            ew = ew / ew.iloc[0]
            ew_st = _stats(ew)
        # 基准同窗口
        bst = {}
        if bench_ret is not None:
            # 首日 pct_change 为 NaN，不填 0 会让 cumprod 整条变 NaN（基准统计全空）
            br = bench_ret[(bench_ret.index >= start) & (bench_ret.index <= end)].fillna(0.0)
            bnav = (1 + br).cumprod()
            bst = _stats(bnav / bnav.iloc[0])
        # 权重文件里的标的数（池宽的直接证据）
        wp = STORE_DIR / "portfolio_results" / f"weights_{base_tag}{sfx}.parquet"
        n_assets = None
        if wp.exists():
            try:
                n_assets = int(pd.read_parquet(wp).shape[1])
            except Exception:  # noqa: BLE001
                pass
        rows.append({"universe": key, "label": label, "n_assets": n_assets,
                     **st,
                     "ew_total": ew_st.get("total"), "ew_ann": ew_st.get("ann"),
                     "ew_mdd": ew_st.get("mdd"),
                     "bench_total": bst.get("total"), "bench_ann": bst.get("ann"),
                     "excess_total": (st["total"] - bst["total"]) if bst else None,
                     "alpha_vs_ew": (st["total"] - ew_st["total"]) if ew_st else None})
        series[key] = nav.reindex(nav.index)
        if not ew_st:
            series[f"{key}_ew"] = None
        else:
            series[f"{key}_ew"] = ew

    # ---- walk-forward（样本外）----
    wf_navs = {}
    for key, label, sfx in UNIVERSES:
        wf_navs[key] = _read_nav(STORE_DIR / "walkforward_results" / f"nav_oos_000300{strat_suffix}{sfx}.parquet")
    wf = {}
    if all(v is not None for v in wf_navs.values()):
        ws = max(s.index[0] for s in wf_navs.values())
        we = min(s.index[-1] for s in wf_navs.values())
        for key, label, sfx in UNIVERSES:
            s = wf_navs[key]
            s = s[(s.index >= ws) & (s.index <= we)]
            s = s / s.iloc[0]
            st = _stats(s)
            ir = None
            if bench_ret is not None:
                rr = s.pct_change().dropna()
                bb = bench_ret.reindex(rr.index).fillna(0.0)
                exc = rr - bb
                ir = float(exc.mean() / exc.std() * np.sqrt(250)) if exc.std() > 0 else None
            # WF 相对**自己池子等权**的超额——剔除宽池 beta 后才看得见选股能力
            ir_ew = None
            ew_ann = None
            ew = _read_ret(STORE_DIR / "portfolio_results" / f"ew_{base_tag}{sfx}.parquet")
            if ew is not None:
                ew = ew[(ew.index >= ws) & (ew.index <= we)]
                if len(ew) > 2:
                    ewr = ew.reindex(rr.index).fillna(0.0)
                    diff = rr - ewr
                    ir_ew = (float(diff.mean() / diff.std() * np.sqrt(250))
                             if diff.std() > 0 else None)
                    ew_ann = float((1 + ew).prod() ** (250 / len(ew)) - 1)
            pf = STORE_DIR / "walkforward_results" / f"folds_000300{strat_suffix}{sfx}.parquet"
            picks = {}
            if pf.exists():
                try:
                    f = pd.read_parquet(pf)
                    for c in f["combo"]:
                        t = tuple(c) if isinstance(c, (list, tuple)) else tuple(c)
                        picks[t] = picks.get(t, 0) + 1
                except Exception:  # noqa: BLE001
                    pass
            wf[key] = {"ann": st.get("ann"), "mdd": st.get("mdd"),
                       "total": st.get("total"), "ir": ir,
                       "ew_ann": ew_ann, "ir_vs_ew": ir_ew,
                       "alpha_vs_ew": (st.get("ann") - ew_ann) if ew_ann is not None else None,
                       "n_folds": sum(picks.values()), "picks": {str(k): v for k, v in picks.items()}}
    else:
        print("[warn] walk-forward 产物不全，跳过样本外对比（06 未跑 mainboard）")

    # ---- 逐年表 ----
    years = sorted(set().union(*[set(y.keys()) for y in yearly.values()]))
    yearly_rows = [{"year": y,
                    **{f"{k}_ret": yearly[k].get(y) for k, _, _ in UNIVERSES}}
                   for y in years]

    # ---- 落盘 ----
    out = STORE_DIR / "research_results"
    out.mkdir(parents=True, exist_ok=True)
    cmp_df = pd.DataFrame(rows)
    cmp_df.to_parquet(out / "universe_compare.parquet", index=False)

    idx = series["csi300"].index.union(series["mainboard"].index).sort_values()
    plot_series = {}
    for k, s in series.items():
        if s is None:
            continue
        plot_series[k] = s.reindex(idx).ffill().to_numpy()
    payload = {
        "generated": pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S"),
        "window": [str(start.date()), str(end.date())],
        "strategy": strategy, "top_n": top_n, "rebalance": reb,
        "rows": _rows_json(cmp_df),
        "yearly": [{k: (int(v) if k == "year" else _num(v)) for k, v in r.items()}
                   for r in yearly_rows],
        "wf": wf,
        "series": _downsample(idx, plot_series),
        "note": "两池同策略/同 TopN/同调仓/同成本；基准=沪深300 全收益近似；"
                "ew=池内等权（同 PIT+ST 口径），alpha_vs_ew=策略减等权",
    }
    (out / "universe_compare.json").write_text(
        json.dumps(payload, ensure_ascii=False, default=str), encoding="utf-8")

    # ---- 控制台 ----
    print()
    print("== 两池对比（全样本，同窗口）==")
    show = cmp_df.copy()
    for c in ("total", "ann", "mdd", "bench_total", "excess_total", "ew_total", "alpha_vs_ew"):
        if c in show:
            show[c] = (show[c] * 100).round(2)
    print(show[["label", "n_assets", "total", "ann", "mdd", "bench_total",
                "excess_total", "ew_total", "alpha_vs_ew"]].to_string(index=False))
    if wf:
        print()
        print("== walk-forward 样本外 ==")
        for key, label, _ in UNIVERSES:
            w = wf[key]
            ir_ew = f"{w['ir_vs_ew']:.2f}" if w.get("ir_vs_ew") is not None else "—"
            alpha_ew = (f"{w['alpha_vs_ew'] * 100:.2f}%" if w.get("alpha_vs_ew") is not None
                        else "—")
            print(f"  {label}: 年化 {w['ann'] * 100:.2f}% | MDD {w['mdd'] * 100:.2f}% "
                  f"| vs300 IR {w['ir']:.2f} | vs池内等权 IR {ir_ew} / 年化差 {alpha_ew}"
                  f" | 折数 {w['n_folds']}")
    print()
    print("== 逐年收益（%）==")
    for r in yearly_rows:
        print(f"  {r['year']}: CSI300 {r.get('csi300_ret', float('nan')) * 100:6.2f}"
              f" | 主板 {r.get('mainboard_ret', float('nan')) * 100:6.2f}")

    # ---- markdown ----
    md = ["# 两池回测对比：沪深300 成分 vs 无门槛主板全池（D-124）", "",
          f"- 生成：{payload['generated']}",
          f"- 窗口：{payload['window'][0]} ~ {payload['window'][1]}（两池交集）",
          f"- 策略：{strategy}，Top{top_n}，{reb} 交易日调仓；成本口径与 05 一致", "",
          "## 全样本", "",
          "| 池 | 标的数 | 总收益 | 年化 | 最大回撤 | 夏普 | 超额(vs 300) | 池内等权 | 策略−等权 |",
          "|---|---|---|---|---|---|---|---|---|"]
    for r in cmp_df.to_dict("records"):
        def pct(v):
            return "—" if v is None or (isinstance(v, float) and np.isnan(v)) else f"{v * 100:.2f}%"
        md.append(f"| {r['label']} | {r['n_assets']} | {pct(r['total'])} | {pct(r['ann'])} | "
                  f"{pct(r['mdd'])} | {r['sharpe']:.2f} | {pct(r['excess_total'])} | "
                  f"{pct(r['ew_total'])} | {pct(r['alpha_vs_ew'])} |")
    if wf:
        md += ["", "## walk-forward 样本外", "",
               "| 池 | 年化 | 最大回撤 | vs300 IR | vs 池内等权 IR |", "|---|---|---|---|---|"]
        for key, label, _ in UNIVERSES:
            w = wf[key]
            ir_ew = f"{w['ir_vs_ew']:.2f}" if w.get("ir_vs_ew") is not None else "—"
            md.append(f"| {label} | {w['ann'] * 100:.2f}% | {w['mdd'] * 100:.2f}% | {w['ir']:.2f} | {ir_ew} |")
    md += ["", "## 逐年", "", "| 年份 | CSI300 成分 | 无门槛主板 |", "|---|---|---|"]
    for r in yearly_rows:
        md.append(f"| {r['year']} | {r.get('csi300_ret', float('nan')) * 100:.2f}% | "
                  f"{r.get('mainboard_ret', float('nan')) * 100:.2f}% |")
    # 实操预算（62 号主板池回放，若已生成）：整手/最低佣金约束下，小资金到底能复现多少
    mb_budget = STORE_DIR / "research_results" / "mini_budget_replay_mb.parquet"
    if mb_budget.exists():
        try:
            b = pd.read_parquet(mb_budget)
            b = b[b["segment"] == "全样本 2018-2026"].sort_values("budget")
            md += ["", "## 实操预算（主板池，62 号回放；整手+最低佣金+现金约束）", "",
                   "| 预算 | 平均持仓 | 平均仓位 | 回放年化 | 回放−引擎(pp) |",
                   "|---|---|---|---|---|"]
            for r in b.to_dict("records"):
                md.append(f"| {int(r['budget']):,} | {r['avg_positions']:.0f} | "
                          f"{r['avg_invested'] * 100:.0f}% | {r['mini_ann'] * 100:.2f}% | "
                          f"{(r['mini_ann'] - r['ref_ann']) * 100:+.2f} |")
            md += ["", "读法：仓位（平均投入比例）决定了你实际跑的是不是同一个策略——"
                   "牛市里整手门槛抬升会让仓位自动缩水，回放年化与引擎的差额就是这份代价。"]
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 预算回放读取失败: {e}")

    md += ["", "## 读法（防误读）", "",
           "1. **策略 − 池内等权** 才是选股 alpha；去掉它之后剩下的差距是池子 beta（小盘/宽基暴露）。",
           "2. 主板池更宽、更小市值，天然带小盘 beta；不要把 beta 当能力。",
           "3. 是否可实操看 62 号预算回放（整手/最低佣金/现金约束），不看这里的名义净值。",
           "4. 两池都只做到 50 只等权；主板池更大时单票权重仍 2%，集中度不变。"]
    (STORE_DIR / "reports").mkdir(parents=True, exist_ok=True)
    (STORE_DIR / "reports" / "universe_compare.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print()
    print(f">> 已写 research_results/universe_compare.parquet / .json 与 reports/universe_compare.md")


if __name__ == "__main__":
    main()
