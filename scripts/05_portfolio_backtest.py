"""
第 5 步：组合 / 截面回测 —— 20日动量 + 低波 Top-N 等权，定期调仓，对比基准。

用法：
    python scripts/05_portfolio_backtest.py                 # 沪深300 PIT 池, Top50, 每20交易日调仓
    python scripts/05_portfolio_backtest.py 000905 30 20    # 指数 / TopN / 调仓间隔
前置：本地日线数据已由 04 脚本抓取（本脚本纯离线计算，不联网）。
输出：终端绩效 → data/store/portfolio_results/（净值 parquet + 回测图 PNG）
"""
import sys

import _bootstrap  # noqa: F401
import pandas as pd

from config import STORE_DIR
from src.analysis.factors import build_factor_panel, load_st_flag
from src.analysis.plot import plot_backtest
from src.backtest.portfolio import (
    benchmark_total_return,
    portfolio_performance,
    run_portfolio_backtest,
)
from src.data import financials, universe
from src.data.market import get_kline, load_price_matrix
from src.data.storage import ParquetStore
from src.strategies.multi_factor import (
    momentum_lowvol_topn,
    topk_dropout_topn,
    turnover_lowvol_dividend_topn,
    turnover_lowvol_reversal_topn,
)

START_DATE = "20180101"


def _print_st_filter(diag: dict | None) -> None:
    """打印 ST 剔除口径统计（D-118：剔除多少行、是否回退今日名单、表内最新日）。"""
    if not diag:
        return
    if diag.get("mode") == "today":
        print(f"   [st] 今日名单口径（D-071 旧口径，含前视）：剔除 {diag.get('dropped', 0):,} 行",
              flush=True)
        return
    warn = (f"；⚠️ 有 {diag['symbols_without_record']} 只标的整只无记录"
            if diag.get("symbols_without_record") else "")
    print(f"   [st] 按日口径：当日 ST 剔除 {diag.get('in_st', 0):,} 行；"
          f"表内无记录回退 {diag.get('fell_back', 0):,} 行（其中按今日名单再剔除 "
          f"{diag.get('fell_back_dropped', 0):,}）；表内最新日 {diag.get('as_of')}{warn}",
          flush=True)


