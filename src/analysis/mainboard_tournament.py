"""预注册主板策略锦标赛的纯计算助手（2026-12-09）。

只做口径层面的纯计算：不读盘、不联网、不碰账户/账本/下单链路。供
`scripts/66_mainboard_strategy_tournament.py` 与 `tests/test_mainboard_tournament.py` 共用。

预注册文件：`docs/experiments/MAINBOARD_STRATEGY_PREREG_2026-12-09.md`。
本模块的每个函数都对应其中一条硬约束，改动前先看那条约束。
"""
from __future__ import annotations

from math import isfinite
from pathlib import Path
from typing import Iterable, Sequence

import numpy as np
import pandas as pd

TRADING_DAYS = 250
RF_ANNUAL = 0.018          # 与 05/06/65 一致的年度无风险利率（夏普口径）

# 沪深主板：沪市 600/601/603/605、深市 000/001/002/003。
# 排除创业板 300/301、科创板 688/689、北交所 4xx/8xx/92、B 股 900/200。
MAINBOARD_PREFIXES = ("600", "601", "603", "605", "000", "001", "002", "003")


def _sym6(symbol) -> str:
    """证券代码归一化为 6 位字符串（纯数字才补零，避免把 '60000' 补成 '060000'）。"""
    s = str(symbol).strip()
    if s.isdigit() and len(s) < 6:
        s = s.zfill(6)
    return s


# ---------------------------------------------------------------- 代码池前缀
def is_mainboard_symbol(symbol) -> bool:
    """是否属于沪深主板（预注册 §预先声明：按代码前缀 00/60 定义）。"""
    return _sym6(symbol).startswith(MAINBOARD_PREFIXES)


def filter_mainboard_symbols(symbols: Iterable) -> list[str]:
    """过滤并去重排序主板代码；非主板一律剔除（不去猜板块、不做名称匹配）。"""
    return sorted({_sym6(s) for s in symbols if is_mainboard_symbol(s)})


# ---------------------------------------------------------------- PIT 上市/退市边界
def pit_violations(panel: pd.DataFrame, pit: pd.DataFrame) -> int:
    """统计违反 PIT 可交易区间的行数（0 才算通过）。

    可交易区间由 in_date <= date < out_date 定义（out_date 为空 = 至今在市）。
    pit 里根本没有的代码也算违规——"查不到就放行"是幸存者/前视偏差的入口。
    """
    for name, frame, cols in (("panel", panel, {"date", "symbol"}),
                              ("pit", pit, {"symbol", "in_date", "out_date"})):
        missing = cols - set(frame.columns)
        if missing:
            raise ValueError(f"{name} missing columns: {sorted(missing)}")
    if panel.empty:
        return 0
    left = panel[["date", "symbol"]].copy()
    left["symbol"] = left["symbol"].map(_sym6)
    left["date"] = pd.to_datetime(left["date"], errors="coerce")
    right = pit[["symbol", "in_date", "out_date"]].copy()
    right["symbol"] = right["symbol"].map(_sym6)
    right["in_date"] = pd.to_datetime(right["in_date"], errors="coerce")
    right["out_date"] = pd.to_datetime(right["out_date"], errors="coerce")
    if right.duplicated("symbol").any():
        raise ValueError("duplicate symbols in pit table")
    merged = left.merge(right, on="symbol", how="left", validate="many_to_one")
    date, in_d, out_d = merged["date"], merged["in_date"], merged["out_date"]
    before_listing = in_d.isna() | date.isna() | (date < in_d)
    after_delisting = out_d.notna() & (date >= out_d)
    return int((before_listing | after_delisting).sum())


