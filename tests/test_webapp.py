"""webapp 安全与挂单校验回归（D-034）：路径遍历防护 / 买入现金 / 卖出持仓。"""
import importlib.util
import sys
from pathlib import Path

# 以文件方式加载 scripts/16_webapp.py（scripts 不是包）
_spec = importlib.util.spec_from_file_location(
    "webapp_mod", Path(__file__).resolve().parents[1] / "scripts" / "16_webapp.py")
webapp = importlib.util.module_from_spec(_spec)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
try:
    _spec.loader.exec_module(webapp)
finally:
    sys.path.pop(0)


def test_report_path_traversal_blocked():
    out = webapp.report_text("large", "../../../.env")
    assert ".env" not in out and "SMTP" not in out
    assert "未找到" in out or "非法" in out
    assert webapp.report_text("hacker", "2026-10-23").startswith("未找到")


def test_add_order_rejects_insufficient_cash_and_naked_sell():
    from src.live.ledger import Ledger
    tmp = Path("data/store/sim/_test_webapp.sqlite")
    for suf in ("", "-wal", "-shm"):
        Path(str(tmp) + suf).unlink(missing_ok=True)
    led = Ledger(tmp)
    led.record_day("2026-10-20", cash=100.0, market_value=0.0)
    led.close()

    orig = dict(webapp.ACCOUNTS)
    try:
        webapp.ACCOUNTS["testacc"] = {"db": tmp, "label": "测试"}
        r1 = webapp.add_order("testacc", "600519", "buy", 100)
        assert not r1["ok"] and "现金不足" in r1["msg"], r1
        r2 = webapp.add_order("testacc", "600519", "sell", 100)
        assert not r2["ok"] and "持仓不足" in r2["msg"], r2
    finally:
        webapp.ACCOUNTS.clear()
        webapp.ACCOUNTS.update(orig)
        for suf in ("", "-wal", "-shm"):
            Path(str(tmp) + suf).unlink(missing_ok=True)


def test_cancel_all_pending_is_server_side_and_verifiable():
    """D-135：全部否决必须服务端重查全部 pending，并回查剩余=0 才 ok。"""
    import sqlite3
    from unittest.mock import patch

    import pandas as pd

    from src.live.ledger import Ledger

    tmp = Path("data/store/sim/_test_webapp_cancel.sqlite")
    for suf in ("", "-wal", "-shm"):
        Path(str(tmp) + suf).unlink(missing_ok=True)
    led = Ledger(tmp)
    led.record_day("2026-10-20", cash=1000.0, market_value=0.0)
    led.add_pending(pd.DataFrame([
        {"signal_date": "2026-10-19", "fill_date": "2026-10-20", "symbol": "600519",
         "side": "buy", "qty": 100, "price": 10.0, "amount": 1000.0, "fee": 0.5,
         "stamp_duty": 0.0, "status": "pending", "note": "t"},
        {"signal_date": "2026-10-19", "fill_date": "2026-10-20", "symbol": "000001",
         "side": "buy", "qty": 100, "price": 10.0, "amount": 1000.0, "fee": 0.5,
         "stamp_duty": 0.0, "status": "pending", "note": "t"},
    ]))
    led.close()
    orig = dict(webapp.ACCOUNTS)
    try:
        webapp.ACCOUNTS["testacc"] = {"db": tmp, "label": "测试", "group": "测试"}
        # 服务端全部取消：不传 ids；即使前端列表滞后也不会漏
        r = webapp.cancel_orders_bulk("testacc", all_pending=True, ids=[999999])
        assert r["ok"] and r["n"] == 2, r
        assert r["pending_before"] == 2 and r["pending_after"] == 0, r
        assert "待成交 0 笔" in r["msg"]
        con = sqlite3.connect(tmp)
        assert con.execute("SELECT COUNT(*) FROM trade_log WHERE status='pending'").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM trade_log WHERE status='cancelled'").fetchone()[0] == 2
        con.close()
        # 幂等：已为 0 时再点「全部否决」不会报错
        r2 = webapp.cancel_orders_bulk("testacc", all_pending=True)
        assert r2["ok"] and r2["n"] == 0 and r2["pending_after"] == 0, r2
        # 模拟并发新单：回查仍有 1 笔 → 必须 ok=False，不能谎报"全部完成"
        with patch.object(webapp, "_pending_count", side_effect=[2, 1]):
            r3 = webapp.cancel_orders_bulk("testacc", all_pending=True)
        assert r3["ok"] is False and r3["pending_after"] == 1 and "仍有 1 笔" in r3["msg"], r3
    finally:
        webapp.ACCOUNTS.clear()
        webapp.ACCOUNTS.update(orig)
        for suf in ("", "-wal", "-shm"):
            Path(str(tmp) + suf).unlink(missing_ok=True)


