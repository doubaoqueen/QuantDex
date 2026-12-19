"""第 64 步：无门槛主板池数据抓取（D-124，2026-12-08）。

背景（用户 2026-12-08 指认）：项目长期用「沪深300」当股票池，被误读成
「沪深两市 300 只」——实际 300 只是指数成分，且含创业板/科创板（开户门槛
10 万 / 50 万）。用户当前资金达不到门槛，真正能买的是**沪深主板**（无资产门槛）。
本脚本把主板 PIT 池（含已退市股）的日线/ST 标记补进仓库，供 05/06 重跑。

数据源分工（实测 2026-12-08）：
  - 在市标的：新浪 stock_zh_a_daily（qfq，~0.5 秒/只；与 baostock qfq 收益率
    实测逐日一致，8 只对照 6 只零差异、最大 12bp/日）；
  - 已退市标的：baostock（东财/新浪对退市股无数据；baostock ~6 秒/只）。
  - qfq 换手率口径由 standardize_sina_daily 统一为百分数（新浪原始为比例）。

用法：
    python scripts/64_fetch_mainboard.py --dry-run      # 只看缺口，不抓
    python scripts/64_fetch_mainboard.py                # 全量（日线 + ST 标记）
    python scripts/64_fetch_mainboard.py --skip-st      # 只补日线
    python scripts/64_fetch_mainboard.py --kinds alive  # 只补在市
    python scripts/64_fetch_mainboard.py --limit 20     # 调试
"""
import sys
import time

import _bootstrap  # noqa: F401
import pandas as pd

from config import DEFAULT_START_DATE, STORE_DIR
from src.data import universe
from src.data.market import kline_file_name, update_kline_batch
from src.data.schema import normalize_code
from src.data.storage import ParquetStore

CHUNK_SINA = 150
CHUNK_BS = 80


def _have_qfq(store, sym: str) -> bool:
    return store.exists("daily", kline_file_name(normalize_code(sym), "qfq"))


def _local_last(store, sym: str):
    try:
        return pd.to_datetime(
            store.read("daily", kline_file_name(normalize_code(sym), "qfq"),
                       columns=["date"])["date"]).max()
    except Exception:  # noqa: BLE001
        return None


