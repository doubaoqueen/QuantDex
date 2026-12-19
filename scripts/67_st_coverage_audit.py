"""第 67 步：主板 ST 历史覆盖审计（66 号锦标赛的覆盖损失补充披露）。

为什么单独一个脚本：66 号报告 §2 的「完全没有 ST 记录的标的 = 0」只说明**每只标的
至少有一条记录**，不等于历史可用。实际有 780 只主板标的只有 ≤30 条 ST 记录
（约 22% 的池子），严格口径把它们的历史几乎全部剔除——这是样本外推时必须先说
清楚的损失，但它不改变 66 号任何已产出的数字或排序。

本脚本只读数据、只写覆盖审计文件：
  research_results/mainboard_tournament_20261209/coverage_diagnostic.json
  research_results/mainboard_tournament_20261209/ST_COVERAGE_APPENDIX.md
路径已存在即停，不覆盖。

用法：python scripts/67_st_coverage_audit.py
"""
from __future__ import annotations

import json

import pandas as pd

import _bootstrap  # noqa: F401
from config import STORE_DIR
from src.analysis.mainboard_tournament import ensure_new_paths, filter_mainboard_symbols
from src.data import universe
from src.data.market import get_kline
from src.data.storage import ParquetStore

RUN_ID = "mainboard_tournament_20261209"
WINDOW_START = pd.Timestamp("2018-01-02")
FULL_COVERAGE = 0.95
NEAR_ZERO = 0.05
SHORT_HISTORY_RECORDS = 30


def _sym6(symbol) -> str:
    s = str(symbol).strip()
    return s.zfill(6) if s.isdigit() and len(s) < 6 else s


def symbol_coverage(pit: pd.DataFrame, st: pd.DataFrame,
                    calendar: pd.DatetimeIndex) -> pd.DataFrame:
    """逐标的：应有交易日 vs 有 ST 记录的交易日。"""
    by_symbol = {sym: grp["date"] for sym, grp in st.groupby("symbol")}
    rows = []
    for row in pit.itertuples(index=False):
        sym = _sym6(row.symbol)
        in_d = pd.Timestamp(row.in_date)
        out_d = pd.Timestamp(row.out_date) if pd.notna(row.out_date) else None
        lo = max(in_d, calendar[0])
        hi = calendar[-1] if out_d is None else min(out_d - pd.Timedelta(days=1), calendar[-1])
        span = calendar[(calendar >= lo) & (calendar <= hi)]
        rec_dates = by_symbol.get(sym)
        if rec_dates is None:
            have, n_rec, first, last = 0, 0, pd.NaT, pd.NaT
        else:
            have = int(span.isin(rec_dates.to_numpy()).sum())
            n_rec = int(len(rec_dates))
            first, last = rec_dates.min(), rec_dates.max()
        days = int(len(span))
        rows.append({
            "symbol": sym, "in_date": in_d, "out_date": out_d,
            "expected_days": days, "covered_days": have,
            "coverage": (have / days) if days else 0.0,
            "n_records": n_rec, "first_record": first, "last_record": last,
        })
    return pd.DataFrame(rows)


def per_year_coverage(pit: pd.DataFrame, st: pd.DataFrame,
                      calendar: pd.DatetimeIndex) -> list:
    """逐年：该年应上市的标的日内覆盖率（日历口径，不扣停牌）。"""
    st_pairs = set(zip(st["symbol"], st["date"], strict=False))
    out = []
    for year in sorted({d.year for d in calendar}):
        days = calendar[calendar.year == year]
        if len(days) == 0:
            continue
        expected = covered = 0
        for row in pit.itertuples(index=False):
            sym = _sym6(row.symbol)
            in_d = pd.Timestamp(row.in_date)
            out_d = pd.Timestamp(row.out_date) if pd.notna(row.out_date) else None
            for d in days:
                if d < in_d or (out_d is not None and d >= out_d):
                    continue
                expected += 1
                if (sym, d) in st_pairs:
                    covered += 1
        out.append({"year": int(year), "expected_symbol_days": expected,
                    "covered_symbol_days": covered,
                    "coverage": (covered / expected) if expected else 0.0})
    return out