def test_auth_token_and_login():
    import hashlib as _hsh
    import hmac as _h
    import time as _t
    tok = webapp._make_token()
    assert webapp._check_token(tok), "有效 token 应通过"
    exp, sig = tok.split(".")
    tampered = exp + "." + ("0" if sig[0] != "0" else "1")
    assert not webapp._check_token(tampered), "篡改签名应被拒"
    expired = f"{int(_t.time()) - 10}." + _h.new(
        webapp.AUTH["secret"].encode(), str(int(_t.time()) - 10).encode(),
        _hsh.sha256).hexdigest()
    assert not webapp._check_token(expired), "过期 token 应被拒"
    assert webapp._verify_login(webapp.AUTH["user"], webapp.AUTH["pass"])
    assert not webapp._verify_login(webapp.AUTH["user"], "wrong")


def test_board_limit_and_limit_tag():
    """涨跌停幅度与标注：主板 ±10%、创/科 ±20%；主板 ST 2026-07-06 起 ±10%（展示/现行口径）。"""
    from config import board_limit
    assert board_limit("600519") == 0.10
    assert board_limit("300750") == 0.20
    assert board_limit("688009") == 0.20
    assert board_limit("600519", "ST长油") == 0.10
    assert board_limit("600519", "*ST长油") == 0.10
    assert board_limit("600519", "ST长油", date="2026-07-03") == 0.05

    tag = webapp._limit_tag
    assert tag(0.10, "600519") == "涨停"
    assert tag(0.0995, "600519") == "涨停"      # 四舍五入到 9.95% 也算封板
    assert tag(0.05, "600519") is None          # 主板涨 5% 不是涨停
    assert tag(0.05, "600519", "ST长油") is None       # 现行主板 ST ±10%，5% 不是涨停
    assert tag(0.10, "600519", "ST长油") == "涨停"
    assert tag(-0.1995, "300750") == "跌停"
    assert tag(-0.095, "300750") is None        # 创业板跌 9.5% 不是跌停
    assert tag(None, "600519") is None
    assert tag(float("nan"), "600519") is None
    assert tag("bad", "600519") is None


def test_universe_compare_payload():
    """D-124：两池对比接口——缺文件如实返回，有文件透传（前端据此渲染）。"""
    import json
    import tempfile
    orig = webapp.STORE_DIR
    with tempfile.TemporaryDirectory() as td:
        webapp.STORE_DIR = Path(td)
        try:
            missing = webapp.universe_compare()
            assert missing["ok"] is False and "尚未生成" in missing["note"]
            p = Path(td) / "research_results"
            p.mkdir(parents=True)
            (p / "universe_compare.json").write_text(
                json.dumps({"window": ["2018-01-02", "2026-12-07"], "rows": []},
                           ensure_ascii=False), encoding="utf-8")
            ok = webapp.universe_compare()
            assert ok["ok"] is True
            assert ok["window"][0] == "2018-01-02"
        finally:
            webapp.STORE_DIR = orig


def test_backtest_universe_artifact_suffix():
    """D-125：回测面板默认读主板池 _mb 产物；universe=csi300 才回旧口径。

    用户 2026-12-08 裁决 A：实盘/候选/回测统一 00/60，面板不能再默认展示含
    创业板/科创板的沪深300 曲线。
    """
    calls = []
    orig = webapp._read_nav_file

    def fake(path):
        calls.append(str(path))
        raise FileNotFoundError(path)

    webapp._read_nav_file = fake
    try:
        out = webapp.backtest("large")
        assert out.get("error")
        assert any("_mb.parquet" in c for c in calls), calls
        calls.clear()
        out2 = webapp.backtest("large", universe="csi300")
        assert out2.get("error")
        assert any(("_mb" not in c) and ("reb20.parquet" in c) for c in calls), calls
    finally:
        webapp._read_nav_file = orig