def main() -> None:
    index_code = sys.argv[1] if len(sys.argv) > 1 else "000300"
    top_n = int(sys.argv[2]) if len(sys.argv) > 2 else 50
    rebalance = int(sys.argv[3]) if len(sys.argv) > 3 else 20

    store = ParquetStore()
    # D-124：股票池二选一。csi300=指数 PIT 成分（D-028 起的历史口径）；
    # mainboard=无门槛主板全池（用户 2026-12-08 指认：真正能买的是主板，
    # 沪深300 只是指数成分且含创/科——10 万/50 万门槛，与"我能买什么"无关）。
    universe_name = "csi300"
    if "--universe" in sys.argv:
        i = sys.argv.index("--universe")
        universe_name = sys.argv[i + 1] if i + 1 < len(sys.argv) else ""
    if universe_name not in ("csi300", "mainboard"):
        raise SystemExit(f"未知 --universe {universe_name!r}（合法：csi300 / mainboard）")
    if universe_name == "mainboard":
        pit = universe.load_mainboard_pit(store)
        symbols = sorted(pit["symbol"].unique())
        bench_code = "000300"          # 基准仍用沪深300，两池同基准才可比
        uni_suffix = "_mb"
    else:
        pit = universe.load_pit_constituents(index_code, store)
        symbols = universe.pit_union_symbols(index_code, store)
        bench_code = index_code
        uni_suffix = ""
    print(f">> 股票池[{universe_name}]：{len(symbols)} 只历史并集，基准 {bench_code}")
    # D-118：默认按**当日** ST 状态剔除（61 号脚本的 meta/st_flag）；--st-today 回旧口径对照
    st_mode: bool | str = "today" if "--st-today" in sys.argv else True
    st_flag = load_st_flag(store)

    print(f">> 构建 PIT 因子面板（{universe_name}，{len(symbols)} 只历史并集）...")
    panel = build_factor_panel(store, symbols, start=START_DATE,
                               pit_constituents=pit, exclude_st=st_mode)
    _print_st_filter(panel.attrs.get("st_filter"))
    print(f"   面板 {panel['date'].min().date()} ~ {panel['date'].max().date()}，"
          f"{panel['symbol'].nunique()} 只，{len(panel)} 行")

    strategy = sys.argv[4] if len(sys.argv) > 4 else "corrected"
    # D-106 事故守卫：未知策略名过去会静默落入 corrected 分支（产物无后缀易错认口径）
    if strategy not in ("legacy", "corrected", "dividend", "topkdrop"):
        raise SystemExit(f"未知策略名 {strategy!r}（合法：legacy/corrected/dividend/topkdrop）"
                         "——拒绝静默 fallback")
    div_panel = None
    if strategy == "dividend":
        try:
            div_panel = financials.load_dividend_panel(store, symbols)
        except Exception as e:  # noqa: BLE001
            # D-106 教训：分红面板失败过去会静默降级 corrected——把"红利意图"跑成
            # corrected 数字。改为硬失败，保真口径不许静默换档。
            raise SystemExit(f"分红面板加载失败（{e}）——拒绝静默降级 corrected；"
                             "请先修分红数据再重跑（12 号 --force）") from e
    if div_panel is not None:
        panel = build_factor_panel(store, symbols, start=START_DATE,
                                   pit_constituents=pit, dividend_panel=div_panel,
                                   exclude_st=st_mode)
    print(f">> 策略[{strategy}]：每 {rebalance} 交易日调仓，Top {top_n} 等权")
    if strategy == "legacy":
        W = momentum_lowvol_topn(panel, top_n=top_n, rebalance_days=rebalance)
    elif strategy == "dividend":
        W = turnover_lowvol_dividend_topn(panel, top_n=top_n, rebalance_days=rebalance)
    elif strategy == "topkdrop":
        W = topk_dropout_topn(panel,
                              [("turnover_20", -1), ("vol_20", -1), ("rev_5", -1)],
                              topk=top_n, n_drop=5, rebalance_days=rebalance)
    else:
        W = turnover_lowvol_reversal_topn(panel, top_n=top_n, rebalance_days=rebalance)
    print(f"   信号日 {len(W)} 个，覆盖标的 {W.shape[1]} 只")

    # D-050：价格用**全历史**（不按 PIT 删行），PIT 只用于"能不能买"。
    # 早先直接用 panel.pivot 会留下非成分期间的价格空洞，引擎 ffill 补洞后
    # 在股票重回指数那天把几年涨跌压成一天，净值被系统性抬高。
    prices, opens = load_price_matrix(symbols, start=START_DATE, store=store)
    panel_dates = pd.DatetimeIndex(sorted(pd.to_datetime(panel["date"]).unique()))
    prices = prices.reindex(panel_dates)
    opens = opens.reindex(panel_dates)            # D-034 开盘执行
    print(f"   价格矩阵 {prices.shape[0]} 交易日 × {prices.shape[1]} 只（全历史口径）")

    bench_ret = None
    try:
        b = get_kline(bench_code, adjust="none", store=store)
        b = b.set_index("date")["close"]
        # D-118：基准改全收益近似（价格指数 + 2%/年股息，D-096 强制口径①）
        bench_ret = benchmark_total_return(b)
        print("   基准：", bench_code, "（全收益近似：价格指数 + 2%/年股息）")
    except FileNotFoundError:
        print("   [warn] 无指数日线，跳过基准对比（可在 02 脚本补指数后再跑）")

    # 保真口径：最低佣金 5 元/笔、过户费 0.001%、涨跌停/停牌跳过、100 万名义本金
    # 注意：价格用前复权（qfq），其收益已包含分红效应（除权日价格平滑），
    #       因此这里不再叠加现金分红（否则双重计算；见 DECISIONS.md）
    res = run_portfolio_backtest(
        W, prices, fee=0.00025, min_fee=5.0, slippage=0.0005,
        stamp_duty=0.0005, transfer_fee=0.00001, limit_skip=True,
        init_capital=1_000_000.0, benchmark_returns=bench_ret,
        open_prices=opens,             # T+1 开盘执行=影子盘口径
        statutory_costs=True,          # D-118：印花税/过户费按成交日法定费率
        st_flag=st_flag)               # D-118：主板 ST 当日按 ±5% 判涨跌停（F-21 回测侧）
    print(f"   保真约束：跳过 {res['n_skipped']} 笔（涨停买不进/跌停卖不出/停牌）")
    c = res["costs"]
    print(f"   成本合计 {c['total']:,.2f} 元（佣金 {c['commission']:,.0f} "
          f"印花税 {c['stamp_duty']:,.0f} 过户费 {c['transfer']:,.0f} "
          f"滑点 {c['slippage']:,.0f}）")
    perf = portfolio_performance(res)

    print()
    print("== 组合绩效 ==")
    for k, v in perf.items():
        if k == "调仓次数":
            print(f"  {k}: {int(v)}")
        elif k == "年均换手率":
            print(f"  {k}: {v:.0%}")
        elif isinstance(v, float) and k in ("夏普比率", "Calmar比率", "信息比率"):
            print(f"  {k}: {v:.2f}")
        elif isinstance(v, float) and k.startswith("成本"):
            print(f"  {k}: {v:,.0f} 元")
        elif isinstance(v, float):
            print(f"  {k}: {v:.2%}")
        else:
            print(f"  {k}: {v}")

    out = STORE_DIR / "portfolio_results"
    out.mkdir(parents=True, exist_ok=True)
    suffix = "_div" if strategy == "dividend" else ("_tk" if strategy == "topkdrop" else "")
    tag = f"{index_code}_top{top_n}_reb{rebalance}" + suffix + uni_suffix
    res["nav"].rename("nav").to_frame().to_parquet(out / f"nav_{tag}.parquet")
    W.to_parquet(out / f"weights_{tag}.parquet")
    # D-124：池内等权日收益（同 PIT + 同日 ST 剔除口径）——用来回答"变强是选股
    # 能力，还是仅仅吃到了更宽池子的 beta"。没有这条基准，宽池跑赢很容易被误读成 alpha。
    try:
        ew = panel.groupby("date")["ret"].mean().sort_index().dropna()
        ew_df = (ew.rename("ret").to_frame().reset_index()
                 .rename(columns={"index": "date"}))
        ew_df.attrs = {}          # panel.attrs 带 Timestamp，pyarrow 序列化会失败
        ew_df[["date", "ret"]].to_parquet(out / f"ew_{tag}.parquet")
        print(f"   池内等权基准：{len(ew)} 个交易日 → ew_{tag}.parquet")
    except Exception as e:  # noqa: BLE001
        print(f"[warn] 池内等权基准写入失败: {e}")

    # --no-archive（D-117）：日更链里每晚刷新回测产物时不写实验存档——
    # 时间戳 JSON 一天 6 份会把研究档案刷屏；手动跑研究时默认照旧存档。
    if "--no-archive" in sys.argv:
        print(">> 跳过实验存档（--no-archive，日更链口径）")
    else:
        try:
            from src.analysis.experiments import record
            record("portfolio_backtest",
                   params={"index": index_code, "top_n": top_n, "rebalance": rebalance,
                           "strategy": strategy, "universe": universe_name},
                   metrics={k: (float(v) if isinstance(v, (int, float)) else v)
                            for k, v in perf.items()},
                   notes="05 保真口径（佣金含最低5元/印花/过户/滑点/涨跌停停牌跳过）",
                   artifacts=[f"portfolio_results/nav_{tag}.parquet"])
        except Exception as e:  # noqa: BLE001
            print(f"[experiments] 记录失败: {e}")

    # 复用 plot.plot_backtest：构造其所需列
    plot_df = pd.DataFrame({"date": res["dates"], "nav": res["nav"].values,
                            "drawdown": res["drawdown"].values})
    if "benchmark_nav" in res:
        plot_df["benchmark_nav"] = res["benchmark_nav"].values
    try:
        p = plot_backtest(plot_df, title=f"{index_code} 动量+低波 Top{top_n} 等权",
                          name=tag, out_dir=out / "plots")
        print()
        print(f">> 回测图已保存: {p}")
    except Exception as e:  # noqa: BLE001
        print()
        print(f"[warn] 出图失败: {e}")


if __name__ == "__main__":
    main()