def main() -> None:
    flags = sys.argv[1:]
    dry = "--dry-run" in flags
    skip_st = "--skip-st" in flags
    kinds = "all"
    if "--kinds" in flags:
        kinds = sys.argv[sys.argv.index("--kinds") + 1]
    limit = int(flags[flags.index("--limit") + 1]) if "--limit" in flags else 0
    # --source 可覆盖数据源（默认：日更=bs，手动全量=sina）。em=东财，不走 V8。
    src_override = (sys.argv[sys.argv.index("--source") + 1]
                    if "--source" in flags else None)

    store = ParquetStore()
    pit = universe.load_mainboard_pit(store)
    cutoff = pd.Timestamp("2017-06-01")     # 回测 2018 起 + 预热；此前退市的不影响

    # D-124/A（2026-12-08 用户选 A）：夜链每日增量模式。
    #   - 只更新**当前在市**的主板标的（退市股数据已补齐，不再每天白请求）；
    #   - 剔除 STAGE 1（02b，沪深300 PIT 并集）刚更新过的标的，避免重复请求；
    #   - ST 标记不随日更（单只 baostock ~3 秒，3490 只要几十分钟）——按周/月用
    #     61 --mainboard --processes 4 单独刷。
    daily = "--daily" in flags
    if daily:
        alive = pit[pit["out_date"].isna()]
        covered = set(universe.pit_union_symbols("000300", store))
        alive_targets = [s for s in alive["symbol"] if s not in covered]
        dead_targets = []
        if not skip_st:
            skip_st = True
            print(">> [--daily] ST 标记不随日更（按周/月跑 61 --mainboard --processes 4）",
                  flush=True)
        print(f">> 每日主板增量：在市 {len(alive)} 只，其中 {len(alive) - len(alive_targets)} 只"
              f"已由 STAGE 1 覆盖，本次更新 {len(alive_targets)} 只", flush=True)
    else:
        alive = pit[pit["out_date"].isna() | (pit["out_date"] > cutoff)]
        dead = pit[pit["out_date"].notna() & (pit["out_date"] <= cutoff)]
        alive_targets = [s for s in alive["symbol"]]
        dead_targets = [s for s in dead["symbol"] if not _have_qfq(store, s)]
        print(f">> 主板 PIT 池 {len(pit)} 只（在市 {len(alive)}、2017-06 后退市 {len(dead)}）",
              flush=True)
        print(f"   在市待更新 {len(alive_targets)} 只（缺失 "
              f"{sum(1 for s in alive_targets if not _have_qfq(store, s))}）", flush=True)
        print(f"   退市待补 {len(dead_targets)} 只（已有 "
              f"{len(dead['symbol']) - len(dead_targets)}）", flush=True)
    if kinds not in ("all", "alive", "delisted"):
        raise SystemExit(f"--kinds 非法 {kinds!r}（all/alive/delisted）")
    if limit:
        alive_targets = alive_targets[:limit]
        dead_targets = dead_targets[:limit]
    if dry:
        print(">> --dry-run：不抓取")
        return

    # R3-02：与 02b/10/61 共用 .pipeline.lock——webapp 自动更新与夜链不得并发写
    # registry / 同一批行情。夜链里正常秒级拿到；拿不到最多等 15 分钟再放弃。
    from src.live.proclock import try_lock
    lock = None
    for _ in range(90):
        lock = try_lock(STORE_DIR / "sim" / ".pipeline.lock")
        if lock:
            break
        time.sleep(10)
    if lock is None:
        print(">> [lock] 另一个更新/流水线实例持续占用锁（等待 15 分钟），本次退出", flush=True)
        raise SystemExit(3)

    # 分区写入是 git 增量层，全量回填会让 flush 反复整日重写（且仓库里曾有 215 个
    # 历史损坏分区，实测 flush 报错并把增量留在内存里累积）。普通模式默认跳过：
    # 只写 per-symbol 日线（回测真正读的层），完成后用 17 号重建分区。
    # --daily 模式保持写入（增量一天一写，正是分区层的设计用途）。--partitions 强制开启。
    if "--partitions" not in flags and not daily:
        import src.data.partitions as _parts
        _parts.queue_daily = lambda *a, **k: None
        print(">> [partitions] 本次跳过按日分区写入（完成后跑 17 号重建）", flush=True)

    t0 = time.time()
    if kinds in ("all", "alive") and alive_targets:
        # D-124 事故（2026-12-08 19:22 首次进夜链）：在市日线用新浪 qfq 时
        # py_mini_racer(V8) 段错误，进程被 0x80000003 终止，主板数据没更新成
        # （D-008 的已知雷：新浪复权因子的 V8 解码在本机会原生崩溃，之前的
        # 全量回填只是没踩中）。日更改用 baostock：稳定、覆盖全，代价是串行，
        # 实测增量 ~0.4s/只（2415 只约 15-20 分钟）；手动全量仍可用新浪提速。
        src = src_override or ("bs" if daily else "sina")
        workers = 1 if src == "bs" else 6
        print(f">> [在市日线] {src} qfq，{len(alive_targets)} 只，分块 "
              f"{CHUNK_BS if daily else CHUNK_SINA}", flush=True)
        failed: list = []
        chunk_size = CHUNK_BS if daily else CHUNK_SINA
        for i in range(0, len(alive_targets), chunk_size):
            chunk = alive_targets[i:i + chunk_size]
            r = update_kline_batch(chunk, asset="stock", adjust="qfq",
                                   full_start=DEFAULT_START_DATE, source=src,
                                   store=store, workers=workers, bs_fallback=True)
            failed.extend(r.pop("__failed__", []))
            print(f"   在市进度 {min(i + chunk_size, len(alive_targets))}/{len(alive_targets)}"
                  f"（失败累计 {len(failed)}，已用 {time.time() - t0:.0f}s）", flush=True)
        if failed:
            print(f"   在市失败 {len(failed)} 只：{failed[:5]}", flush=True)

    if kinds in ("all", "delisted") and dead_targets:
        print(f">> [退市日线] baostock，{len(dead_targets)} 只，分块 {CHUNK_BS}", flush=True)
        failed_bs: list = []
        for i in range(0, len(dead_targets), CHUNK_BS):
            chunk = dead_targets[i:i + CHUNK_BS]
            r = update_kline_batch(chunk, asset="stock", adjust="qfq",
                                   full_start=DEFAULT_START_DATE, source="bs",
                                   store=store, workers=1)
            failed_bs.extend(r.pop("__failed__", []))
            print(f"   退市进度 {min(i + CHUNK_BS, len(dead_targets))}/{len(dead_targets)}"
                  f"（失败累计 {len(failed_bs)}，已用 {time.time() - t0:.0f}s）", flush=True)
        if failed_bs:
            print(f"   退市失败 {len(failed_bs)} 只：{failed_bs[:5]}", flush=True)

    if not skip_st:
        print(f">> [ST 标记] baostock isST，{len(pit)} 只，增量", flush=True)
        st = universe.update_st_flag(pit["symbol"].tolist(), store=store,
                                     log=lambda m: print(m, flush=True))
        print(f"   ST 完成：更新 {st['updated']}、已最新 {st['uptodate']}、"
              f"空 {st['empty']}、失败 {len(st['failed'])}；表内 {st['rows']:,} 行", flush=True)
        if st["failed"]:
            print(f"   失败样例：{st['failed'][:5]}", flush=True)

    # D-139：主板非沪深300 标的原先不在 02b 的 qfq 护栏范围内；分红补全后暴露 6 只
    # 除权锚点断裂（25 号外部基准发现、02b 的 949 只范围看不到）。日更末尾对主板全池做
    # 行级自洽扫描；破裂则全史重抓修复，避免"分红表更新了但 qfq 价格没复权"。
    try:
        from src.data.market import ensure_qfq_integrity
        # 001914 的 2019-06-06 是 baostock qfq 上游锚点异常（D-139 已登记例外，重抓修不好）；
        # 跳过它避免每天空跑一次全史重抓；其它标的/其它日期仍会被扫描修复。
        guard_syms = [str(s) for s in pit["symbol"] if str(s) != "001914"]
        print(f">> [guardrail] 主板 qfq 自洽扫描 {len(guard_syms)} 只...", flush=True)
        gfail = ensure_qfq_integrity(guard_syms, store=store)
        if gfail:
            print(f"   [guardrail] 修复失败 {len(gfail)} 只：{gfail[:5]}", flush=True)
    except Exception as e:  # noqa: BLE001  护栏失败不能拖垮日更
        print(f">> [guardrail] 扫描/修复失败（不阻断日更）: {type(e).__name__}: {str(e)[:120]}",
              flush=True)

    print(f">> 完成，用时 {time.time() - t0:.0f}s；仓库 {STORE_DIR / 'market' / 'daily'}", flush=True)
    lock.close()


if __name__ == "__main__":
    main()