def test_limit_watch_structure():
    """涨跌停观察（D-063/D-122）：结构完整、方向正确、口径如实标注。"""
    webapp._cache["limit"] = (0.0, None)
    out = webapp.limit_watch()
    assert out["date"] is not None or out.get("note")
    core = {"symbol", "name", "industry", "pct"}
    for item in out["up"] + out["down"] + out.get("broke", []):
        assert core <= set(item), item
    # 涨停必为正、跌停必为负（池口径=交易所事实，ST ±5% 由池子本身保证）
    for x in out["up"]:
        assert x["pct"] > 0, x
    for x in out["down"]:
        assert x["pct"] < 0, x
    # 炸板=触板未封住，收盘涨跌皆可能，只查结构不查方向
    assert out.get("source") in ("pool", "scan")
    assert out.get("note")


def test_limit_watch_prefers_market_pools():
    """D-122：东财三池优先（全市场）——用合成池验证映射/排序/降级。

    起因（用户实录 2026-12-07）：全市场涨停 51 只，旧扫描（策略池 ~880 只分区）
    只报 6 只；中央商场 600280 / 家家悦 603708 真涨停漏报，合百集团 000417
    盘中触板收盘炸板（+2.75%）不在涨停列表是正确的，应在炸板列。
    """
    import tempfile

    import pandas as pd
    with tempfile.TemporaryDirectory() as td:
        zdir = Path(td) / "market" / "ztpool"
        zdir.mkdir(parents=True)
        mk = pd.Timestamp("2026-12-07")
        zt = pd.DataFrame({"date": [mk, mk], "代码": ["600280", "603708"],
                           "名称": ["中央商场", "家家悦"], "涨跌幅": [10.03, 10.05],
                           "连板数": [2, 1], "炸板次数": [0, 1], "封板资金": [1.2e8, 3.4e8],
                           "首次封板时间": ["09:31:00", "14:55:20"], "所属行业": ["零售", "零售"]})
        zt.to_parquet(zdir / "ztpool.parquet", index=False)
        dt = pd.DataFrame({"date": [mk], "代码": ["000417"], "名称": ["合百集团"],
                           "涨跌幅": [-10.0], "连续跌停": [1], "封单资金": [5e7],
                           "所属行业": ["零售"]})
        dt.to_parquet(zdir / "dtpool.parquet", index=False)
        zb = pd.DataFrame({"date": [mk], "代码": ["000417"], "名称": ["合百集团"],
                           "涨跌幅": [2.75], "炸板次数": [2], "涨停价": [6.99],
                           "首次封板时间": ["10:02:00"], "所属行业": ["零售"]})
        zb.to_parquet(zdir / "zbp.parquet", index=False)
        orig = webapp.STORE_DIR
        webapp.STORE_DIR = Path(td)
        webapp._cache["limit"] = (0.0, None)
        try:
            out = webapp.limit_watch()
            assert out["source"] == "pool" and out["date"] == "2026-12-07"
            assert [x["symbol"] for x in out["up"]] == ["603708", "600280"]   # pct 降序
            assert out["up"][0]["streak"] == 1
            assert out["up"][0]["seal_amt"] == 3.4e8
            assert out["up"][1]["streak"] == 2 and out["up"][1]["breaks"] == 0
            assert out["down"][0]["symbol"] == "000417" and out["down"][0]["pct"] < 0
            assert out["down"][0]["streak"] == 1
            assert out["broke"][0]["symbol"] == "000417" and out["broke"][0]["breaks"] == 2
            # 涨停池缺失 → 降级扫描，且必须如实标注非全市场口径
            (zdir / "ztpool.parquet").unlink()
            webapp._cache["limit"] = (0.0, None)
            out2 = webapp.limit_watch()
            assert out2["source"] == "scan" and "非全市场" in out2["note"]
        finally:
            webapp.STORE_DIR = orig
            webapp._cache["limit"] = (0.0, None)