# ---------------------------------------------------------------- 历史 ST（严格口径）
def strict_filter_by_st(panel: pd.DataFrame,
                        st_flag: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """只保留"当日有记录且明确非 ST"的股票日；未知一律剔除并计数。

    口径理由（预注册 §预先声明 + D-118）：
      · 只用当日可得记录，绝不用今天的证券简称倒推历史（前视）；
      · 没有可靠历史 ST 状态的标的，不得当作非 ST 进候选池——只能剔除并披露
        覆盖损失，否则等于把"事后才知道的输家"从历史里删掉或留下。
    """
    required_panel = {"date", "symbol"}
    required_st = {"date", "symbol", "is_st"}
    if not required_panel.issubset(panel.columns):
        raise ValueError(f"panel missing columns: {sorted(required_panel - set(panel.columns))}")
    if not required_st.issubset(st_flag.columns):
        raise ValueError(f"st_flag missing columns: {sorted(required_st - set(st_flag.columns))}")
    for clash in ("is_st", "_merge"):
        if clash in panel.columns:
            raise ValueError(f"panel must not already contain column {clash!r}")

    p = panel.copy()
    p["date"] = pd.to_datetime(p["date"], errors="coerce")
    p["symbol"] = p["symbol"].map(_sym6)

    st = st_flag.loc[:, ["date", "symbol", "is_st"]].copy()
    st["date"] = pd.to_datetime(st["date"], errors="coerce")
    st["symbol"] = st["symbol"].map(_sym6)
    st["is_st"] = pd.to_numeric(st["is_st"], errors="coerce")
    st = st.dropna(subset=["date"])
    if st.duplicated(["date", "symbol"]).any():
        raise ValueError("duplicate ST status keys")

    keys = ["date", "symbol"]
    joined = p.merge(st, on=keys, how="left", validate="many_to_one",
                     indicator=True, suffixes=("", "__st"))
    flag = joined["is_st"]
    recorded = joined["_merge"].eq("both") & flag.notna()
    known = recorded & flag.isin([0, 1])          # 非 0/1 的脏值按"未知"处理，不放行
    invalid = recorded & ~known
    is_st = known & flag.eq(1)
    keep = known & flag.eq(0)

    covered_symbols = set(joined.loc[known, "symbol"])
    input_symbols = set(p["symbol"])
    n_in = int(len(joined))
    audit = {
        "input_rows": n_in,
        "input_symbols": int(len(input_symbols)),
        "covered_rows": int(known.sum()),
        "kept_rows": int(keep.sum()),
        "unknown_rows": int((~known & ~invalid).sum()),
        "invalid_status_rows": int(invalid.sum()),
        "st_rows": int(is_st.sum()),
        "covered_symbols": int(len(covered_symbols)),
        "unknown_symbols": int(len(input_symbols - covered_symbols)),
        "row_coverage": float(known.sum() / n_in) if n_in else 0.0,
    }
    kept = joined.loc[keep, list(panel.columns)].reset_index(drop=True)
    return kept, audit


def execution_st_table(st_flag: pd.DataFrame,
                       exec_dates: Sequence,
                       symbols: Sequence) -> tuple[pd.DataFrame, dict]:
    """执行日 ST 状态表：缺失一律按 ST 处理（幅度按成交日：2026-07-06 前 ±5%，之后 ±10%）。

    引擎 _st_matrix 对缺失 (date, symbol) 按**非 ST**（±10%）处理；若执行日恰好没有
    当日记录，就会在"无法证明非 ST"的标的上放宽涨跌停判定。这里把缺失补成 is_st=1，
    方向是"不许交易"而非"随便交易"，与预注册的保守口径一致。
    """
    cols = ["date", "symbol", "is_st"]
    dates = sorted({pd.Timestamp(d) for d in exec_dates})
    syms = sorted({_sym6(s) for s in symbols})
    audit = {"pairs": 0, "missing": 0, "missing_symbols": 0, "recorded": 0}
    if not dates or not syms:
        return pd.DataFrame(columns=cols), audit

    st = st_flag.loc[:, cols].copy()
    st["date"] = pd.to_datetime(st["date"], errors="coerce")
    st["symbol"] = st["symbol"].map(_sym6)
    st["is_st"] = pd.to_numeric(st["is_st"], errors="coerce")
    st = st[st["date"].isin(dates) & st["symbol"].isin(syms)]
    if st.duplicated(["date", "symbol"]).any():
        raise ValueError("duplicate ST status keys on execution dates")

    idx = pd.MultiIndex.from_product([dates, syms], names=["date", "symbol"])
    values = st.set_index(["date", "symbol"])["is_st"].reindex(idx)
    missing = int(values.isna().sum())
    out = values.fillna(1).astype(int).rename("is_st").reset_index()
    missing_mask = values.isna().to_numpy()
    missing_syms = set(idx[missing_mask].get_level_values("symbol"))
    audit.update(pairs=len(idx), missing=missing, recorded=int(len(values) - missing),
                 missing_symbols=int(len(missing_syms)))
    return out, audit


# ---------------------------------------------------------------- 截面排名
def rerank_cross_section(panel: pd.DataFrame,
                         factor_cols: Sequence[str]) -> pd.DataFrame:
    """在**剔除后**的严格样本内重算截面百分位排名。

    build_factor_panel 的排名是在全池（含 ST/未知）上算的；ST 的极端低换手会把
    分位数整体压低（D-071/D-118 的原始教训）。剔除后不重排，就会出现"候选用严格
    样本、打分用宽松样本"的两套口径。这里统一成严格样本内排名。
    """
    cols = list(factor_cols)
    missing = [c for c in cols if c not in panel.columns]
    if missing:
        raise KeyError(f"panel missing factor columns: {missing}")
    out = panel.copy()
    if out.empty or not cols:
        return out
    out[cols] = out.groupby("date", sort=False)[cols].rank(pct=True)
    return out


# ---------------------------------------------------------------- 训练期选参
def select_training_candidate(candidates: Iterable[dict]) -> dict:
    """仅用训练期净收益选参：复合总收益最高 → 回撤较浅 → 换手较低 → 名称升序。

    OOS 指标即使出现在候选字典里也一律忽略（预注册：参数只由训练段决定）。
    """
    rows = list(candidates)
    if not rows:
        raise ValueError("no training candidates")
    scored = []
    for row in rows:
        try:
            total = float(row["train_total"])
            mdd = float(row["train_mdd"])
            turnover = float(row["train_turnover"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(
                "candidate requires finite train_total/train_mdd/train_turnover") from exc
        if not (isfinite(total) and isfinite(mdd) and isfinite(turnover)):
            continue
        scored.append((row, (total, mdd, -turnover)))
    if not scored:
        raise ValueError("no finite training candidates")
    best = max(key for _, key in scored)
    tied = [row for row, key in scored if key == best]
    return dict(min(tied, key=lambda row: str(row.get("name", ""))))


# ---------------------------------------------------------------- 净值与绩效
def compound_nav(returns: pd.Series) -> pd.Series:
    """把一条连续日收益序列复利成净值；跨自然年**不重置**本金。"""
    if not isinstance(returns, pd.Series):
        raise TypeError("returns must be a pandas Series")
    r = pd.to_numeric(returns, errors="coerce").sort_index()
    if r.empty:
        return pd.Series(dtype=float, index=r.index, name="nav")
    if r.isna().any() or not all(isfinite(v) for v in r.to_numpy()):
        raise ValueError("returns contain missing or non-finite values")
    if (r <= -1.0).any():
        raise ValueError("daily return cannot be <= -100%")
    return (1.0 + r).cumprod().rename("nav")


def align_to_window(returns, index) -> pd.Series:
    """把基准/等权收益对齐到策略窗口起点：首日收益记 0。

    策略净值在 OOS 首个交易日收盘时是 1.0（当天只有信号、没有持仓）。若基准序列
    保留了「上一交易日→首日」的收益，则首日超额会凭空多出一天涨跌，净值曲线也会
    从 1+r 起画。统一置 0 后，三条曲线都从首日收盘 1.0 起算。
    """
    r = (pd.to_numeric(pd.Series(returns), errors="coerce")
         .reindex(pd.DatetimeIndex(index)).fillna(0.0).copy())
    if len(r):
        r.iloc[0] = 0.0
    return r.rename("ret")


def performance_stats(nav, rf: float = RF_ANNUAL,
                      trading_days: int = TRADING_DAYS) -> dict:
    """连续净值 → 总收益/年化/波动/最大回撤/夏普（口径与 05/06/65 一致）。"""
    s = pd.to_numeric(pd.Series(nav), errors="coerce").dropna().sort_index()
    if len(s) < 2:
        raise ValueError("need at least two NAV points")
    nav0, nav1 = float(s.iloc[0]), float(s.iloc[-1])
    if nav0 <= 0 or nav1 <= 0:
        raise ValueError("NAV must stay positive")
    ret = s.pct_change().dropna()
    n = int(len(ret))
    total = nav1 / nav0 - 1.0
    ann = float((1.0 + total) ** (trading_days / n) - 1.0) if total > -1.0 else None
    vol = float(ret.std(ddof=1) * np.sqrt(trading_days)) if n > 1 else None
    mdd = float((s / s.cummax() - 1.0).min())
    sharpe = ((ann - rf) / vol) if (ann is not None and vol and vol > 0) else None
    return {"total": float(total), "ann": ann, "vol": vol, "mdd": mdd,
            "sharpe": sharpe, "days": n}


def yearly_returns(nav) -> dict:
    """按自然年切分的收益（收益相乘，**不重置**本金）；首年/末年可为不完整年。"""
    s = pd.to_numeric(pd.Series(nav), errors="coerce").dropna().sort_index()
    if s.empty:
        return {}
    ret = s.pct_change().fillna(0.0)
    return {str(int(y)): float((1.0 + g).prod() - 1.0)
            for y, g in ret.groupby(ret.index.year)}


def annual_turnover(total_turnover: float, n_days: int,
                    trading_days: int = TRADING_DAYS) -> float | None:
    """区间累计单边换手（买+卖权重和）→ 年化换手。"""
    if n_days <= 0 or not isfinite(float(total_turnover)):
        return None
    return float(total_turnover) * trading_days / int(n_days)


def information_ratio(excess: pd.Series, trading_days: int = TRADING_DAYS) -> float | None:
    """日超额序列 → 年化信息比率（均值/标准差 × √250）。"""
    e = pd.to_numeric(pd.Series(excess), errors="coerce").dropna()
    if len(e) < 2:
        return None
    sd = float(e.std(ddof=1))
    if not isfinite(sd) or sd <= 0:
        return None
    return float(e.mean() / sd * np.sqrt(trading_days))


# ---------------------------------------------------------------- 数据完整性
def last_complete_date(symbol_counts, min_ratio: float = 0.95,
                       lookback: int = 20,
                       min_periods: int | None = None) -> pd.Timestamp | None:
    """最新"完整"交易日：当日有效标的数不低于前 20 日中位数的 95%。

    用途：数据文件边抓边写时最后一天可能只有部分标的，取它会把半天数据当成
    一个交易日。宁可少算一天，也不把半截数据塞进回测。
    """
    counts = pd.to_numeric(pd.Series(symbol_counts), errors="coerce").dropna().sort_index()
    if counts.empty:
        return None
    mp = min_periods if min_periods is not None else max(2, lookback // 2)
    baseline = counts.shift(1).rolling(lookback, min_periods=mp).median()
    ok = (counts > 0) & (counts >= baseline * min_ratio)
    valid = counts.index[ok.fillna(False).to_numpy()]
    return pd.Timestamp(valid[-1]) if len(valid) else None


# ---------------------------------------------------------------- 产物隔离
def ensure_new_paths(*paths) -> None:
    """任何目标路径已存在就报错；本函数不创建、不删除、不覆盖任何东西。"""
    existing = [Path(p) for p in paths if Path(p).exists()]
    if existing:
        raise FileExistsError(
            "refusing to overwrite existing outputs: "
            + ", ".join(str(p) for p in existing))
