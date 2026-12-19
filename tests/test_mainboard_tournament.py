"""回归测试：主板策略锦标赛的严格样本、训练/OOS 边界与产物隔离。

预注册 `docs/experiments/MAINBOARD_STRATEGY_PREREG_2026-12-09.md` §运行与代码要求
列出的测试面（代码池前缀、PIT 边界、历史 ST 未知处理、只用训练段选参、T+1 开盘
执行、费用扣除、OOS 连续净值、产物路径隔离）逐条钉死。

零依赖风格：只用 assert，不 import pytest（环境用 tests/run_tests.py）。
"""
from pathlib import Path

import pandas as pd

from src.analysis.mainboard_tournament import (
    align_to_window,
    annual_turnover,
    compound_nav,
    ensure_new_paths,
    execution_st_table,
    filter_mainboard_symbols,
    information_ratio,
    is_mainboard_symbol,
    last_complete_date,
    performance_stats,
    pit_violations,
    rerank_cross_section,
    select_training_candidate,
    strict_filter_by_st,
    yearly_returns,
)
from src.backtest.portfolio import run_portfolio_backtest

ROOT = Path(__file__).resolve().parent.parent


def _close(a, b, tol: float = 1e-12) -> bool:
    return abs(float(a) - float(b)) <= tol


# ---------------------------------------------------------------- 代码池前缀
def test_mainboard_prefix_filter_excludes_threshold_boards():
    """只留 00/60 主板：创业板/科创板/北交所/B 股全部剔除（预注册 §预先声明）。"""
    symbols = ["600000", "601398", "603259", "605499",
               "000001", "001979", "002415", "003816",
               "300750", "301236", "688981", "689009",
               "830799", "430047", "920001", "900901", "200002"]
    kept = filter_mainboard_symbols(symbols)
    assert kept == sorted(["600000", "601398", "603259", "605499",
                           "000001", "001979", "002415", "003816"])
    assert is_mainboard_symbol("600519") and is_mainboard_symbol("000002")
    assert not is_mainboard_symbol("300750")
    assert not is_mainboard_symbol("688981")
    assert not is_mainboard_symbol("830799")
    assert not is_mainboard_symbol("900901")
    # 去重 + 排序，不做名称/板块猜测
    assert filter_mainboard_symbols(["600000", "600000", "300750"]) == ["600000"]


# ---------------------------------------------------------------- PIT 边界
def _pit() -> pd.DataFrame:
    return pd.DataFrame({
        "symbol": ["600000", "601999"],
        "in_date": pd.to_datetime(["1999-11-10", "2000-01-04"]),
        "out_date": pd.to_datetime([None, "2021-06-30"]),
    })


def test_pit_boundaries_reject_listing_and_delisting_edges():
    """上市前不可买、退市当日及之后不可买；不认识的代码按违规计（幸存者偏差）。"""
    panel = pd.DataFrame({
        "date": pd.to_datetime(["1999-11-09", "1999-11-10",
                                "2021-06-29", "2021-06-30", "2021-07-01",
                                "2020-06-30", "2020-06-30"]),
        "symbol": ["600000", "600000",
                   "601999", "601999", "601999",
                   "600000", "300750"],
    })
    # 违规行：上市前一天、退市当日、退市之后、不在 PIT 表里的创业板代码
    assert pit_violations(panel, _pit()) == 4

    clean = panel.iloc[[1, 2, 5]]
    assert pit_violations(clean, _pit()) == 0


# ---------------------------------------------------------------- 历史 ST
def _panel() -> pd.DataFrame:
    return pd.DataFrame({
        "date": pd.to_datetime(["2022-01-03"] * 4),
        "symbol": ["600000", "000001", "600001", "688001"],
        "score": [0.9, 0.8, 0.7, 0.6],
    })


def _st() -> pd.DataFrame:
    return pd.DataFrame({
        "date": pd.to_datetime(["2022-01-03", "2022-01-03"]),
        "symbol": ["600000", "688001"],
        "is_st": [0, 1],
    })