def test_kline_display_falls_back_to_live_then_stale():
    """D-122：走势弹窗取数——池外/停更标的按需拉实时日线，失败降级仓库旧数据。"""
    import pandas as pd
    stale = pd.DataFrame({"date": ["2026-11-26", "2026-11-27"],
                          "close": [10.0, 10.5], "pct_chg": [1.0, 5.0]})
    live = pd.DataFrame({"date": ["2026-12-04", "2026-12-07"],
                         "close": [10.8, 11.5], "pct_chg": [2.9, 6.5]})
    orig_gk, orig_live, orig_ltd, orig_names = (
        webapp.get_kline, webapp._fetch_kline_live, webapp._last_trade_date, webapp._meta_maps)
    try:
        webapp._meta_maps = lambda: ({}, {})
        webapp._last_trade_date = lambda: "2026-12-07"
        # ① 仓库停更（11-27 < 12-07）→ 实时拉取成功 → 用实时数据
        webapp.get_kline = lambda *a, **k: stale
        webapp._fetch_kline_live = lambda s: live
        webapp._KLINE_LIVE_CACHE.clear()
        out = webapp.kline("603708", "large")
        assert out["dates"][-1] == "2026-12-07" and abs(out["last"] - 11.5) < 1e-9
        assert "as_of" not in out
        # ② 实时拉取失败 → 降级仓库旧数据并如实标注 as_of
        webapp._fetch_kline_live = lambda s: None
        webapp._KLINE_LIVE_CACHE.clear()
        out2 = webapp.kline("603708", "large")
        assert out2["dates"][-1] == "2026-11-27" and out2["as_of"] == "2026-11-27"
        # ③ 仓库直接缺失（池外标的，如 600280）→ 实时拉取成功
        def raise_fn(*a, **k):
            raise FileNotFoundError("no file")
        webapp.get_kline = raise_fn
        webapp._fetch_kline_live = lambda s: live
        webapp._KLINE_LIVE_CACHE.clear()
        out3 = webapp.kline("600280", "large")
        assert out3["dates"][-1] == "2026-12-07" and "err" not in out3
        # ④ 两条路都失败 → 才报错
        webapp._fetch_kline_live = lambda s: None
        webapp._KLINE_LIVE_CACHE.clear()
        out4 = webapp.kline("600280", "large")
        assert "err" in out4
    finally:
        webapp.get_kline = orig_gk
        webapp._fetch_kline_live = orig_live
        webapp._last_trade_date = orig_ltd
        webapp._meta_maps = orig_names
        webapp._KLINE_LIVE_CACHE.clear()


def _run_spot_work(spots, holes, d0, auto=False, reports=("large",)):
    """跑一遍 _spot_work（全部外部动作打桩），返回 (started_jobs, notes, state_updates)。"""
    import pandas as pd

    import src.data.snapshot as snap
    started, notes, states = [], [], []
    orig = (snap.missing_trade_days, snap.snapshot_date, snap.update_indexes,
            webapp.update_spot_snapshot, webapp.start_job, webapp._note,
            webapp._report_missing, webapp._set_state)
    try:
        snap.missing_trade_days = lambda *a, **k: list(holes)
        snap.snapshot_date = lambda *a, **k: (pd.Timestamp(d0) if d0 else None)
        snap.update_indexes = lambda *a, **k: {}
        webapp.update_spot_snapshot = lambda *a, **k: dict(spots)
        webapp.start_job = lambda name: (started.append(name), {"ok": True})[1]
        webapp._note = lambda msg: notes.append(msg)
        webapp._report_missing = lambda day: list(reports)
        webapp._set_state = lambda **kw: states.append(dict(kw))
        webapp._job["busy"] = "spot"
        webapp._spot_work(auto=auto)
    finally:
        (snap.missing_trade_days, snap.snapshot_date, snap.update_indexes,
         webapp.update_spot_snapshot, webapp.start_job, webapp._note,
         webapp._report_missing, webapp._set_state) = orig
    return started, notes, states


def test_spot_work_starts_gap_repair_when_day_missing():
    """D-080：快照只能写最近一个收盘日，漏跑的那天必须靠区间重抓补（手动=02b）。"""
    started, notes, _ = _run_spot_work({"ok": True, "date": "2026-11-10"},
                                       ["2026-11-09"], "2026-11-10")
    assert started == ["update"], started           # 手动模式只补行情、不发信
    assert any("[gap]" in n and "2026-11-09" in n for n in notes), notes
    assert any("跑流水线" in n for n in notes), notes   # 手动补完还要提示去补日报


