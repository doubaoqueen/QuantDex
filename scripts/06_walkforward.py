"""
第 6 步：walk-forward 防过拟合检验（多因子策略参数稳健性）。

对每个测试年 Y（2022~2026，2026 为部分年份）：
  1. 用 Y 之前全部数据做参数选择：在网格上计算训练段信息比率（IR），取最优；
  2. 用选中参数在 Y 段做样本外（OOS）评估。
输出：
  - 每年 fold 的 选择参数 / 训练 IR / 样本外 IR；
  - OOS 链式年度净值 vs 同区间基准；
  - 参数稳定性统计；
  - "全样本最优参数"（作弊口径）与 walk-forward 的差距 —— 量化过拟合的真实代价。

用法: python scripts/06_walkforward.py [000300] [corrected|dividend]
  dividend = 红利版（低换手+低波+股息率，D-027），产物文件带 _div 后缀
"""
import sys

import _bootstrap  # noqa: F401
import numpy as np
import pandas as pd

from config import STORE_DIR
from src.analysis.factors import build_factor_panel, load_st_flag
from src.backtest.portfolio import benchmark_total_return, run_portfolio_backtest
from src.data import financials, universe
from src.data.market import get_kline, load_price_matrix
from src.data.storage import ParquetStore
from src.strategies.multi_factor import (
    STRATEGY_FACTORS,
    composite_topn,
    snapshot_weights,
    topk_dropout_topn,
    turnover_lowvol_dividend_topn,
    turnover_lowvol_reversal_topn,
)

START_DATE = "20180101"
GRID = [(tn, rb) for tn in (20, 30, 50) for rb in (10, 20, 60)]
# 2018 只有一年数据，只能当训练段，所以 walk-forward 从 2019 开始——
# 这样样本外链能和"固定 50/20 全样本"放在同一条时间轴上比（D-048）。
TEST_YEARS = list(range(2019, 2027))
_W_CACHE: dict = {}
_ST_FLAG: pd.DataFrame | None = None      # D-118：按日 ST 标记（涨跌停判定用）


def metrics_of(res: dict, bench_ret: pd.Series) -> dict:
    nav = res["nav"]
    ret = res["daily_ret"]
    n = len(ret)
    if n == 0:
        return {"ann": np.nan, "ir": np.nan, "mdd": np.nan, "total": np.nan}
    ann = float(nav.iloc[-1] ** (250 / n) - 1)
    exc = ret - bench_ret.reindex(ret.index).fillna(0.0)
    ir = float(exc.mean() / exc.std() * np.sqrt(250)) if exc.std() > 0 else np.nan
    mdd = float((nav / nav.cummax() - 1).min())
    return {"ann": ann, "ir": ir, "mdd": mdd, "total": float(nav.iloc[-1] - 1)}


def _weights_for(panel: pd.DataFrame, combo, strategy: str) -> pd.DataFrame:
    """按 (策略, 参数) 缓存权重矩阵：网格搜索里同一组合会被重复用到多年，省重算。"""
    key = (strategy, combo)
    if key not in _W_CACHE:
        top_n, reb = combo
        if strategy == "corrected_2f":
            w = composite_topn(panel, STRATEGY_FACTORS["corrected_2f"],
                               top_n=top_n, rebalance_days=reb)
        elif strategy == "dividend":
            w = turnover_lowvol_dividend_topn(panel, top_n=top_n, rebalance_days=reb)
        elif strategy == "topkdrop":
            w = topk_dropout_topn(panel,
                                  [("turnover_20", -1), ("vol_20", -1), ("rev_5", -1)],
                                  topk=top_n, n_drop=5, rebalance_days=reb)
        else:
            w = turnover_lowvol_reversal_topn(panel, top_n=top_n, rebalance_days=reb)
        _W_CACHE[key] = w
    return _W_CACHE[key]