def test_strict_st_filter_drops_unknown_and_historical_st_rows():
    """只有"当日有记录且明确非 ST"才留下；ST 与未知都剔除。"""
    kept, audit = strict_filter_by_st(_panel(), _st())
    assert kept["symbol"].tolist() == ["600000"]
    assert audit["input_rows"] == 4
    assert audit["kept_rows"] == 1
    assert audit["unknown_rows"] == 2
    assert audit["st_rows"] == 1
    # 未知不是"当作非 ST"：保留列里没有 000001/600001/688001
    assert set(kept["symbol"]) == {"600000"}


def test_strict_st_filter_counts_symbols_without_any_record():
    """整个标的都没有 ST 记录 → 全部剔除，并在审计里单列（不得倒推历史）。"""
    panel = pd.DataFrame({
        "date": pd.to_datetime(["2022-01-03", "2022-01-04"]),
        "symbol": ["600000", "600000"],
    })
    st = pd.DataFrame({
        "date": pd.to_datetime(["2022-01-03"]),
        "symbol": ["600000"],
        "is_st": [0],
    })
    kept, audit = strict_filter_by_st(panel, st)
    assert kept["date"].tolist() == [pd.Timestamp("2022-01-03")]
    assert audit["unknown_rows"] == 1
    assert audit["unknown_symbols"] == 0        # 该标的至少有一天有记录

    # 完全没记录的新标的：整体被剔除且计入 unknown_symbols
    panel2 = pd.DataFrame({"date": pd.to_datetime(["2022-01-03"]),
                           "symbol": ["600000"]})
    st2 = pd.DataFrame({"date": pd.to_datetime(["2022-01-03"]),
                        "symbol": ["000002"], "is_st": [0]})
    kept2, audit2 = strict_filter_by_st(panel2, st2)
    assert kept2.empty
    assert audit2["unknown_symbols"] == 1
    assert audit2["row_coverage"] == 0.0


def test_strict_st_filter_rejects_duplicate_status_keys():
    st = pd.DataFrame({
        "date": pd.to_datetime(["2022-01-03", "2022-01-03"]),
        "symbol": ["600000", "600000"],
        "is_st": [0, 1],
    })
    try:
        strict_filter_by_st(_panel(), st)
    except ValueError as exc:
        assert "duplicate" in str(exc).lower()
    else:
        raise AssertionError("duplicate ST status keys must be rejected")


def test_strict_st_filter_treats_dirty_status_as_unknown():
    """is_st 出现 0/1 之外的值 → 按未知处理（宁可少不可错）。"""
    st = pd.DataFrame({"date": pd.to_datetime(["2022-01-03"]),
                       "symbol": ["600000"], "is_st": [7]})
    panel = pd.DataFrame({"date": pd.to_datetime(["2022-01-03"]),
                          "symbol": ["600000"], "score": [1.0]})
    kept, audit = strict_filter_by_st(panel, st)
    assert kept.empty
    assert audit["invalid_status_rows"] == 1
    assert audit["kept_rows"] == 0


def test_execution_st_table_fills_missing_as_st():
    """执行日缺记录的 (date, symbol) 一律补成 ST（±5% 限幅），并单独计数。"""
    st = pd.DataFrame({
        "date": pd.to_datetime(["2022-01-04", "2022-01-04"]),
        "symbol": ["600000", "000001"],
        "is_st": [0, 1],
    })
    table, audit = execution_st_table(
        st, exec_dates=[pd.Timestamp("2022-01-04")], symbols=["600000", "000001", "600002"])
    got = dict(zip(table["symbol"], table["is_st"], strict=False))
    assert got == {"600000": 0, "000001": 1, "600002": 1}
    assert audit["pairs"] == 3 and audit["missing"] == 1


def test_rerank_cross_section_ranks_within_date_after_filtering():
    """剔除 ST 后必须在剩余样本内重排（否则"候选严格、打分宽松"两套口径）。"""
    panel = pd.DataFrame({
        "date": pd.to_datetime(["2022-01-03"] * 3),
        "symbol": ["A", "B", "C"],
        "f": [1.0, 2.0, 3.0],          # 全池排名 A=1/3 B=2/3 C=1.0
    })
    strict = panel.iloc[[0, 1]]         # 假设 C 被 ST 剔除
    out = rerank_cross_section(strict, ["f"])
    assert _close(out.loc[0, "f"], 0.5) and _close(out.loc[1, "f"], 1.0)
    # 不同日期互不影响
    two = pd.concat([panel, panel.assign(date=pd.Timestamp("2022-01-04"))], ignore_index=True)
    out2 = rerank_cross_section(two, ["f"])
    assert _close(out2.loc[3, "f"], 1.0 / 3.0)