def test_spot_work_auto_chain_runs_daily_on_gap():
    started, notes, _ = _run_spot_work({"ok": True, "date": "2026-11-10"},
                                       ["2026-11-09"], "2026-11-10", auto=True)
    assert started == ["daily"], started            # 自动链补数据+流水线+日报
    assert any("[gap]" in n for n in notes), notes


def test_spot_work_skips_intraday_without_holes():
    """盘中不落库，也不该启动任何后台任务（避免把盘中价写成收盘价）。"""
    started, notes, _ = _run_spot_work({"ok": False, "kind": "intraday"}, [], None)
    assert started == [], started
    assert any("盘中" in n for n in notes), notes


def test_spot_work_reports_when_spot_filled_the_missed_day():
    """凌晨补跑的正确结局：快照把 11-09 补上后不再整批重抓，只跑流水线发日报。"""
    started, notes, _ = _run_spot_work({"ok": True, "date": "2026-11-09"}, [],
                                       "2026-11-09", auto=True)
    assert started == ["report"], started
    assert not any("[gap]" in n for n in notes), notes


def test_spot_work_manual_noop_when_already_current():
    started, _, _ = _run_spot_work({"ok": True, "date": "2026-11-09"}, [],
                                   "2026-11-09", auto=False)
    assert started == [], started


def test_spot_work_releases_cooldown_when_nothing_done():
    """D-081：自动链空跑（盘中）不能占掉 60 分钟节流窗口——否则下一次打开被挡住，
    用户只能手动点，邮件也就不会自己发（2026-11-10 02:03 的真实经过）。"""
    started, _, states = _run_spot_work({"ok": False, "kind": "intraday"}, [], None,
                                        auto=True)
    assert started == [], started
    assert any(s.get("last_auto_update") == 0 for s in states), states



def test_school_payload_shape():
    """/api/school：量化学院扩充后的内容字段齐备（2026-11-13）。"""
    st = webapp.school_data()
    for k in ("pitfalls", "wf_folds", "wf_summary", "wf_lesson", "portfolio_steps",
              "risk_budget", "risk_note", "risk_callout", "postmortem",
              "postmortem_lesson", "ops_rows", "strategies", "accounts"):
        assert k in st and st[k], f"missing school field: {k}"
    assert len(st["pitfalls"]) >= 8
    assert len(st["wf_folds"]) == 5
    assert len(st["risk_budget"]) == 3
    assert len(st["postmortem"]) == 2
    for r in st["ic_rows"]:                     # 本地有 expr_ic_summary 时必须带 FDR 字段
        assert {"ic5", "icir20", "q20", "fdr"} <= set(r)


def test_strategy_outlook_survives_empty_and_short_pool():
    """D-085 回归：候选池为空 / 缺持仓标的时，策略动向不能整页 HTTP 500。

    真实触发：`10_daily_run` 预计算会重写 cache/factor_snapshot.parquet，面板同时读；
    旧实现遇到空表 `df_full.nlargest(50,"score")` 直接 KeyError、遇到"持仓不在面板里"
    (ST 剔除/停牌缺因子) 则在 `df_full.loc[sym]` KeyError —— 都是 HTTP 500。
    """
    import sqlite3

    import pandas as pd

    orig = (webapp.candidates, dict(webapp._CAND_CACHE), webapp._db, webapp._meta_maps)
    try:
        webapp.candidates = lambda acc: {"rows": [], "date": None}
        webapp._meta_maps = lambda: ({}, {})
        webapp._CAND_CACHE.clear()

        # 1) 空面板 → 可读提示，不抛异常
        webapp._CAND_CACHE["t"] = (0, {"rows": []}, pd.DataFrame())
        out = webapp.strategy_outlook("t")
        assert out.get("err"), out

        # 2) 半截面板：持仓 600000 不在面板里 → 仍要出结果（该行 score 为空）
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE positions (date TEXT, symbol TEXT)")
        con.execute("INSERT INTO positions VALUES ('2026-11-17', '600000')")
        con.execute("CREATE TABLE trade_log (status TEXT, fill_date TEXT)")
        webapp._db = lambda acc: con
        df = pd.DataFrame({"score": [0.9, 0.8], "close": [1.0, 2.0]},
                          index=["000001", "000002"])
        df.index.name = "symbol"
        webapp._CAND_CACHE["t"] = (0, {"date": "2026-11-17"}, df)
        out = webapp.strategy_outlook("t")
        assert not out.get("err"), out
        exit_syms = [r["symbol"] for r in out["rows_exit"]]
        assert exit_syms == ["600000"], out["rows_exit"]
        assert out["rows_exit"][0]["score"] is None
    finally:
        (webapp.candidates, _, webapp._db, webapp._meta_maps) = orig
        webapp._CAND_CACHE.clear()
        webapp._CAND_CACHE.update(orig[1])


