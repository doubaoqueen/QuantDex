"""第 50 步：东财涨跌停三池回填（D-093 研究原料，2026-11-19；D-122 扩为三池）。

背景：D-093 用 5 分钟 bar 近似了封板/炸板，但缺**封板资金/封板时间/炸板次数**——
D-093 量出的信息墙（封单强度不可观测）的合法踏板。东财涨停池接口
（ak.stock_zt_pool_em，与本项目既有东财源同级）恰好提供这些字段，但
**历史保留期仅约一个月（10-20 之前失忆，实测）**——过期即失，必须滚动采集。

D-122（2026-12-07 用户实录）：涨跌停观察面板此前扫 daily_by_date 分区自判——
但分区只含策略池（~880 只），"全池"名不副实（当日全市场涨停 51 只面板只显示
6 只，中央商场/家家悦等池外真涨停全部漏报）。跌停/炸板同样需要全市场源，
故把跌停股池（stock_zt_pool_dtgc_em）与炸板股池（stock_zt_pool_zbgc_em）
并入同一条采集链：同一保留窗口、同一 15:05 守卫、同一条幂等规则，分别落
dtpool.parquet / zbp.parquet（ztpool.parquet 的 schema 保持不变，下游 42/47/54
号不受影响）。

用法：
    python scripts/50_ztpool_backfill.py            # 回填保留窗口内全部交易日（幂等）
    python scripts/50_ztpool_backfill.py --days 5   # 只补最近 5 个交易日
落盘：data/store/market/ztpool/{ztpool,dtpool,zbp}.parquet（date+代码 主键，重跑覆盖去重）。
入链：10_daily_run 邮件后段每日调用（QUANTDEX_ZTPOOL=0 可关闭）。
"""
import sys
import time
from datetime import datetime

import _bootstrap  # noqa: F401
import pandas as pd

from config import STORE_DIR
from src.data.sources import ak
from src.data.storage import ParquetStore

OUT_DIR = STORE_DIR / "market" / "ztpool"
RETENTION_DAYS = 26        # 保留期约 22 个交易日，取 26 个日历日冗余
# 三池配置：接口 / 落盘名 / 保留列（缺列自动跳过——接口字段微调不至于断链）
POOLS = [
    ("涨停池", "ztpool.parquet", ak.stock_zt_pool_em,
     ["代码", "名称", "涨跌幅", "最新价", "成交额", "流通市值", "换手率",
      "封板资金", "首次封板时间", "最后封板时间", "炸板次数", "涨停统计",
      "连板数", "所属行业"]),
    ("跌停池", "dtpool.parquet", ak.stock_zt_pool_dtgc_em,
     ["代码", "名称", "涨跌幅", "最新价", "成交额", "流通市值", "换手率",
      "封单资金", "最后封板时间", "连续跌停", "开盘次数", "所属行业"]),
    ("炸板池", "zbp.parquet", ak.stock_zt_pool_zbgc_em,
     ["代码", "名称", "涨跌幅", "最新价", "涨停价", "成交额", "流通市值", "换手率",
      "首次封板时间", "炸板次数", "涨停统计", "振幅", "所属行业"]),
]


def trading_days_back(store: ParquetStore, days: int) -> list[str]:
    cal = pd.to_datetime(pd.read_parquet(
        STORE_DIR / "meta" / "trade_calendar.parquet", columns=["date"])["date"]).dt.strftime("%Y%m%d")
    today = pd.Timestamp.now().strftime("%Y%m%d")
    past = [d for d in cal if d <= today]
    return past[-days:]


def _merge(out_path, frames: list[pd.DataFrame]) -> None:
    """按日覆盖合并 + (date, 代码) 去重——重跑幂等。"""
    if not frames:
        return
    new = pd.concat(frames, ignore_index=True)
    if out_path.exists():
        old = pd.read_parquet(out_path)
        new = pd.concat([old[~old["date"].isin(new["date"])], new], ignore_index=True)
    new = new.drop_duplicates(subset=["date", "代码"], keep="last")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    new.to_parquet(out_path, index=False)
    print(f"   落盘 {len(new)} 行 × {new['date'].nunique()} 个交易日 → {out_path.name}")


def main() -> None:
    store = ParquetStore()
    days = int(sys.argv[sys.argv.index("--days") + 1]) if "--days" in sys.argv else RETENTION_DAYS
    targets = trading_days_back(store, days)
    today = pd.Timestamp.now().strftime("%Y%m%d")
    if datetime.now().time() < pd.Timestamp("15:05").time():
        # 盘前/盘中查"今天"，接口吐的是上一交易日的池子（占位数据）——跳过，收盘后补
        if today in targets:
            targets = [d for d in targets if d != today]
            print(f">> 盘中跳过今日（{today}）——收盘后 15:05 再补（盘前查今天=昨天占位数据）")
    print(f">> 涨跌停三池回填：最近 {len(targets)} 个交易日（保留期约 1 个月，过期即失）")

    for label, fname, fetch, cols in POOLS:
        out_path = OUT_DIR / fname
        frames = []
        for d in targets:
            try:
                df = fetch(date=d)
            except Exception as e:  # noqa: BLE001  单日失败不拖垮批次（休市日接口也可能抛）
                print(f"   {label} {d}: ✗ {str(e)[:50]}")
                continue
            if df is None or len(df) == 0:
                print(f"   {label} {d}: 0 只（休市或超保留期）")
                continue
            keep = [c for c in cols if c in df.columns]
            sub = df[keep].copy()
            sub.insert(0, "date", pd.to_datetime(d))
            frames.append(sub)
            print(f"   {label} {d}: {len(df)} 只", flush=True)
            time.sleep(0.3)
        if not frames:
            print(f"   {label}: 无新数据（保留 {out_path.name} 不动）")
            continue
        _merge(out_path, frames)

    print(">> D-122：涨跌停观察面板（/api/limit_watch）已改读三池——全市场收盘口径")


if __name__ == "__main__":
    main()
