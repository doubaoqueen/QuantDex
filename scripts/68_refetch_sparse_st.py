"""第 68 步：稀疏 ST 历史全量重抓（第二轮锦标赛前的数据修复，2026-12-10）。

背景（见 data/store/research_results/mainboard_tournament_20261209/ST_COVERAGE_APPENDIX.md）：
  61 号断点续抓按 `last_date + 1` 增量补数，2026-11-27 之后新增进表的 ~870 只主板
  标的只有零星几行（首行 2026-11-27 起），增量逻辑**永远不会**再补它们的早期历史；
  66 号严格口径（当日有记录且明确非 ST 才保留）因此把约 25% 的股票日整段剔除。

本脚本做什么（只修 meta/st_flag 的覆盖缺口，不碰策略/回测/生产链配置）：
  1. 用 PIT 上市区间 + 交易日历算每只主板标的的 ST 覆盖率（预期交易日 vs 表内行）；
  2. 覆盖率 < 95% 的标的 = 稀疏标的：先把它们现有行备份到 research_results，
     再从表中删除（使续抓逻辑 since=start 触发全量重抓）；
  3. update_st_flag_parallel 全量重抓这些标的（每只一次 baostock 请求）；
  4. 重算覆盖率，写审计 json；失败标的保留在 failed 列表（退出码 1）。

与 61 相同的写仓锁：与日更链/61 并发会互相覆盖整表（D-118 事故）。

用法：
    python scripts/68_refetch_sparse_st.py               # 默认 6 进程
    python scripts/68_refetch_sparse_st.py --processes 8
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd

import _bootstrap  # noqa: F401
from config import STORE_DIR
from src.data import universe
from src.data.storage import ParquetStore

DEFAULT_RUN_ID = "st_flag_refetch_20261210"
COVERAGE_GATE = 0.95


def expected_trading_days(pit: pd.DataFrame, calendar: pd.DatetimeIndex,
                          start: pd.Timestamp) -> pd.DataFrame:
    """每只标的在 [max(上市, ST表起点), 退市/今天] 区间内的应有交易日数。"""
    today = pd.Timestamp.now().normalize()
    rows = []
    for row in pit.itertuples(index=False):
        sym = str(row.symbol).zfill(6)
        lo = max(pd.Timestamp(row.in_date), start)
        hi = today if pd.isna(row.out_date) else min(pd.Timestamp(row.out_date) - pd.Timedelta(days=1), today)
        span = calendar[(calendar >= lo) & (calendar <= hi)]
        rows.append({"symbol": sym, "expected": int(len(span))})
    return pd.DataFrame(rows)


def coverage_table(pit: pd.DataFrame, st: pd.DataFrame,
                   calendar: pd.DatetimeIndex, start: pd.Timestamp) -> pd.DataFrame:
    exp = expected_trading_days(pit, calendar, start)
    have = st.groupby("symbol").size().rename("covered")
    out = exp.merge(have, on="symbol", how="left")
    out["covered"] = out["covered"].fillna(0).astype(int)
    # expected == 0（退市早于 ST 表起点 / 尚未上市）没有"应覆盖"可言，
    # 记 1.0 而不是 0.0——否则会被误判成稀疏标的、删掉再抓、最后抓空。
    out["coverage"] = (out["covered"] / out["expected"].clip(lower=1)).where(
        out["expected"] > 0, 1.0)
    return out


def main() -> int:
    from src.live.proclock import try_lock
    if try_lock(STORE_DIR / "sim" / ".pipeline.lock") is None:
        print(">> [lock] 另一个写入实例正在运行（或日更链在跑），本次退出", flush=True)
        return 3

    processes = 3          # 6 进程曾把 baostock 账号打到"黑名单用户"，降并发
    run_id = DEFAULT_RUN_ID
    dry_run = "--dry-run" in sys.argv
    for flag in ("--processes", "--run-id"):
        if flag in sys.argv:
            val = sys.argv[sys.argv.index(flag) + 1]
            if flag == "--processes":
                processes = int(val)
            else:
                run_id = val.strip()
    run_dir = STORE_DIR / "research_results" / run_id

    store = ParquetStore()
    pit = universe.load_mainboard_pit(store)
    pit = pit[pit["symbol"].isin(universe.mainboard_symbols(store))].copy()
    pit["symbol"] = pit["symbol"].astype(str).str.zfill(6)

    st = store.read_or_empty("meta", universe.ST_FLAG_NAME)
    st["symbol"] = st["symbol"].astype(str).str.zfill(6)
    st["date"] = pd.to_datetime(st["date"])

    cal_src = store.read_or_empty("meta", "trade_calendar")
    if len(cal_src):
        col = "date" if "date" in cal_src.columns else cal_src.columns[0]
        calendar = pd.DatetimeIndex(pd.to_datetime(cal_src[col], errors="coerce").dropna().unique()).sort_values()
    else:
        k = universe.get_kline("000300", adjust="none", store=store) if hasattr(universe, "get_kline") else None
        if k is None:
            from src.data.market import get_kline
            k = get_kline("000300", adjust="none", store=store)
        calendar = pd.DatetimeIndex(pd.to_datetime(k["date"]).unique()).sort_values()
    start = pd.Timestamp(universe.ST_FLAG_START)

    before = coverage_table(pit, st, calendar, start)
    sparse = sorted(before.loc[before["coverage"] < COVERAGE_GATE, "symbol"].tolist())
    print(f">> 覆盖率 < {COVERAGE_GATE:.0%} 的主板标的：{len(sparse)} / {len(before)}；"
          f"整表 {len(st):,} 行", flush=True)
    if not sparse:
        print(">> 无需修复", flush=True)
        return 0
    if dry_run:
        print(f">> [dry-run] 不写盘；稀疏标的示例 {sparse[:10]}", flush=True)
        return 0

    # 备份将被删除的行（审计留痕），再从表中删除以触发 since=start 全量重抓
    run_dir.mkdir(parents=True, exist_ok=True)
    backup = run_dir / "removed_rows_before_refetch.parquet"
    if backup.exists():
        raise SystemExit(f"备份已存在，拒绝覆盖：{backup}；请用 --run-id 指定新目录")
    removed = st[st["symbol"].isin(sparse)]
    removed.to_parquet(backup, index=False)
    kept = st[~st["symbol"].isin(sparse)]
    store.write_atomic(kept, "meta", universe.ST_FLAG_NAME,
                       source="baostock/isST", date_col="date")
    print(f">> 已备份并移除 {len(removed):,} 行（{removed['symbol'].nunique()} 只）；"
          f"表内剩余 {len(kept):,} 行，开始全量重抓（进程 {processes}）", flush=True)

    stats = universe.update_st_flag_parallel(sparse, store=store, processes=processes)

    after = coverage_table(pit, store.read_or_empty("meta", universe.ST_FLAG_NAME), calendar, start)
    fixed = int(((before["coverage"] < COVERAGE_GATE) & (after["coverage"] >= COVERAGE_GATE)).sum())
    still = sorted(after.loc[after["coverage"] < COVERAGE_GATE, "symbol"].tolist())
    audit = {
        "generated": pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S"),
        "gate": COVERAGE_GATE,
        "sparse_before": len(sparse),
        "fixed_to_gate": fixed,
        "still_below_gate": len(still),
        "still_below_gate_symbols": still[:200],
        "updated": int(stats.get("updated", 0)),
        "empty": int(stats.get("empty", 0)),
        "failed_count": int(len(stats.get("failed", []))),
        "failed_sample": [list(x) for x in stats.get("failed", [])[:50]],
        "removed_rows": int(len(removed)),
        "rows_before": int(len(st)),
        "rows_after": int(stats.get("rows", 0)),
        "processes": processes,
        "calendar_span": [str(calendar[0].date()), str(calendar[-1].date())],
    }
    (run_dir / "audit.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f">> 修复：{fixed}/{len(sparse)} 只达到 {COVERAGE_GATE:.0%}；"
          f"仍不足 {len(still)} 只 | 新抓 {stats['updated']}、失败 {len(stats['failed'])} | "
          f"表内 {stats['rows']:,} 行", flush=True)
    for code, err in stats["failed"][:10]:
        print(f"   FAIL {code}: {err}", flush=True)
    print(f">> 审计：{run_dir / 'audit.json'}", flush=True)
    return 1 if stats["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