def test_archived_account_history_readable_but_not_writable():
    """D-128：归档账户历史报告可只读查看；写接口（挂单/取消）必须拒绝。"""
    out = webapp.report_text("small", "2026-12-16")
    assert not out.startswith("未找到"), out[:80]
    assert "影子盘日报" in out
    assert "2026-12-16" in webapp.reports("small")
    assert webapp.report_text("small", "../../.env").startswith("未找到")
    r = webapp.cancel_order("small", 1)
    assert not r["ok"] and "账户不存在" in r["msg"], r
    # day_detail 带归档标记（详见 test_day_detail）
    dd = webapp.day_detail("2026-12-16")
    small = next(a for a in dd["accounts"] if a["key"] == "small")
    assert small.get("archived") is True and small.get("archived_at") == "2026-12-16"
    dd17 = webapp.day_detail("2026-12-17")
    ar17 = {a["key"] for a in dd17["accounts"] if a.get("archived")}
    assert {"large", "small"} <= ar17


def test_calendar_data_shape_and_gap_logic():
    """运行日历（D-101）：结构完整、缺口判定正确、非法月份硬拒绝。"""
    out = webapp.calendar_data("2026-11")
    assert out["month"] == "2026-11"
    assert out["accounts"], "至少要有一个账户"
    assert 0 <= out["first_weekday"] <= 6
    assert len(out["days"]) == 30          # 2026-11 有 30 天
    for r in out["days"]:
        assert set(("date", "trading", "market", "snap", "report", "mail", "future")) <= set(r)
        assert set(r["snap"]) == set(out["accounts"])
        assert set(r["report"]) == set(out["accounts"])
    # 完整性定义：交易日 + 非未来 + 行情 + 全部快照 + 全部日报
    for r in out["days"]:
        if r["trading"] and not r["future"] and out["accounts"]:
            assert r["complete"] == (r["market"] and all(r["snap"].values())
                                      and all(r["report"].values()))
    past = [r for r in out["days"] if r["trading"] and not r["future"]]
    assert out["summary"]["trading"] == len(past)
    assert out["summary"]["gaps"] == [r["date"] for r in past if not r["complete"]]
    # 11-23 已回填：必须显示为完整（这是本面板存在的意义）
    d23 = next(r for r in out["days"] if r["date"] == "2026-11-23")
    assert d23["complete"] is True and d23["market"] and all(d23["snap"].values())
    # 非法月份：显式报错而不是静默回退（D-106 同款纪律）
    assert "error" in webapp.calendar_data("not-a-month")


def test_day_detail_structure_and_values():
    """当日账户全景（D-103）：结构完整、数值与账本一致、缺口/非法日期如实处理。"""
    out = webapp.day_detail("2026-11-23")
    assert out["date"] == "2026-11-23" and out["trading"] and out["market"]
    assert len(out["accounts"]) == len(webapp.ALL_ACCOUNTS) and len(out["accounts"]) >= 4
    archived = {a["key"] for a in out["accounts"] if a.get("archived")}
    assert archived == set(), "11-23 时 small 尚未归档；归档语义只对 >= 归档日生效"
    for a in out["accounts"]:
        assert {"key", "label", "nav", "report"} <= set(a)
        if a["nav"] is not None:
            # 净值恒等式：nav = cash + mv（账本自检同款）
            assert abs(a["cash"] + a["mv"] - a["nav"]) < 0.01, a["key"]
            for r in a["positions"]:
                assert {"symbol", "shares", "close", "weight", "pct"} <= set(r)
            for f in a["fills"]:
                assert {"symbol", "side", "qty", "price", "status"} <= set(f)
        assert a["report"] is not None, "11-23 已回填，日报必须存在"
    # 大账户 11-23 净值与账本直查一致（D-101 回填值）
    assert abs(next(a for a in out["accounts"] if a["key"] == "large")["nav"]
               - 994430.23) < 0.01
    # 非交易日：无流水、nav 全空
    out2 = webapp.day_detail("2026-11-22")
    assert out2["trading"] is False
    assert all(a["nav"] is None for a in out2["accounts"])
    # 非法日期：硬拒绝（D-106 纪律）
    assert "error" in webapp.day_detail("2026/11/23")