# ---------------------------------------------------------------- 训练段选参
def test_training_selection_uses_train_metrics_only_and_tie_breaks_deterministically():
    """OOS 数字再离谱也不能影响选参；并列时回撤浅者优先。"""
    candidates = [
        {"name": "A", "train_total": 0.20, "train_mdd": -0.25,
         "train_turnover": 3.0, "oos_total": 100.0},
        {"name": "B", "train_total": 0.20, "train_mdd": -0.15,
         "train_turnover": 4.0, "oos_total": -100.0},
        {"name": "C", "train_total": 0.20, "train_mdd": -0.15,
         "train_turnover": 2.0, "oos_total": 999.0},
    ]
    assert select_training_candidate(candidates)["name"] == "C"

    # 仅差名称时按名称升序（确定性），与传入顺序无关
    tie = [{"name": "Top50_60", "train_total": 0.1, "train_mdd": -0.1, "train_turnover": 1.0},
           {"name": "Top20_10", "train_total": 0.1, "train_mdd": -0.1, "train_turnover": 1.0}]
    assert select_training_candidate(tie)["name"] == "Top20_10"
    assert select_training_candidate(list(reversed(tie)))["name"] == "Top20_10"

    # 收益最高者胜出，哪怕回撤更深
    better = [{"name": "X", "train_total": 0.30, "train_mdd": -0.55, "train_turnover": 9.0},
              {"name": "Y", "train_total": 0.29, "train_mdd": -0.05, "train_turnover": 1.0}]
    assert select_training_candidate(better)["name"] == "X"


def test_training_selection_rejects_unusable_candidates():
    try:
        select_training_candidate([])
    except ValueError as exc:
        assert "no training candidates" in str(exc)
    else:
        raise AssertionError("empty candidate list must be rejected")

    try:
        select_training_candidate([{"name": "A", "train_total": float("nan"),
                                    "train_mdd": -0.1, "train_turnover": 1.0}])
    except ValueError as exc:
        assert "finite" in str(exc)
    else:
        raise AssertionError("all-NaN candidates must be rejected")

    partial = [{"name": "A", "train_total": 0.1},
               {"name": "B", "train_total": 0.2, "train_mdd": -0.1, "train_turnover": 1.0}]
    try:
        select_training_candidate(partial)
    except ValueError as exc:
        assert "requires" in str(exc)
    else:
        raise AssertionError("candidate without MDD/turnover must be rejected")


# ---------------------------------------------------------------- 连续净值
def test_compound_nav_does_not_reset_at_calendar_year_boundary():
    returns = pd.Series(
        [0.10, -0.05, 0.02],
        index=pd.to_datetime(["2024-12-31", "2025-01-02", "2025-01-03"]),
    )
    nav = compound_nav(returns)
    assert _close(nav.iloc[0], 1.10)
    assert _close(nav.iloc[1], 1.10 * 0.95)
    assert _close(nav.iloc[2], 1.10 * 0.95 * 1.02)


def test_compound_nav_rejects_missing_or_impossible_returns():
    try:
        compound_nav(pd.Series([0.01, float("nan")]))
    except ValueError as exc:
        assert "non-finite" in str(exc)
    else:
        raise AssertionError("NaN returns must be rejected")
    try:
        compound_nav(pd.Series([-1.0]))
    except ValueError as exc:
        assert "-100" in str(exc)
    else:
        raise AssertionError("-100% return must be rejected")


def test_yearly_returns_compound_to_total_across_year_boundary():
    """逐年收益必须能连乘回总收益——这正是"不按年重置本金"的算术等价式。"""
    idx = pd.to_datetime(["2024-12-27", "2024-12-30", "2024-12-31",
                          "2025-01-02", "2025-01-03"])
    nav = pd.Series([1.0, 1.10, 1.045, 1.0659, 1.097877], index=idx)
    year = yearly_returns(nav)
    assert set(year) == {"2024", "2025"}
    assert _close(year["2024"], 1.10 * 0.95 - 1)
    assert _close(year["2025"], 1.02 * 1.03 - 1)
    assert _close((1 + year["2024"]) * (1 + year["2025"]), float(nav.iloc[-1] / nav.iloc[0]))