def _spread_sample(frame: pd.DataFrame, n: int = 5) -> list:
    """按代码序等距抽 n 只做示例（避免"取了前 10 个代码"看起来像随机样本）。"""
    if frame.empty:
        return []
    s = frame.sort_values("symbol").reset_index(drop=True)
    if len(s) <= n:
        picked = list(range(len(s)))
    else:
        step = (len(s) - 1) / (n - 1)
        picked = sorted({int(round(i * step)) for i in range(n)})
    return s.iloc[picked][["symbol", "n_records", "expected_days",
                           "covered_days", "coverage"]].to_dict("records")


def main() -> None:
    out_dir = STORE_DIR / "research_results" / RUN_ID
    if not (out_dir / "summary.json").exists():
        raise SystemExit(f"先跑 66 号脚本：缺少 {out_dir / 'summary.json'}")
    json_path = out_dir / "coverage_diagnostic.json"
    md_path = out_dir / "ST_COVERAGE_APPENDIX.md"
    ensure_new_paths(json_path, md_path)

    summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    end = pd.Timestamp(summary["data_end"])

    store = ParquetStore()
    pit = universe.load_mainboard_pit(store)
    pit = pit[pit["symbol"].isin(filter_mainboard_symbols(pit["symbol"]))].copy()
    pit["symbol"] = pit["symbol"].map(_sym6)
    st = store.read("meta", "st_flag", columns=["symbol", "date", "is_st"])
    st["symbol"] = st["symbol"].map(_sym6)
    st["date"] = pd.to_datetime(st["date"])
    st = st[st["date"].between(WINDOW_START, end)]

    cal = pd.DatetimeIndex(pd.to_datetime(get_kline("000300", adjust="none", store=store)["date"]))
    cal = cal[(cal >= WINDOW_START) & (cal <= end)].sort_values()

    cov = symbol_coverage(pit, st, cal)
    yearly = per_year_coverage(pit, st, cal)

    full = cov[cov["coverage"] >= FULL_COVERAGE]
    partial = cov[(cov["coverage"] >= NEAR_ZERO) & (cov["coverage"] < FULL_COVERAGE)]
    near_zero = cov[cov["coverage"] < NEAR_ZERO]
    short = cov[cov["n_records"] <= SHORT_HISTORY_RECORDS]

    payload = {
        "run_id": RUN_ID,
        "generated": pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S"),
        "window": [cal[0].strftime("%Y-%m-%d"), cal[-1].strftime("%Y-%m-%d")],
        "trading_days": int(len(cal)),
        "symbols": int(len(cov)),
        "full_coverage_symbols": int(len(full)),
        "partial_symbols": int(len(partial)),
        "near_zero_symbols": int(len(near_zero)),
        "symbols_with_le_30_records": int(len(short)),
        "expected_symbol_days": int(cov["expected_days"].sum()),
        "covered_symbol_days": int(cov["covered_days"].sum()),
        "calendar_coverage": float(cov["covered_days"].sum() / max(1, cov["expected_days"].sum())),
        "report_st_row_coverage": summary["st_audit"]["row_coverage"],
        "report_unknown_rows": summary["st_audit"]["unknown_rows"],
        "near_zero_symbols_list": sorted(near_zero["symbol"].tolist()),
        "near_zero_examples": _spread_sample(near_zero),
        "yearly": yearly,
    }
    json_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    lines = [
        "# 附录 A：主板 ST 历史覆盖缺口（66 号锦标赛的补充披露）",
        "",
        "> 本附录由 `scripts/67_st_coverage_audit.py` 事后生成，只做覆盖审计；",
        "> **不改变 66 号报告 §1–§8 的任何数字、参数或排序。**",
        "",
        "## A.1 为什么需要这一节",
        "",
        "66 号报告 §2 有一行「没有任何 ST 记录的标的（=0 也不等于无覆盖损失）」。",
        "这个 0 只说明每只标的都至少有 1 条记录，**不等于历史可用**。严格口径按",
        "「当日有记录且明确非 ST」保留股票日，于是只有零星记录的标的历史上几乎全被",
        "剔除。把「0 只无记录」读成「没有标的发生覆盖损失」是错的，故补此节。",
        "",
        "## A.2 覆盖率分布",
        "",
        f"- 审计窗口：{cal[0].date()} 至 {cal[-1].date()}，交易日 {len(cal):,} 个",
        f"- 标的数：{len(cov):,}（主板 PIT，含已退市）",
        f"- 覆盖率 ≥ {FULL_COVERAGE:.0%} 的标的：{len(full):,}（{len(full)/len(cov):.1%}）",
        f"- 覆盖率 {NEAR_ZERO:.0%}–{FULL_COVERAGE:.0%} 的标的：{len(partial):,}（{len(partial)/len(cov):.1%}）",
        f"- 覆盖率 < {NEAR_ZERO:.0%} 的标的：{len(near_zero):,}（{len(near_zero)/len(cov):.1%}）",
        f"- ST 记录 ≤ {SHORT_HISTORY_RECORDS} 条的标的：{len(short):,}（{len(short)/len(cov):.1%}）",
        "",
        f"日历口径的标的日覆盖率：{payload['calendar_coverage']:.2%}"
        f"（{payload['covered_symbol_days']:,} / {payload['expected_symbol_days']:,}）；"
        f"66 号报告 §2 的 {summary['st_audit']['row_coverage']:.2%} 是**面板实际行**口径。",
        "",
        f"这 {len(near_zero):,} 只的代码与记录数见 coverage_diagnostic.json 的",
        "near_zero_symbols_list；下面按代码序等距抽 5 只，只为看清规模，不是随机样本：",
        "",
        "| 代码 | ST 记录数 | 应有交易日 | 有记录交易日 | 覆盖率 |",
        "|---|---:|---:|---:|---:|",
    ]
    for row in payload["near_zero_examples"]:
        lines.append(f"| {row['symbol']} | {row['n_records']} | {row['expected_days']} | "
                     f"{row['covered_days']} | {row['coverage']:.2%} |")

    lines += [
        "",
        "## A.3 逐年覆盖率",
        "",
        "| 年份 | 应有标的日 | 有记录标的日 | 覆盖率 |",
        "|---:|---:|---:|---:|",
    ]
    for item in yearly:
        lines.append(f"| {item['year']} | {item['expected_symbol_days']:,} | "
                     f"{item['covered_symbol_days']:,} | {item['coverage']:.2%} |")

    lines += [
        "",
        "## A.4 对结论的影响（怎么说才不越界）",
        "",
        "1. **不影响三组之间的可比性**：三个策略家族与主板等权控制组跑在同一份严格",
        "   样本上，被剔除的标的对所有人一样不存在，因此「谁比谁好」的比较仍成立。",
        "2. **影响外部有效性**：有效样本实际由「ST 历史完整」的标的构成，少了约 22%",
        "   的池子。若这些标的的系统性特征（板块、上市年份、流动性）与留存样本不同，",
        "   则结论不能直接外推到「全部主板股票」。",
        "3. **不构成改用宽口径的理由**：把未知当非 ST 会引入前视与幸存者偏差，",
        "   预注册已明确排除该做法；本附录只做披露，不重跑、不改判。",
        "4. 若要修复，正确做法是**补齐 meta/st_flag 的抓取**（61 号脚本按标的全量重抓），",
        "   再在预注册框架下重跑一轮新实验——不能在本轮结果上打补丁。",
        "",
    ]
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f">> symbols={len(cov)} full={len(full)} near_zero={len(near_zero)} "
          f"calendar_coverage={payload['calendar_coverage']:.2%}", flush=True)
    print(f">> wrote {json_path} and {md_path}", flush=True)


if __name__ == "__main__":
    main()