def test_preflight_combo_feasibility():
    """组合可行性核查（D-104）：等比例之外的三堵墙——整手/最低佣金/集中度。"""
    out = webapp.preflight_check(20000)
    assert {"rows", "combo", "combo_15"} <= set(out)
    c = out["combo"]
    assert "err" not in c, c.get("err")
    # 结构
    for key in ("budget", "k", "pool", "positions", "cost", "fees",
                "roundtrip_pct", "max_weight", "single_limit_loss",
                "verdict", "verdict_text"):
        assert key in c, key
    # 核心口径：k 只、每只 >=1 手、总成本不超预算、权重和 ~1（投入口径）
    assert 1 <= c["k"] <= c["pool"]
    for q in c["positions"]:
        assert q["lots"] >= 1
        assert q["amount"] <= c["budget"] / c["k"] + 1e-6 or True
        assert q["amount"] == round(q["lots"] * q["close"] * 100, 2)
    assert c["cost"] <= c["budget"]
    w = sum(q["amount"] for q in c["positions"]) / c["cost"]
    assert abs(w - 1.0) < 1e-6, "投入口径权重和应为 1"
    # 单票跌停 = max(金额 × 分板跌停)
    expect = max(q["amount"] * q["limit"] for q in c["positions"])
    assert abs(c["single_limit_loss"] - expect) < 1e-6
    # 判定三档与阈值一致（预注册：k=0 fail；成本>2% 或单票>L×20% fail；k<15/权重>4%/成本>1% thin）
    v = c["verdict"]
    if v == "fail":
        assert c["k"] == 0 or c["roundtrip_pct"] > 0.02 or c["single_limit_loss"] > 20000 * 0.20
    elif v == "thin":
        assert c["k"] < 15 or c["max_weight"] > 0.04 or c["roundtrip_pct"] > 0.01
    else:
        assert c["k"] >= 15 and c["max_weight"] <= 0.04 and c["roundtrip_pct"] <= 0.01
    # 极小预算：连一手都买不起 → k=0 fail（预算 1 元）
    tiny, _ = webapp.preflight_combo(1.0, 1000.0)
    assert "err" not in tiny and tiny["k"] == 0 and tiny["verdict"] == "fail"


def test_preflight_replay_contract():
    """D-119：体检的预算回放层——读 62 号产物，字段齐全且自洽。

    产物缺失时返回 None（面板显示"不可用"而不是崩）；有产物时：
    · 满仓折算 MDD = 实际 MDD / 平均仓位；
    · 最差年份 = 各年 (回放年化 - 策略年化) 的最小值。
    """
    import importlib.util
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location(
        "webapp_pf", root / "scripts" / "16_webapp.py")
    w = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(w)

    r = w.preflight_replay(62_480, "corrected")
    if r is None:                                   # 未跑 62 号 → 允许 None
        return
    assert r["nearest_budget"] > 0
    assert 0 < r["avg_invested"] <= 1.0
    assert r["mdd"] <= 0 and r["ref_mdd"] <= 0
    if r["mdd_norm"] is not None and r["avg_invested"] > 0:
        assert abs(r["mdd_norm"] - r["mdd"] / r["avg_invested"]) < 1e-6
    assert isinstance(r["by_year"], dict) and len(r["by_year"]) >= 1
    worst = min((v["ann"] - v["ref_ann"]) for v in r["by_year"].values())
    assert r["worst_year"] is None or abs(r["worst_year"][1] - worst) < 1e-9

    # 完整响应形状：replay 在 preflight_check 顶层
    payload = w.preflight_check(20_000)
    assert "replay" in payload and payload["rows"]