def test_performance_stats_matches_hand_calc():
    nav = pd.Series([1.0, 1.1, 0.99, 1.089],
                    index=pd.to_datetime(["2025-01-02", "2025-01-03",
                                          "2025-01-06", "2025-01-07"]))
    st = performance_stats(nav, rf=0.018, trading_days=250)
    total = 1.089 - 1.0
    ret = nav.pct_change().dropna()
    assert _close(st["total"], total)
    assert _close(st["ann"], (1 + total) ** (250 / 3) - 1)
    assert _close(st["vol"], float(ret.std(ddof=1) * (250 ** 0.5)))
    assert _close(st["mdd"], 0.99 / 1.1 - 1)
    assert st["days"] == 3
    assert _close(st["sharpe"], (st["ann"] - 0.018) / st["vol"])


def test_annual_turnover_and_information_ratio():
    assert _close(annual_turnover(2.0, 500), 1.0)        # 两年累计 2.0 → 年化 1.0
    assert _close(annual_turnover(0.5, 125), 1.0)
    assert annual_turnover(1.0, 0) is None
    exc = pd.Series([0.001, -0.0005, 0.002, 0.0003])
    ir = information_ratio(exc)
    assert _close(ir, float(exc.mean() / exc.std(ddof=1) * (250 ** 0.5)))
    assert information_ratio(pd.Series([0.001])) is None


# ---------------------------------------------------------------- 执行与费用
def test_engine_executes_at_next_open_and_charges_buy_costs():
    """T+1 开盘成交：d0 收盘信号、d1 开盘买入，成本=佣金+滑点+过户费（无印花税）。"""
    dates = pd.date_range("2026-01-05", periods=3, freq="D")
    close = pd.DataFrame({"A": [10.0, 10.2, 11.0]}, index=dates)
    open_ = pd.DataFrame({"A": [10.0, 10.1, 10.9]}, index=dates)
    W = pd.DataFrame({pd.Timestamp(dates[0]): {"A": 1.0}}).T
    W.index.name = "date"

    res = run_portfolio_backtest(
        W, close, fee=0.00025, min_fee=5.0, slippage=0.0005,
        stamp_duty=0.001, transfer_fee=0.00002, trade_lag=1,
        open_prices=open_, init_capital=1_000_000.0, statutory_costs=False)

    buy_fee = 0.00025 + 0.0005 + 0.00002          # 佣金（>最低 5 元）+滑点+过户费
    # d1 隔夜空仓（0）→ 日内 op→close → 扣买入成本 → d2 close-to-close
    hand = (close.iloc[1, 0] / open_.iloc[1, 0]) * (1 - buy_fee)
    hand = hand * (close.iloc[2, 0] / close.iloc[1, 0])
    assert _close(res["nav"].iloc[-1], hand, 1e-12), (res["nav"].iloc[-1], hand)
    # 首日不建仓：信号在 d0 收盘才形成
    assert _close(res["nav"].iloc[0], 1.0)
    assert res["costs"]["stamp_duty"] == 0.0
    assert _close(res["costs"]["commission"], 1e6 * close.iloc[1, 0] / open_.iloc[1, 0] * 0.00025)


def test_engine_charges_stamp_duty_on_sell():
    """卖出侧必须收印花税：d1 信号清仓、d2 开盘卖出。"""
    dates = pd.date_range("2026-01-05", periods=3, freq="D")
    close = pd.DataFrame({"A": [10.0, 10.0, 10.0]}, index=dates)
    open_ = pd.DataFrame({"A": [10.0, 10.0, 10.0]}, index=dates)
    W = pd.DataFrame([[1.0], [0.0]], index=[dates[0], dates[1]], columns=["A"])
    W.index.name = "date"

    res = run_portfolio_backtest(
        W, close, fee=0.00025, min_fee=5.0, slippage=0.0005,
        stamp_duty=0.001, transfer_fee=0.00002, trade_lag=1,
        open_prices=open_, init_capital=1_000_000.0, statutory_costs=False)

    buy_fee = 0.00025 + 0.0005 + 0.00002
    sell_fee = 0.00025 + 0.0005 + 0.00002 + 0.001
    assert _close(res["nav"].iloc[-1], (1 - buy_fee) * (1 - sell_fee), 1e-12)
    assert _close(res["costs"]["stamp_duty"], (1 - buy_fee) * 1_000_000.0 * 0.001)