def run_combo(panel: pd.DataFrame, prices: pd.DataFrame, opens: pd.DataFrame, combo,
              dates: pd.DatetimeIndex, strategy: str = "corrected"):
    W = _weights_for(panel, combo, strategy)
    p = prices.loc[dates]
    W = W[W.index.isin(p.index)]
    if W.empty:
        return None
    # D-051：每折开局先建一次仓（用截至首日的截面分数），否则年初空仓，
    # 样本外曲线会出现 40~60 个交易日的横线（零收益），严重扭曲收益与波动率。
    first = p.index[0]
    if W.index[0] > first:
        row = snapshot_weights(panel, strategy, top_n=combo[0], asof=first)
        if row is not None:
            W = pd.concat([pd.DataFrame([row], index=[first]), W])
    return run_portfolio_backtest(
        W, p, fee=0.00025, min_fee=5.0, slippage=0.0005,
        stamp_duty=0.0005, transfer_fee=0.00001, limit_skip=True,
        init_capital=1_000_000.0,
        open_prices=opens.reindex(p.index),   # D-034 开盘执行
        statutory_costs=True,                 # D-118：印花税/过户费按成交日法定费率
        st_flag=_ST_FLAG)                     # D-118：主板 ST 当日按 ±5%


def main() -> None:
    index_code = sys.argv[1] if len(sys.argv) > 1 else "000300"
    strategy = sys.argv[2] if len(sys.argv) > 2 else "corrected"
    # D-106 事故守卫：未知策略名过去会静默落入 corrected 分支并覆盖其存档
    # （11-22 红利重跑误填 "50" → corrected 产物，日志与产物口径错位）——改为硬报错。
    if strategy not in ("corrected", "corrected_2f", "dividend", "topkdrop"):
        raise SystemExit(f"未知策略名 {strategy!r}（合法：corrected/corrected_2f/dividend/topkdrop）"
                         "——拒绝静默 fallback，防止产物覆盖错口径存档")
    store = ParquetStore()
    # D-124：股票池二选一（与 05 同口径）。csi300=指数 PIT 成分；mainboard=无门槛主板全池。
    universe_name = "csi300"
    if "--universe" in sys.argv:
        i = sys.argv.index("--universe")
        universe_name = sys.argv[i + 1] if i + 1 < len(sys.argv) else ""
    if universe_name not in ("csi300", "mainboard"):
        raise SystemExit(f"未知 --universe {universe_name!r}（合法：csi300 / mainboard）")
    if universe_name == "mainboard":
        pit = universe.load_mainboard_pit(store)
        symbols = sorted(pit["symbol"].unique())
        bench_code = "000300"
        uni_suffix = "_mb"
    else:
        pit = universe.load_pit_constituents(index_code, store)
        symbols = universe.pit_union_symbols(index_code, store)
        bench_code = index_code
        uni_suffix = ""
    print(f">> 股票池[{universe_name}]：{len(symbols)} 只历史并集，基准 {bench_code}")
    div_panel = None
    if strategy == "dividend":
        div_panel = financials.load_dividend_panel(store, symbols)
    # D-118：默认按**当日** ST 状态剔除（--st-today 回 D-071 旧口径对照）
    st_mode: bool | str = "today" if "--st-today" in sys.argv else True
    global _ST_FLAG
    _ST_FLAG = load_st_flag(store)
    print(f">> 构建 PIT 因子面板（{universe_name}，{len(symbols)} 只，strategy={strategy}）...")
    panel = build_factor_panel(store, symbols, start=START_DATE, exclude_st=st_mode,
                               pit_constituents=pit, dividend_panel=div_panel)
    _st = panel.attrs.get("st_filter") or {}
    print(f"   [st] 口径 {_st.get('mode')}：剔除 {_st.get('dropped', 0):,} 行"
          f"（当日 ST {_st.get('in_st', 0):,} / 回退剔除 {_st.get('fell_back_dropped', 0):,}），"
          f"表内最新日 {_st.get('as_of')}", flush=True)
    # D-050：价格用**全历史**（不按 PIT 删行），PIT 只用于"能不能买"。
    # 早先 panel.pivot 会留下非成分期间的价格空洞，引擎 ffill 补洞后把几年涨跌
    # 压成重回指数那天的一天假收益，样本外净值被系统性抬高。
    prices, opens = load_price_matrix(symbols, start=START_DATE, store=store)
    panel_dates = pd.DatetimeIndex(sorted(pd.to_datetime(panel["date"]).unique()))
    prices = prices.reindex(panel_dates)
    opens = opens.reindex(panel_dates)            # D-034 开盘执行
    print(f"   面板 {panel['date'].min().date()} ~ {panel['date'].max().date()}，"
          f"{panel['symbol'].nunique()} 只，{len(panel)} 行；"
          f"价格矩阵 {prices.shape[0]}×{prices.shape[1]}（全历史口径）")

    bench = get_kline(bench_code, adjust="none", store=store)
    # D-118：基准改全收益近似（价格指数 + 2%/年股息，D-096 强制口径①）
    bench_ret = benchmark_total_return(bench.set_index("date")["close"])

    # 价格用 qfq（收益已含分红），不再叠加现金分红；见 DECISIONS.md

    all_dates = prices.index
    folds = []
    oos_rets = []
    oos_bench = []

    for y in TEST_YEARS:
        y0 = pd.Timestamp(f"{y}-01-01")
        y1 = pd.Timestamp(f"{y + 1}-01-01")
        train_dates = all_dates[all_dates < y0]
        test_dates = all_dates[(all_dates >= y0) & (all_dates < y1)]
        if len(test_dates) < 30:
            continue

        # ---- 训练段参数选择 ----
        best, best_ir = None, -np.inf
        for combo in GRID:
            res = run_combo(panel, prices, opens, combo, train_dates, strategy)
            if res is None:
                continue
            m = metrics_of(res, bench_ret)
            if np.isfinite(m["ir"]) and m["ir"] > best_ir:
                best_ir, best = m["ir"], combo
        if best is None:
            continue

        # ---- 样本外评估 ----
        res_oos = run_combo(panel, prices, opens, best, test_dates, strategy)
        if res_oos is None:
            continue
        m_oos = metrics_of(res_oos, bench_ret)
        oos_rets.append(res_oos["daily_ret"])
        oos_bench.append(bench_ret.reindex(test_dates).fillna(0.0))
        folds.append({"test_year": y, "combo": best,
                      "train_ir": round(best_ir, 3),
                      "oos_ir": round(m_oos["ir"], 3),
                      "oos_ann": round(m_oos["ann"] * 100, 2),
                      "oos_mdd": round(m_oos["mdd"] * 100, 2)})

    # ---- 汇总 ----
    # 已知系统性小偏置（深检 2026-11-22 记录在案）：引擎首个交易日无收益
    # （无前收盘可算），每折 OOS 少计 1 天，8 折链共约 8 个交易日。方向保守、
    # 量级远小于裁决门槛，不改口径（改口径需 06/59/引擎同步）。
    oos = pd.concat(oos_rets).sort_index()
    ob = pd.concat(oos_bench).sort_index()
    nav_oos = (1.0 + oos).cumprod()
    nav_bench = (1.0 + ob).cumprod()
    total = float(nav_oos.iloc[-1] - 1)
    btotal = float(nav_bench.iloc[-1] - 1)
    ann = float(nav_oos.iloc[-1] ** (250 / len(oos)) - 1)
    exc = oos - ob
    ir = float(exc.mean() / exc.std() * np.sqrt(250)) if exc.std() > 0 else np.nan
    mdd = float((nav_oos / nav_oos.cummax() - 1).min())
    ann_exc = float(exc.mean() * 250)

    print()
    print("== walk-forward 逐年（训练选参 -> 样本外评估）==")
    fold_df = pd.DataFrame(folds)
    print(fold_df.to_string(index=False))

    print()
    print("== 样本外（OOS）汇总 ==")
    print(f"  区间: {oos.index[0].date()} ~ {oos.index[-1].date()}, {len(oos)} 交易日")
    print(f"  组合总收益: {total:.2%} | 年化 {ann:.2%}")
    print(f"  基准总收益: {btotal:.2%} | 超额 {total - btotal:.2%} | 年化超额 {ann_exc:.2%}")
    print(f"  信息比率: {ir:.2f} | 最大回撤: {mdd:.2%}")

    cnt: dict = {}
    for f in folds:
        cnt[f["combo"]] = cnt.get(f["combo"], 0) + 1
    print()
    print("== 参数稳定性（各 fold 选中的参数）==")
    for combo, c in sorted(cnt.items(), key=lambda kv: -kv[1]):
        print(f"  Top{combo[0]} / {combo[1]}日调仓: 被选中 {c} 次")

    # ---- 全样本最优（作弊口径）对比 ----
    best_all, best_all_ir = None, -np.inf
    for combo in GRID:
        res = run_combo(panel, prices, opens, combo, all_dates, strategy)
        if res is None:
            continue
        m = metrics_of(res, bench_ret)
        if np.isfinite(m["ir"]) and m["ir"] > best_all_ir:
            best_all_ir, best_all = m["ir"], combo
    if best_all is not None:
        mask = all_dates >= pd.Timestamp(f"{TEST_YEARS[0]}-01-01")
        oos2_dates = all_dates[mask]
        res2 = run_combo(panel, prices, opens, best_all, oos2_dates, strategy)
        m2 = metrics_of(res2, bench_ret) if res2 is not None else {}
        print()
        print("== 全样本最优 vs walk-forward（作弊对照）==")
        print(f"  全样本最优参数: Top{best_all[0]} / {best_all[1]}日调仓 "
              f"(全样本 IR={best_all_ir:.2f})")
        print(f"  该参数在样本外区间的表现: IR={m2.get('ir', float('nan')):.2f}, "
              f"年化={m2.get('ann', float('nan')):.2%}")
        print(f"  walk-forward 样本外: IR={ir:.2f}, 年化={ann:.2%}")
        print("  → 两者差距 = 参数过拟合的真实代价")

    out = STORE_DIR / "walkforward_results"
    out.mkdir(parents=True, exist_ok=True)
    suffix = {"dividend": "_div", "topkdrop": "_tk"}.get(strategy, "") + uni_suffix
    fold_df.to_parquet(out / f"folds_{index_code}{suffix}.parquet", index=False)
    nav_oos.rename("nav").to_frame().to_parquet(out / f"nav_oos_{index_code}{suffix}.parquet")

    # 深检修复（2026-11-22）：record 移到产物落盘之后——此前 artifacts 引用的
    # parquet 在记录写入时还不存在，首次运行的实验记录指向悬空路径
    # --no-archive（D-117）：日更链每晚刷新时不写实验存档（避免时间戳 JSON 刷屏）
    if "--no-archive" in sys.argv:
        print(">> 跳过实验存档（--no-archive，日更链口径）")
    else:
        try:
            from src.analysis.experiments import record
            record("walkforward",
                   params={"index": index_code, "strategy": strategy,
                           "universe": universe_name,
                           "test_years": TEST_YEARS, "grid": str(GRID)},
                   metrics={"oos_total": total, "oos_ann": ann, "oos_ir": ir,
                            "oos_mdd": mdd, "n_folds": len(folds)},
                   notes="06 walk-forward 样本外（每年仅用此前数据选参）",
                   artifacts=[f"walkforward_results/folds_{index_code}{suffix}.parquet"])
        except Exception as e:  # noqa: BLE001
            print(f"[experiments] 记录失败: {e}")
    print()
    print(f">> 结果已保存到 {out}")


if __name__ == "__main__":
    main()