# ---------------------------------------------------------------- 数据完整性
def test_last_complete_date_detects_truncated_tail():
    idx = pd.to_datetime(["2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09"])
    full = pd.Series([3000, 3000, 3000, 3000], index=idx)
    assert last_complete_date(full, lookback=3, min_periods=1) == idx[-1]

    truncated = pd.Series([3000, 3000, 3000, 1500], index=idx)
    assert last_complete_date(truncated, lookback=3, min_periods=1) == idx[-2]

    assert last_complete_date(pd.Series(dtype=float)) is None


# ---------------------------------------------------------------- 产物隔离
def test_ensure_new_paths_refuses_existing_and_creates_nothing():
    existing_dir = ROOT / "docs"
    existing_file = ROOT / "docs" / "experiments" / "MAINBOARD_STRATEGY_PREREG_2026-12-09.md"
    assert existing_dir.exists() and existing_file.exists()

    for target in (existing_dir, existing_file):
        try:
            ensure_new_paths(target)
        except FileExistsError as exc:
            assert "refusing to overwrite" in str(exc)
        else:
            raise AssertionError(f"existing path must be refused: {target}")

    fresh = ROOT / "data" / "store" / "research_results" / "__no_such_tournament_dir__"
    ensure_new_paths(fresh)          # 不存在 → 放行
    assert not fresh.exists(), "guard must not create directories"


def test_ensure_new_paths_batch_stops_on_first_existing():
    fresh = ROOT / "data" / "store" / "research_results" / "__no_such_tournament_dir__"
    try:
        ensure_new_paths(fresh, ROOT / "docs")
    except FileExistsError:
        pass
    else:
        raise AssertionError("any existing path in the batch must abort the run")

# ---------------------------------------------------------------- 报告契约
def _load_tournament_script():
    """按路径加载 66 号脚本（模块级只有定义，main 在 __main__ 守卫内）。"""
    import importlib.util
    import sys

    scripts = ROOT / "scripts"
    if str(scripts) not in sys.path:
        sys.path.insert(0, str(scripts))
    path = scripts / "66_mainboard_strategy_tournament.py"
    spec = importlib.util.spec_from_file_location("_m66_for_tests", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _synthetic_payload(mod):
    def st(total, ann, mdd, vol, sharpe, yearly):
        return {"total": total, "ann": ann, "mdd": mdd, "vol": vol,
                "sharpe": sharpe, "days": 970, "yearly": yearly}

    grid = [{"name": f"Top{n}_reb{r}", "arm": "corrected", "top_n": n, "rebalance": r,
             "train_total": 0.1 * n / 50, "train_ann": 0.02, "train_mdd": -0.2,
             "train_vol": 0.2, "train_turnover": 10.0, "train_turnover_ann": 2.5,
             "train_cost_total": 12345.6, "train_cost_rate": 0.012,
             "train_n_rebalance": 90, "train_n_skipped": 7,
             "train_unknown_exec_statuses": 0}
            for n in (20, 30, 50) for r in (10, 20, 60)]

    def arm(name):
        oos = st(0.42, 0.08, -0.21, 0.19, 0.33, {"2022": -0.10, "2023": 0.20})
        oos.update({
            "start": "2022-01-04", "end": "2026-12-09", "turnover_sum": 30.0,
            "turnover_annual": 7.7, "n_rebalance": 97, "n_skipped": 13,
            "costs": {"commission": 1.0, "slippage": 2.0, "stamp_duty": 3.0,
                      "transfer": 0.4, "total": 6.4},
            "cost_rate_of_initial": 0.0064, "avg_holdings": 20.0, "n_symbols": 41,
            "excess_vs_mainboard_ew": 0.05, "excess_vs_csi300_total": 0.03,
            "ir_vs_mainboard_ew": 0.4, "ir_vs_csi300_total": 0.2,
            "exec_st_audit": {"pairs": 100, "missing": 2, "missing_symbols": 1,
                              "recorded": 98},
            "ew": {"total": 0.3}, "csi300_total": {"total": 0.35},
            "frozen_params": {"top_n": 20, "rebalance": 20, "name": "Top20_reb20"}})
        return {"arm": name, "label": mod.ARM_LABEL[name],
                "selected": dict(grid[0]), "grid": grid, "oos": oos}

    ew = st(0.31, 0.06, -0.30, 0.20, 0.20, {"2022": -0.12})
    ew["excess_vs_csi300_total"] = 0.01
    ew["ir_vs_csi300_total"] = 0.1
    bench = st(0.33, 0.06, -0.28, 0.18, 0.22, {"2022": -0.10})
    return {
        "run_id": "synthetic", "generated": "2026-12-09 23:00:00",
        "prereg": "docs/p.md",
        "training_window": ["2018-01-02", "2021-12-31"],
        "oos_window": ["2022-01-04", "2026-12-09"],
        "data_end": "2026-12-09",
        "universe": {"pit_symbols": 3490, "pit_delisted": 296, "eligible_symbols": 3200,
                     "symbol_coverage": 0.9169,
                     "st_range": ["2015-01-05", "2026-12-07"],
                     "oos_trading_days": 970, "oos_panel_dates": 970,
                     "oos_symbols": 3200, "oos_rows": 3_000_000},
        "st_audit": {"input_rows": 5_000_000, "covered_rows": 4_900_000,
                     "kept_rows": 4_800_000, "unknown_rows": 100_000,
                     "invalid_status_rows": 0, "st_rows": 100_000,
                     "unknown_symbols": 82, "row_coverage": 0.98},
        "control": {"mainboard_ew": ew, "csi300_total": bench},
        "dividend_gate": {"coverage": 0.42, "passed": False,
                          "symbols_with_dividend": 1300, "symbols_checked": 3200,
                          "records": 9000, "secondary_run": False},
        "arms": [arm("corrected"), arm("corrected_2f"), arm("topkdrop")],
        "deviations": ["偏差 A"],
        "out_dir": "data/store/research_results/synthetic",
    }


def test_report_contains_all_groups_and_never_prints_nan():
    """报告是交付物：三个策略家族 + 两个控制组一个都不能少，且不许出现 nan/None。"""
    import json

    mod = _load_tournament_script()
    payload = _synthetic_payload(mod)
    text = mod.render_report(payload)

    for token in ("## 4. OOS 主结果", "## 5. OOS 逐年净收益", "## 9. 偏差记录与限制",
                  "corrected ", "corrected_2f", "topkdrop",
                  "mainboard_ew", "csi300_total", "Top20/20"):
        assert token in text, f"report missing {token!r}"
    assert "nan%" not in text.lower()
    assert "None" not in text

    js = json.dumps(mod._json_safe(payload), ensure_ascii=False)
    assert "NaN" not in js and "Infinity" not in js

def test_align_to_window_zeroes_first_day_return():
    """基准/等权必须和策略同窗口：首日只出信号不持仓，收益记 0，净值从 1.0 起画。"""
    idx = pd.to_datetime(["2022-01-04", "2022-01-05", "2022-01-06"])
    raw = pd.Series([0.02, 0.01, -0.03], index=idx)

    out = align_to_window(raw, idx)
    assert _close(out.iloc[0], 0.0)
    assert _close(out.iloc[1], 0.01)
    assert _close(compound_nav(out).iloc[0], 1.0)

    # 窗口比收益序列长：缺的交易日补 0，不改变已有值
    longer = idx.append(pd.DatetimeIndex(["2022-01-07"]))
    out2 = align_to_window(raw, longer)
    assert len(out2) == 4 and _close(out2.iloc[-1], 0.0) and _close(out2.iloc[2], -0.03)

    # 与「先按原始收益复利、再用净值比归一」的总收益口径一致
    nav_raw = compound_nav(raw)
    assert _close(compound_nav(out).iloc[-1], float(nav_raw.iloc[-1] / nav_raw.iloc[0]))

# ---------------------------------------------------------------- 第二轮 CLI / 新家族
def test_cli_defaults_preserve_round_one_and_reject_unknown_arm():
    """默认值必须与第一轮逐字一致；新家族与网格只能显式开启。"""
    mod = _load_tournament_script()
    cfg = mod._parse_args([])
    assert cfg["run_id"] == "mainboard_tournament_20261209"
    assert cfg["arms"] == ("corrected", "corrected_2f", "topkdrop")
    assert cfg["top_ns"] == (20, 30, 50)
    assert cfg["rebalances"] == (10, 20, 60)
    assert cfg["end"] is None
    assert cfg["render_only"] is False
    assert mod._parse_args(["--render-only"]).get("render_only") is True

    cfg2 = mod._parse_args(["--run-id", "r2", "--top-ns", "10,80",
                            "--rebalances", "5", "--arms", "lowvol_1f",
                            "--end", "2026-12-07"])
    assert cfg2["run_id"] == "r2"
    assert cfg2["top_ns"] == (10, 80) and cfg2["rebalances"] == (5,)
    assert cfg2["arms"] == ("lowvol_1f",)
    assert cfg2["end"] == pd.Timestamp("2026-12-07")

    for bad in (["--arms", "nope"], ["--top-ns", "0"], ["--run-id"]):
        try:
            mod._parse_args(bad)
        except SystemExit:
            pass
        else:
            raise AssertionError(f"must reject {bad}")


def test_single_factor_families_pick_the_right_names():
    """两个新增探索性家族只用单一因子，且方向为"越小越好"。"""
    mod = _load_tournament_script()
    assert mod.ARM_FACTORS["lowvol_1f"] == [("vol_20", -1)]
    assert mod.ARM_FACTORS["lowturn_1f"] == [("turnover_20", -1)]
    # 新家族不得混进默认候选集
    assert "lowvol_1f" not in mod.DEFAULT_ARMS
    assert "lowturn_1f" not in mod.DEFAULT_ARMS

    panel = pd.DataFrame({
        "date": pd.to_datetime(["2022-01-04"] * 6),
        "symbol": [f"60000{i}" for i in range(6)],
        "vol_20": [0.1, 0.2, 0.3, 0.4, 0.5, 0.6],
        "turnover_20": [6.0, 5.0, 4.0, 3.0, 2.0, 1.0],
    })
    w = mod._weights(panel, "lowvol_1f", 3, 1)
    picked = w.iloc[0][w.iloc[0] > 0].index.tolist()
    assert sorted(picked) == ["600000", "600001", "600002"]

    w2 = mod._weights(panel, "lowturn_1f", 2, 1)
    picked2 = w2.iloc[0][w2.iloc[0] > 0].index.tolist()
    assert sorted(picked2) == ["600004", "600005"]

    try:
        mod._weights(panel, "not_a_family", 3, 1)
    except KeyError:
        pass
    else:
        raise AssertionError("unknown family must raise")


def test_comparison_block_only_when_baseline_is_readable():
    """有对照产物才出 §8 对比表；没有就不出，绝不编造对照数字。"""
    mod = _load_tournament_script()
    payload = _synthetic_payload(mod)
    assert "## 8." not in mod.render_report(payload, None)

    base_rows = pd.DataFrame([
        {"name": "Top20_reb20", "train_total": 0.01, "train_mdd": -0.2,
         "train_turnover": 1.0},
    ])
    baseline = {
        "run_id": "r1",
        "grids": {"corrected": base_rows},
        "summary": {"arms": [{"arm": "corrected",
                              "oos": {"total": 0.05, "mdd": -0.2,
                                      "excess_vs_mainboard_ew": -0.06}}]},
    }
    text = mod.render_report(payload, baseline)
    assert "## 8. 与上一轮（r1）的稳健性对照" in text
    assert "### 8.1 训练期网格逐格对比" in text
    assert "### 8.2 OOS 指标对比" in text
    assert "| corrected | Top20_reb20 |" in text
    # 本节不得改变主结果表
    assert "## 9. 偏差记录与限制" in text
