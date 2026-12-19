"""
QuantDex 本地可视化控制台（Python 标准库，零依赖）。

启动：python scripts/16_webapp.py
打开：http://127.0.0.1:8765

功能（MVP）：
  - 总览：大/小账户净值、现金、持仓数、待成交、涨跌家数
  - 持仓：代码/股数/现价/涨跌幅/当日盈亏/权重
  - 待成交订单：查看 + 取消（半自动调仓：人工可干预）
  - 手工下单：填代码/方向/数量，生成 pending 订单（T+1 开盘撮合）
  - 市场状态：沪深300 均线/回撤/宽度（红黄绿灯）
  - 日报：按日期查看
  - 运行：更新行情 / 跑流水线（后台，日志可看）
"""
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import sys
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import _bootstrap  # noqa: F401
import pandas as pd

from config import (
    FEE_RATE,
    MIN_FEE,
    PANEL_START,
    SLIP_RATE,
    STAMP_RATE,
    STORE_DIR,
    TRANSFER_RATE,
    board_limit,
)
from src.data.market import get_kline
from src.data.snapshot import freshness as data_freshness
from src.data.snapshot import update_spot_snapshot
from src.data.storage import ParquetStore
from src.strategies.multi_factor import rebalance_dates

ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIST = ROOT / "frontend" / "dist"      # Vue3 构建产物（存在则替代内嵌旧页面）
_MIME = {
    ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml",
    ".png": "image/png", ".jpg": "image/jpeg", ".ico": "image/x-icon",
    ".woff": "font/woff", ".woff2": "font/woff2", ".map": "application/json",
}


def _serve_static(rel: str):
    """安全地返回 frontend/dist 下的静态文件；不存在返回 None（回退旧页面）。

    深检修复（2026-11-22）：旧的 `startswith(str(base))` 是前缀匹配，兄弟目录
    （如 frontend/dist2/...，可经 ../dist2 相对路径到达）会通过检查；改用
    Path.is_relative_to 做真正的路径包含判定。
    """
    base = FRONTEND_DIST.resolve()
    p = (base / rel.lstrip("/")).resolve()
    if not p.is_relative_to(base) or not p.is_file():
        return None
    ctype = _MIME.get(p.suffix.lower(), "application/octet-stream")
    return p.read_bytes(), ctype
from src.strategies.registry import STRATEGIES, all_accounts, default_account

# 账户定义唯一来源 = src/strategies/registry.py（D-039），本文件不再硬编码
# D-128：ACCOUNTS = 当前启用（写/日常）；ALL_ACCOUNTS = 含归档（只读历史/审计）。
ALL_ACCOUNTS = {k: {"db": STORE_DIR / "sim" / c["ledger"], "label": c["label"],
                    "suffix": c["backtest_suffix"], "group": c["group"],
                    "ledger": c["ledger"], "reports": c["reports"],
                    "enabled": bool(c.get("enabled")),
                    "archived_at": c.get("archived_at")}
                for k, c in STRATEGIES.items()}
ACCOUNTS = {k: v for k, v in ALL_ACCOUNTS.items() if v["enabled"]}
LOG = STORE_DIR / "logs" / "webapp_run.log"
AUDIT = STORE_DIR / "logs" / "webapp_audit.log"
START_LOG = STORE_DIR / "logs" / "webapp_starts.jsonl"   # 每次打开一行（时间戳/动作），D-045
STATE_FILE = STORE_DIR / "logs" / "webapp_state.json"    # 上一次自动更新/补日报的时间，做节流
AUTH_FILE = STORE_DIR / "webauth.json"      # D-037：控制台凭证（明文，等同 .env 待遇，勿入库）
SESSION_TTL = 7 * 24 * 3600
HOST, PORT = "127.0.0.1", 8765
# 重复启动节流（D-045）：一天开好几次服务，不应该把 949 只全量更新跑好几遍。
# 只节流"自动链"，手动点「更新行情」「跑流水线」永远放行；日志里会写明跳过的原因。
AUTO_UPDATE_COOLDOWN = 60 * 60          # 自动更新：两次之间至少 60 分钟
AUTO_REPORT_COOLDOWN = 20 * 60          # 自动补日报/邮件：失败重试间隔 20 分钟
LOG_MAX_BYTES = 2 * 1024 * 1024         # 运行日志超过 2MB 启动时轮转一份（只留 1 份 .1）
# R3-18 同源白名单：仍按 netloc 精确比对（防 http://127.0.0.1:8765.evil.com 前缀绕过），
# 但 localhost 与 127.0.0.1 是同一台机器——只认二者，用 localhost 打开时 POST 不再 403。
ALLOWED_ORIGINS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}


def _auth_store() -> dict:
    """首次运行自动生成账号/密码（打印到控制台）；改密码=直接编辑该文件。"""
    if AUTH_FILE.exists():
        return json.loads(AUTH_FILE.read_text(encoding="utf-8"))
    pw = "".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(10))
    st = {"user": "quantdex", "pass": pw, "secret": secrets.token_hex(32)}
    AUTH_FILE.parent.mkdir(parents=True, exist_ok=True)
    AUTH_FILE.write_text(json.dumps(st, indent=2), encoding="utf-8")
    print("")
    print(f"[auth] 控制台首次初始化  账号: {st['user']}  密码: {pw}")
    print(f"[auth] 凭证文件: {AUTH_FILE}（改密码=编辑该文件后重启）", flush=True)
    return st


AUTH = _auth_store()
_LOGIN_FAILS = {"n": 0}     # 连续登录失败计数（成功清零；≥5 次起递增延时，见 do_POST）


def _verify_login(user: str, pw: str) -> bool:
    return hmac.compare_digest(str(user), AUTH["user"]) and         hmac.compare_digest(str(pw), AUTH["pass"])


def _make_token() -> str:
    exp = int(time.time()) + SESSION_TTL
    sig = hmac.new(AUTH["secret"].encode(), str(exp).encode(),
                   hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def _check_token(tok: str) -> bool:
    try:
        exp, sig = tok.split(".", 1)
        good = hmac.new(AUTH["secret"].encode(), exp.encode(),
                        hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, good) and int(exp) > time.time()
    except Exception:  # noqa: BLE001
        return False
_store = ParquetStore()
_cache = {"regime": (0.0, None), "limit": (0.0, None)}
# busy：非子进程阶段的占用（快照更新线程），让 UI 能看到"正在跑"并阻止重复点击
_job = {"proc": None, "name": None, "busy": None}
_job_lock = threading.Lock()
_instance_lock = None      # 单实例锁句柄（保持打开=持锁）


def _db(acc):
    c = ACCOUNTS.get(acc)      # 未知账户名 → None（各处理器返回"账户不存在"）；
    if c is None:              # 旧实现直接 ACCOUNTS[acc] 抛 KeyError → 500（冒烟测试抓出）
        return None
    p = c["db"]
    if not p.exists():
        return None
    return sqlite3.connect(p)


def _tail(df, n=1):
    return df.tail(n)


# ---------------------------------------------------------------- 启动日志与节流（D-045）
def _state() -> dict:
    """自动更新节流状态（小 JSON；读坏了当空，不影响服务）。"""
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _set_state(**kw) -> None:
    st = _state()
    st.update(kw)
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _note(msg: str) -> None:
    """往运行日志写一行带时间戳的说明（控制台「后台任务」面板可见）。"""
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as f:
            f.write(f"\n[{time.strftime('%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:  # noqa: BLE001
        pass


def _log_500(path: str, exc: Exception) -> None:
    """把 HTTP 500 的请求路径与完整 traceback 写进运行日志（D-085）。

    此前 handler 把异常吞成 {"err": str(e)} 返回，前端 `api.js` 只显示
    "HTTP 500"，服务端一个字都没留——2026-11-17 策略动向 500 事后完全无法定位。
    """
    import traceback
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as f:
            f.write(f"\n[{time.strftime('%m-%d %H:%M:%S')}] [http500] {path}\n")
            f.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
    except Exception:  # noqa: BLE001
        pass


def _log_start(**rec) -> None:
    """每次打开服务记一行（只追加、可追溯；一行约 100~200 字节，一年几十 KB）。"""
    rec = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), **rec}
    try:
        START_LOG.parent.mkdir(parents=True, exist_ok=True)
        with START_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _report_missing(day: str | None) -> list:
    """当日（最近收盘交易日）还缺哪些账户的日报 —— 缺=邮件还没发。"""
    if not day:
        return []
    return [k for k in ACCOUNTS
            if not (STORE_DIR / "reports" / k / f"{day}.md").exists()]


def _rotate_log() -> None:
    """运行日志按大小轮转（只留 1 份 .1）：连跑几个月也不会无限长。"""
    try:
        if LOG.exists() and LOG.stat().st_size > LOG_MAX_BYTES:
            bak = LOG.with_name(LOG.name + ".1")
            bak.unlink(missing_ok=True)
            LOG.replace(bak)
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------- 名称 / 行业 / 涨跌停
_META_CACHE = {"key": None, "names": {}, "industries": {}}


def _meta_maps():
    """symbol -> 名称 / 申万一级行业（meta 里现成，按文件 mtime 缓存，改文件自动重载）。"""
    try:
        p1 = STORE_DIR / "meta" / "bs_securities.parquet"   # 全量证券（含退市）→ 名称
        p2 = STORE_DIR / "meta" / "industry_sw.parquet"     # 申万一级 → 行业
        key = tuple(int(p.stat().st_mtime) if p.exists() else 0 for p in (p1, p2))
        if _META_CACHE["key"] == key and _META_CACHE["names"]:
            return _META_CACHE["names"], _META_CACHE["industries"]
        names, inds = {}, {}
        if p1.exists():
            df = pd.read_parquet(p1, columns=["symbol", "name"])
            names = dict(zip(df["symbol"].astype(str), df["name"].astype(str), strict=False))
        if p2.exists():
            df = pd.read_parquet(p2, columns=["symbol", "industry"])
            inds = dict(zip(df["symbol"].astype(str), df["industry"].astype(str), strict=False))
        _META_CACHE.update(key=key, names=names, industries=inds)
        return names, inds
    except Exception:  # noqa: BLE001
        return {}, {}


def _limit_tag(pct, symbol, name=None):
    """当日是否触及涨跌停（pct 为**小数**口径，与撮合同源：ST ±5%、创/科 ±20%、主板 ±10%）。"""
    if pct is None:
        return None
    try:
        p = float(pct)
    except (TypeError, ValueError):
        return None
    if p != p:  # NaN
        return None
    lim = board_limit(symbol, name)
    if p >= lim - 1e-3:
        return "涨停"
    if p <= -lim + 1e-3:
        return "跌停"
    return None


def _with_names(records: list) -> list:
    """给 trade_log 这类行补中文名称（就地写 name 字段，前端直接显示）。"""
    names, _ = _meta_maps()
    for r in records:
        r["name"] = names.get(str(r.get("symbol")), "")
    return records


def overview(acc):
    conn = _db(acc)
    if conn is None:
        return {"account": acc, "empty": True}
    try:
        snap = pd.read_sql_query("SELECT * FROM account_snapshot ORDER BY date", conn)
        pend = pd.read_sql_query("SELECT * FROM trade_log WHERE status='pending'", conn)
        pos = pd.read_sql_query("SELECT * FROM positions WHERE date=(SELECT MAX(date) FROM positions)", conn)
        last_date = str(snap["date"].iloc[-1]) if len(snap) else None
        prior = snap[pd.to_datetime(snap["date"]) < pd.Timestamp(last_date)] if last_date else snap
        out = {"account": acc, "label": ACCOUNTS[acc]["label"], "empty": False,
               "date": last_date,
               "nav": float(snap["total_nav"].iloc[-1]) if len(snap) else None,
               "cash": float(snap["cash"].iloc[-1]) if len(snap) else None,
               "mv": float(snap["market_value"].iloc[-1]) if len(snap) else None,
               "prev_nav": float(prior["total_nav"].iloc[-1]) if len(prior) else None,
               "base_nav": float(snap["total_nav"].iloc[0]) if len(snap) else None,
               "positions": int(len(pos)), "pending": int(len(pend))}
        out["day_pnl"] = (out["nav"] - out["prev_nav"]) if out["prev_nav"] else 0.0
        out["cum_ret"] = (out["nav"] / out["base_nav"] - 1.0) if out["base_nav"] else 0.0
        # D-043：累计交易代价常驻账户卡（让每次看账户都能感到费用）
        try:
            agg = pd.read_sql_query(
                "SELECT COUNT(*) n, COALESCE(SUM(amount),0) amt, "
                "COALESCE(SUM(fee),0) commission, COALESCE(SUM(stamp_duty),0) stamp "
                "FROM trade_log WHERE status='filled'", _db(acc))
            if agg["n"].iloc[0]:
                amt = float(agg["amt"].iloc[0])
                slip = amt * 0.0005
                commission = float(agg["commission"].iloc[0])
                stamp = float(agg["stamp"].iloc[0])
                out["fee"] = {"n": int(agg["n"].iloc[0]), "turnover": amt,
                              "commission": commission, "stamp": stamp, "slip": slip,
                              "total": commission + stamp + slip}
        except Exception as e:  # noqa: BLE001
            print(f"[overview] 费用汇总失败: {e}", flush=True)
        # D-127：总览也带当日换手日标记——不然默认页只有等到 19:00 后 pending
        # 订单出现才看得到审批入口，盘中/盘前完全没有"今天要调仓"的提醒。
        try:
            lf = pd.read_sql_query(
                "SELECT MAX(fill_date) d FROM trade_log WHERE status='filled'", conn)
            last_fill = str(lf["d"].iloc[0]) if len(lf) and lf["d"].iloc[0] else None
            cal = pd.to_datetime(pd.read_parquet(
                STORE_DIR / "meta" / "trade_calendar.parquet", columns=["date"])["date"])
            timing = _rebalance_timing(cal, pd.Timestamp.now().normalize(),
                                       last_fill=last_fill, rebalance=20)
            out["rebalance"] = {
                "rebalance_today": bool(timing["rebalance_today"]),
                "sched_today": bool(timing["sched_today"]),
                "next_sched": (str(timing["next_sched"].date())
                               if timing["next_sched"] is not None else None),
                "next_rebalance": (str(timing["next_rebalance"].date())
                                   if timing["next_rebalance"] is not None else None),
                "days_to_sched": timing["days_to_sched"],
                "days_to_rebalance": timing["days_to_rebalance"],
                "pending": int(len(pend)),
            }
        except Exception as e:  # noqa: BLE001  日历/账本异常不拖垮总览
            out["rebalance"] = None
            print(f"[overview] 调仓日程计算失败: {e}", flush=True)
        return out
    finally:
        conn.close()


def positions(acc):
    conn = _db(acc)
    if conn is None:
        return []
    try:
        last = pd.read_sql_query("SELECT MAX(date) d FROM positions", conn)["d"].iloc[0]
        pos = pd.read_sql_query("SELECT * FROM positions WHERE date=?", conn, params=(last,))
    finally:
        conn.close()
    names, inds = _meta_maps()
    rows = []
    for r in pos.itertuples(index=False):
        sym = str(r.symbol)
        prev, pct_chg = None, None
        try:
            k = get_kline(sym, adjust="qfq", store=_store)
            k = k[pd.to_datetime(k["date"]) <= pd.Timestamp(last)]
            if len(k) >= 2:
                prev = float(k["close"].iloc[-2])
            if len(k) and "pct_chg" in k.columns:
                # 仓库里的 pct_chg 是百分数（-1.39 表示 -1.39%），这里统一换成分数口径
                pct_chg = float(k["pct_chg"].iloc[-1]) / 100.0
        except Exception:  # noqa: BLE001
            pass
        px = float(r.close)
        chg = (px / prev - 1) if prev else None
        pnl = (px - prev) * float(r.shares) if prev else 0.0
        rows.append({"symbol": sym, "name": names.get(sym, ""),
                     "industry": inds.get(sym, ""), "shares": float(r.shares),
                     "close": px, "pct": chg, "pnl": pnl,
                     "weight": float(r.weight), "limit": _limit_tag(pct_chg, sym, names.get(sym))})
    return rows


def nav_history(acc):
    """净值历史（快照全表）：date/total_nav/cash/benchmark_nav，供前端画净值曲线。"""
    conn = _db(acc)
    if conn is None:
        return {"rows": []}
    try:
        df = pd.read_sql_query(
            "SELECT date, total_nav, cash, benchmark_nav FROM account_snapshot ORDER BY date",
            conn)
        return {"rows": df.to_dict("records")}
    finally:
        conn.close()


def trades(acc, limit=30):
    """最近成交/订单记录（含 pending/filled/rejected/cancelled），供前端订单面板。"""
    conn = _db(acc)
    if conn is None:
        return {"rows": []}
    try:
        df = pd.read_sql_query(
            "SELECT fill_date, symbol, side, qty, price, status FROM trade_log "
            "ORDER BY id DESC LIMIT ?", conn, params=(int(limit),))
        return {"rows": _with_names(df.to_dict("records"))}
    finally:
        conn.close()


def rebalance_diff(acc):
    """调仓审批视图：待成交订单 -> 当前权重 vs 调整后权重 对比。

    目标权重按订单参考价（信号日收盘）近似：市值 = 持仓股数×最新收盘 ± 订单金额。
    """
    conn = _db(acc)
    if conn is None:
        return {"rows": [], "nav": None}
    try:
        pend = pd.read_sql_query(
            "SELECT id, symbol, side, qty, price, amount, fill_date FROM trade_log "
            "WHERE status='pending' ORDER BY symbol", conn)
        last_pos = pd.read_sql_query(
            "SELECT symbol, shares, close FROM positions "
            "WHERE date=(SELECT MAX(date) FROM positions)", conn)
        snap = pd.read_sql_query(
            "SELECT total_nav FROM account_snapshot ORDER BY date DESC LIMIT 1", conn)
    finally:
        conn.close()
    nav = float(snap["total_nav"].iloc[0]) if len(snap) else None
    if pend.empty or not nav:
        return {"rows": [], "nav": nav}
    mv = {str(r.symbol): float(r.shares) * float(r.close)
          for r in last_pos.itertuples(index=False)}
    names, _inds = _meta_maps()
    rows = []
    for o in pend.itertuples(index=False):
        sym = str(o.symbol)
        cur_mv = mv.get(sym, 0.0)
        delta = float(o.amount) if o.side == "buy" else -float(o.amount)
        tgt_mv = max(cur_mv + delta, 0.0)
        rows.append({
            "id": int(o.id), "symbol": sym, "name": names.get(sym, ""), "side": o.side,
            "qty": float(o.qty), "price": float(o.price), "fill_date": o.fill_date,
            "cur_weight": cur_mv / nav,
            "tgt_weight": tgt_mv / nav,
            "delta_weight": (tgt_mv - cur_mv) / nav,
        })
    return {"rows": rows, "nav": nav}


def school_data():
    """量化学院动态数据（D-044：内容数据在 src/analysis/school_content，统计实时算）。"""
    from src.analysis import expr_factors as EF
    from src.analysis.factors import FACTOR_NAMES
    from src.analysis.school_content import (
        ATTRIBUTION_LESSON,
        ATTRIBUTION_METHOD,
        ATTRIBUTION_NOTE,
        OPS_TABLE,
        PITFALLS,
        PORTFOLIO_STEPS,
        POSTMORTEM,
        POSTMORTEM_LESSON,
        RISK_BUDGET,
        RISK_CALLOUT,
        RISK_NOTE,
        STATUS_STYLE,
        STRATEGY_MAP,
        WF_FOLDS,
        WF_LESSON,
        WF_SUMMARY,
    )
    st = {"n_factors": len(FACTOR_NAMES) + len(EF.EXPR_FACTORS) + 1,
          "n_expr": len(EF.EXPR_FACTORS)}
    try:
        reg = pd.read_parquet(STORE_DIR / "registry.parquet")
        g = reg.groupby("dataset").agg(n=("name", "count"))
        st["daily_syms"] = int(g.loc["daily", "n"]) if "daily" in g.index else 0
        st["total_rows"] = f"{int(reg['rows'].sum()) / 1e4:.0f} 万"
        st["datasets"] = int(len(reg))
    except Exception:  # noqa: BLE001
        st.update({"daily_syms": 0, "total_rows": "-", "datasets": 0})
    exp_dir = STORE_DIR / "experiments"
    st["experiments"] = len(list(exp_dir.glob("*.json"))) if exp_dir.exists() else 0
    ic = []
    pth = STORE_DIR / "factor_results" / "expr_ic_summary.parquet"
    if pth.exists():
        df = pd.read_parquet(pth)
        has_q = "q20" in df.columns          # 旧档可能没有 FDR q 值列
        for _, r in df.head(18).iterrows():
            q = float(r["q20"]) if has_q and pd.notna(r.get("q20")) else None
            ic.append({"factor": r["factor"], "family": r["family"],
                       "ic20": round(float(r["ic20"]), 4),
                       "t20": round(float(r["t20"]), 2),
                       "sig": bool(abs(r["t20"]) > 2),
                       "ic5": round(float(r["ic5"]), 4) if "ic5" in df.columns else None,
                       "icir20": round(float(r["icir20"]), 2) if "icir20" in df.columns else None,
                       "q20": round(q, 3) if q is not None else None,
                       "fdr": bool(q is not None and q <= 0.1),
                       "coverage": round(float(r["coverage"]), 2),
                       "desc": EF.EXPR_FACTORS.get(r["factor"], {}).get("desc", "")})
    st["ic_rows"] = ic
    st["ops_rows"] = [{"op": o, "desc": d, "eg": e} for o, d, e in OPS_TABLE]
    st["pitfalls"] = [{"title": t, "desc": d} for t, d in PITFALLS]
    st["wf_folds"] = [{"year": y, "params": p, "train_ir": ti, "oos_ir": oi}
                      for y, p, ti, oi in WF_FOLDS]
    st["wf_summary"] = WF_SUMMARY
    st["wf_lesson"] = WF_LESSON
    st["portfolio_steps"] = [{"step": s, "desc": d, "where": w} for s, d, w in PORTFOLIO_STEPS]
    st["risk_budget"] = RISK_BUDGET
    st["risk_note"] = RISK_NOTE
    st["risk_callout"] = RISK_CALLOUT
    st["postmortem"] = POSTMORTEM
    st["postmortem_lesson"] = POSTMORTEM_LESSON
    # 归因（D-098/099 四周归因实测数据）
    st["attr_method"] = [{"name": n, "desc": d, "lesson": ls} for n, d, ls in ATTRIBUTION_METHOD]
    st["attr_lesson"] = ATTRIBUTION_LESSON
    st["attr_note"] = ATTRIBUTION_NOTE
    try:
        base = STORE_DIR / "research_results"
        w = json.load(open(base / "attribution_4w.json", encoding="utf-8"))
        ab = json.load(open(base / "attribution_alpha_beta.json", encoding="utf-8"))
        rows = []
        for acc in STRATEGIES:
            v = w.get(acc, {})
            a = ab.get(acc, {})
            rows.append({"acc": acc,
                         "ret": f"{v.get('live_ret', 0):+.2%}",
                         "bench": f"{v.get('bench_ret', 0):+.2%}",
                         "excess": f"{v.get('excess', 0):+.2%}",
                         "beta": f"{a.get('beta', '—')}",
                         "alpha_ann": (f"{a['alpha_ann']:+.1%}" if a.get("alpha_ann") is not None else "—"),
                         "t": f"{a.get('t_alpha', '—')}"})
        st["attr_rows"] = rows
        starts = [v.get("first") for v in w.values() if v.get("first")]
        ends = [v.get("last") for v in w.values() if v.get("last")]
        st["attr_window"] = f"{min(starts) if starts else ''} ~ {max(ends) if ends else ''}"
    except Exception as e:  # noqa: BLE001
        st["attr_rows"] = []
        st["attr_window"] = f"归因数据缺失：{e}"
    st["strategies"] = [{**sm, "style": STATUS_STYLE[sm["status"]][0]}
                        for sm in STRATEGY_MAP]
    accounts = []
    for k, c in ACCOUNTS.items():
        conn = _db(k)
        nav = None
        if conn is not None:
            try:
                sn = pd.read_sql_query(
                    "SELECT total_nav FROM account_snapshot ORDER BY date DESC LIMIT 1",
                    conn)
                nav = float(sn["total_nav"].iloc[0]) if len(sn) else None
            finally:
                conn.close()
        accounts.append({"key": k, "label": c["label"], "nav": nav})
    st["accounts"] = accounts
    return st


def fees(acc):
    """费用统计（影子盘真实账本，仅已成交订单）。

    fee 列 = 佣金(含最低5元) + 过户费（pipeline._trade_fee 合并记录）；
    印花税单独一列；滑点不入库，按成交额 × 0.0005 估算（与撮合口径一致）。
    """
    conn = _db(acc)
    if conn is None:
        return {"summary": None, "recent": []}
    try:
        df = pd.read_sql_query(
            "SELECT fill_date, symbol, side, qty, price, amount, fee, stamp_duty "
            "FROM trade_log WHERE status='filled' ORDER BY id", conn)
    finally:
        conn.close()
    if df.empty:
        return {"summary": None, "recent": []}
    slip = float(df["amount"].sum()) * 0.0005
    summary = {
        "n_filled": int(len(df)),
        "turnover": float(df["amount"].sum()),
        "commission": float(df["fee"].sum()),
        "stamp": float(df["stamp_duty"].sum()),
        "slip_est": slip,
        "total": float(df["fee"].sum()) + float(df["stamp_duty"].sum()) + slip,
        "first_date": str(df["fill_date"].iloc[0]),
        "last_date": str(df["fill_date"].iloc[-1]),
    }
    recent = df.tail(10).iloc[::-1].to_dict("records")
    return {"summary": summary, "recent": recent}


_CAND_CACHE = {}          # acc -> (时间戳, 候选结果, 全池 DataFrame)；切账户不用重算全池
_CAND_LOCKS = {}          # acc -> Lock：同账户并发请求只算一次（D-090）


def _account_strategy(acc):
    """账户 → 策略口径（唯一来源：registry）。换账户时因子面板/候选池都跟着变。"""
    try:
        cfg = all_accounts().get(str(acc), {})
        key = str(cfg.get("strategy") or "corrected")
        label = str(cfg.get("label") or acc)
    except Exception:  # noqa: BLE001
        key, label = "corrected", str(acc)
    if key == "dividend":
        mech = "全量重排：每期按分数重选前 N 只，等权配置"
    elif key == "topkdrop":
        mech = "少换：每期只换出分数最低的 5 只，其余不动（换手上界）"
    else:
        mech = "全量重排：每期按分数重选前 N 只，等权配置"
    return {"key": key, "label": label, "mechanism": mech}


PREFLIGHT_STRATEGIES = [
    # D-118 新档（2026-11-27，口径修正后重跑）：MDD = 05 号全样本（Top50/20，实盘参数），
    # WF = 06 号样本外。三项口径修正同时生效：① ST 剔除改**按日**状态（旧口径按今日
    # 名单回溯历史 = 前视，corrected 高估 5.0pp / topk 高估 3.5pp）；② 印花税/过户费按
    # 成交日法定费率；③ 基准改全收益近似（+2%/年股息）。
    # ⚠️ 已知结构问题（体检 v4 待改，见 DECISIONS D-118 §待办）：MDD 取实盘参数
    # （Top50/20）、WF 年化取 WF 选出的参数（多为 Top20/60），两者不同源；且 WF 是
    # 逐折拼接（每折年初强制建仓），同参数连续运行 lower（corrected 实测 9.6% vs 10.3%）。
    {"key": "corrected", "name": "现行版（低换手+低波+反转）", "mdd": 0.3186,
     "wf_ann": 0.1028, "wf_note": "11-27 新档（按日 ST + 法定费率 + 全收益基准）"},
    {"key": "dividend", "name": "红利版（+股息率）", "mdd": 0.2922,
     "wf_ann": 0.1228, "wf_note": "11-27 新档"},
    {"key": "topkdrop", "name": "topk（换手机制优化）", "mdd": 0.2784,
     "wf_ann": 0.1156, "wf_note": "11-27 新档（参数稳定性 4/8 仍弱）"},
]


def preflight_combo(budget: float, l_amount: float, acc: str | None = None) -> dict:
    """组合可行性核查（D-104）：等比例公式看不见的三堵墙。

    等比例估算（可投入 = L÷|MDD|）隐含两个假设：等权 50 只分散可实现、
    交易无摩擦。小预算下两个都不成立：整手约束决定真实持仓数，最低佣金 5 元
    决定真实成本率，集中度决定单票跌停的真实冲击。本函数按**当前候选池**
    （分数序前 15，非按便宜挑）逐项算出实组合：
      k* = 最大的 k，使分数序前 k 只全部能在等权预算 B/k 内买到 ≥1 手；
      手数 = floor((B/k*)/一手价)；成本含最低佣金/印花/过户/滑点；
      压力 = 单票跌停（元）与全组合跌停（元），对照 L 与理想 50 只设计。
    """
    acc = acc or default_account()
    from config import board_limit
    try:
        cand = candidates(acc)
        pool = cand.get("rows") or []
    except Exception as e:  # noqa: BLE001
        return {"err": f"候选池不可用: {e}"}, 0
    B_ = max(float(budget or 0), 0.0)
    L_ = max(float(l_amount or 0), 0.0)
    LOT = 100
    one_lot = []
    for r in pool:
        c = float(r.get("close") or 0)
        lc = float(r.get("lot_cost") or 0)
        one_lot.append(lc if lc > 0 else c * LOT)
    k = 0
    for kk in range(len(pool), 0, -1):
        p = B_ / kk if kk else 0
        if p > 0 and all(ol <= p for ol in one_lot[:kk]):
            k = kk
            break
    positions = []
    cost = fees = 0.0
    if k:
        p = B_ / k
        for r, ol in zip(pool[:k], one_lot[:k], strict=False):
            lots = max(1, int(p / ol))
            amt = lots * ol
            cost += amt
            positions.append({"rank": r.get("rank"), "symbol": r["symbol"],
                                "name": r.get("name"), "close": float(r["close"]),
                                "lots": lots, "amount": round(amt, 2),
                                "limit": board_limit(str(r["symbol"]))})
        # 单轮全成本（建仓买入 + 清仓卖出）：最低佣金 5 元/笔 + 印花(卖) + 过户 + 滑点
        comm = sum(max(a * 2.5e-4, 5.0) for a in (q["amount"] for q in positions)) * 2
        stamp = cost * 5e-4
        trans = cost * 1e-5 * 2
        slip = cost * 5e-4 * 2
        fees = comm + stamp + trans + slip
    invested_w = [(q["amount"] / cost if cost else 0) for q in positions]
    max_w = max(invested_w) if invested_w else 0.0
    single = max((q["amount"] * (q["limit"] or 0.10) for q in positions), default=0.0)
    all_limit = sum(q["amount"] * (q["limit"] or 0.10) for q in positions)
    ideal_single = B_ / 50 * 0.10                      # 理想 50 只等权的单票跌停冲击
    rt_pct = fees / B_ if B_ else 0.0
    # 判定（预注册阈值）：k=0 不可行；成本>2% 或单票跌停>L×20% 红牌；
    # 分散不足（k<15 或 权重>设计 2 倍=4%）或成本>1% 橙牌
    if k == 0:
        verdict, text = "fail", "预算连第一只候选的一手都买不起——不可行"
    elif rt_pct > 0.02 or (L_ > 0 and single > L_ * 0.20):
        verdict, text = ("fail",
                         f"单轮全成本 {rt_pct:.2%} / 单票跌停 {single:,.0f} 元"
                         f"（L 的 {single / L_:.0%}）——摩擦或集中度刺穿红线")
    elif k < 15 or max_w > 0.04 or rt_pct > 0.01:
        verdict, text = ("thin",
                         f"分散不足：{k} 只 / 最大权重 {max_w:.1%}"
                         f"（设计 2%）/ 成本 {rt_pct:.2%}——MDD 口径低估真实风险")
    else:
        verdict, text = "ok", f"{k} 只 · 最大权重 {max_w:.1%} · 成本 {rt_pct:.2%}——可行"
    b_min = round(max(one_lot[:10]) * 10 * 1.03) if len(one_lot) >= 10 else None
    return {
        "budget": round(B_), "k": k, "pool": len(pool),
        "positions": positions, "cost": round(cost, 2),
        "cash_left": round(B_ - cost, 2), "fees": round(fees, 2),
        "roundtrip_pct": round(rt_pct, 5),
        "max_weight": round(max_w, 4), "design_weight": 0.02,
        "single_limit_loss": round(single, 2),
        "ideal_single_limit": round(ideal_single, 2),
        "all_limit_loss": round(all_limit, 2),
        "single_vs_L": round(single / L_, 4) if L_ else None,
        "verdict": verdict, "verdict_text": text, "b_min": b_min,
    }, k


def preflight_replay(budget: float, key: str = "corrected") -> dict | None:
    """按预算查"逐期整手回放"的实测结果（D-119，62 号产物）。

    为什么体检必须看这个（用户 2026-11-26 指认 + 实测）：体检用**50 只组合的 MDD**
    当分母算可投入，但预算买不满 50 只。回放实测（corrected，2018-2026）：
      预算 62,480 元 → 平均 33 只 / 53% 仓位 / 年化 -0.3% / 满仓折算 MDD -48.2%
      （策略 -31.9%）/ 成本占投入 6.1%（策略 1.6%）；
      预算 20,000 元 → 9 只 / 15% 仓位 / 满仓折算 MDD -83.2%。
    即"同样满仓口径下，小预算风险是策略的 1.5~2.6 倍"，且牛市年份仓位自动缩水
    （股价涨→一手门槛变高），跑输最多。查不到产物时返回 None（调用方如实说明）。
    """
    suffix = {"dividend": "_div", "topkdrop": "_tk"}.get(key, "")
    f = STORE_DIR / "research_results" / f"mini_budget_replay{suffix}.parquet"
    if not f.exists():
        return None
    try:
        df = pd.read_parquet(f)
        full = df[df["segment"] == "全样本 2018-2026"]
        if full.empty:
            return None
        row = full.iloc[(full["budget"] - float(budget)).abs().argmin()]
        seg = {s: g.iloc[(g["budget"] - float(budget)).abs().argmin()]
               for s, g in df[df["segment"] != "全样本 2018-2026"].groupby("segment")}
        return {
            "nearest_budget": float(row["budget"]),
            "avg_positions": float(row["avg_positions"]),
            "avg_invested": float(row["avg_invested"]),
            "ann": float(row["mini_ann"]),
            "mdd": float(row["mini_mdd"]),
            "mdd_norm": (float(row["mini_mdd_norm"])
                         if pd.notna(row["mini_mdd_norm"]) else None),
            "cost_on_invested": float(row["cost_on_invested"]),
            "ref_mdd": float(row["ref_mdd"]),
            "ref_ann": float(row["ref_ann"]),
            "worst_year": min(
                ((s, float(g["mini_ann"] - g["ref_ann"])) for s, g in seg.items()),
                key=lambda kv: kv[1]) if seg else None,
            "by_year": {s: {"ann": float(g["mini_ann"]), "ref_ann": float(g["ref_ann"]),
                            "invested": float(g["avg_invested"]),
                            "positions": float(g["avg_positions"])}
                        for s, g in seg.items() if s.isdigit() or s.endswith("年")},
        }
    except Exception:  # noqa: BLE001  产物坏/列缺失 → 当没有，不影响体检主表
        return None


def preflight_check(l_amount: float):
    """开户前体检（D-068 构想一 / D-076 v1 公式 / D-098 归因校准输入 / D-119 回放层）。

    约束满足式（D-009 产品化）：可投入 = 可承受亏损 L ÷ |历史 MDD|；
    1.5× 压力档 = L ÷ (1.5×|MDD|)——为"没见过所有危机"支付的保险费。
    期望带 = WF 样本外年化 ±3pp × 投入额。alpha 未裁决（D-010 挂起），
    四周影子盘实测带仅供参考，非收益承诺。

    D-119 新增 replay：对"主策略推荐投入"这个预算做逐期整手回放，给出该预算
    自己会经历的 MDD/年化/持仓数/成本率——因为可投入公式的分母（50 只组合的 MDD）
    在一个买不满 50 只的预算上并不成立。
    """
    l_amount = max(float(l_amount or 0), 0.0)
    rows = []
    for st in PREFLIGHT_STRATEGIES:
        invest = l_amount / st["mdd"]
        invest_15 = l_amount / (st["mdd"] * 1.5)
        rows.append({**st, "invest": round(invest), "invest_15": round(invest_15),
                     "band_lo": round(invest * (st["wf_ann"] - 0.03)),
                     "band_hi": round(invest * (st["wf_ann"] + 0.03))})
    calibration = {
        "window": "2026-10-19 ~ 2026-11-20",
        "live_band_vs_bench": [-0.0255, 0.0553],
        "exec_deviation": "实际−回测代理 ≤0.6pp/四周（与样本噪声同量级，D-098）",
        "st_exposure": 0,
        "d010": "挂起，观察期延至 12-29（8 周功效 ×√2）",
    }
    # D-104：等比例只是第一层——组合可行性（整手/最低佣金/集中度）才是用户要的答案
    combo = None
    combo_15 = None
    try:
        main_invest = rows[0]["invest"] if rows else 0
        combo, _ = preflight_combo(main_invest, l_amount)
        if rows:
            combo_15, _ = preflight_combo(rows[0]["invest_15"], l_amount)
    except Exception as e:  # noqa: BLE001  组合核查失败不拖垮体检主表
        combo = {"err": str(e)[:80]}
    # D-119：回放层——主策略推荐预算下"这个账户真实会长什么样"
    replay = None
    replay_15 = None
    try:
        if rows:
            replay = preflight_replay(rows[0]["invest"], "corrected")
            replay_15 = preflight_replay(rows[0]["invest_15"], "corrected")
    except Exception:  # noqa: BLE001
        replay = None
    return {"L": l_amount, "rows": rows, "calibration": calibration,
            "combo": combo, "combo_15": combo_15,
            "replay": replay, "replay_15": replay_15}


def research_list():
    """研究室：实验存档 + 研究结果 JSON 自动发现（D-102：零 per-script 成本，
    新研究脚本只要把结果落 research_results/*.json 就自动出现在页面）。"""
    items = []
    for f in sorted((STORE_DIR / "experiments").glob("*.json"),
                    key=lambda x: -x.stat().st_mtime):
        try:
            j = json.loads(f.read_text(encoding="utf-8"))
            items.append({"id": j.get("id", f.stem), "src": "实验存档",
                          "name": str(j.get("name", "")), "file": f.stem,
                          "date": str(j.get("created_at", ""))[:19],
                          "verdict": str(j.get("verdict", "") or ""),
                          "note": str(j.get("notes", ""))[:150]})
        except Exception:  # noqa: BLE001
            continue
    for f in sorted((STORE_DIR / "research_results").glob("*.json"),
                    key=lambda x: -x.stat().st_mtime):
        verdict = ""
        try:
            j = json.loads(f.read_text(encoding="utf-8"))
            verdict = str(j.get("verdict", "") or "")
        except Exception:  # noqa: BLE001
            pass
        items.append({"id": f.stem, "src": "研究结果", "name": f.stem, "file": f.stem,
                      "date": time.strftime("%Y-%m-%d %H:%M", time.localtime(f.stat().st_mtime)),
                      "verdict": verdict, "note": ""})
    return {"items": items}


def research_detail(name: str):
    """单个研究产物全文（原始 JSON，前端树渲染）。name 做路径穿越防护。"""
    safe = Path(name).name
    for base in (STORE_DIR / "experiments", STORE_DIR / "research_results"):
        f = base / f"{safe}.json"
        if f.exists():
            try:
                return json.loads(f.read_text(encoding="utf-8"))
            except Exception as e:  # noqa: BLE001
                return {"error": str(e)}
    return {"error": f"未找到 {safe}"}


def candidates(acc):
    """候选池入口（D-090）：同账户并发请求**只算一次**，其余等结果。

    候选池/因子/策略动向三个面板共用这一份全池打分。此前它们各自并发命中空缓存 →
    三个线程各算一遍全池（冷缓存 ~19s × 3，浏览器 6 连接被吃满），页面体感就是
    "只有涨跌停面板是快的"。这里加同账户互斥 + 双检，第二、三个请求直接拿缓存。
    """
    import time as _t
    hit = _CAND_CACHE.get(acc)
    if hit and _t.time() - hit[0] < 900:
        return hit[1]
    with _CAND_LOCKS.setdefault(acc, threading.Lock()):
        hit = _CAND_CACHE.get(acc)          # 等锁期间别的线程可能已经算完
        if hit and _t.time() - hit[0] < 900:
            return hit[1]
        return _candidates_compute(acc)


def _candidates_compute(acc):
    """候选池（海选）：该账户策略在最新交易日对全部 PIT 成分打分的前 15 名。

    分数与流水线同口径（截面 rank 合成）；标注持仓中/待成交/备选#N，并带名称/行业/涨跌停。
    D-084 提速：因子改用宽面板快照（日更预计算缓存命中 <0.1s，未命中向量化现算 ≈3s）
    ——原逐只循环 949 只 ≈5~10s，且交互延迟从此与股票池规模解耦。结果按账户缓存 15 分钟。
    """
    import time as _t
    now = _t.time()
    import numpy as np

    from src.analysis.factors import get_factor_snapshot
    from src.data import universe

    store = _store
    strat = _account_strategy(acc)
    is_div = strat["key"] == "dividend"
    # D-125：候选池与实盘同口径——无门槛主板（00/60），不再用含创业板/科创板的沪深300 池
    symbols = universe.mainboard_symbols(store)
    snap = get_factor_snapshot(symbols, store=store,
                               cache_key="mainboard")  # D-084：宽面板快照（缓存优先）

    if snap.empty:
        out = {"strategy": f"{strat['label']}（{'低换手+低波+股息率' if is_div else '低换手+低波+反转'}）",
               "strategy_key": strat["key"], "mechanism": strat["mechanism"],
               "date": None, "cash": None, "rows": []}
        _CAND_CACHE[acc] = (now, out, pd.DataFrame())
        return out
    df = snap.reset_index()
    # D-071：候选池剔除 ST/*ST（与实盘选股同口径——低换手因子会系统性给 ST 高分）
    st_syms = {s for s, n in _meta_maps()[0].items() if "ST" in n.upper()}
    df = df[~df["symbol"].astype(str).isin(st_syms)]
    # 因子完备性（与旧逐只口径一致：三因子任一非有限即剔除；pct_chg 缺失不剔除）
    df = df[np.isfinite(df["turnover_20"]) & np.isfinite(df["vol_20"]) & np.isfinite(df["rev_5"])]
    if is_div and not (df["dy_ttm"] > 0).any():
        is_div = False   # 分红数据缺失 → 降级为非红利口径（与旧 except 降级一致）
    if is_div:
        df = df[df["dy_ttm"].notna() & (df["dy_ttm"] > 0)]
    for c in ("turnover_20", "vol_20", "rev_5"):
        df["r_" + c] = df[c].rank(pct=True)
    if is_div:
        df["r_dy_ttm"] = df["dy_ttm"].rank(pct=True)
        df["score"] = ((1 - df["r_turnover_20"]) + (1 - df["r_vol_20"]) + df["r_dy_ttm"]) / 3
    else:
        df["score"] = ((1 - df["r_turnover_20"]) + (1 - df["r_vol_20"]) + (1 - df["r_rev_5"])) / 3
    df["symbol"] = df["symbol"].astype(str)
    df_full = df.set_index("symbol")          # 全池，供因子面板取任意标的
    df = df.sort_values("score", ascending=False).head(15).reset_index(drop=True)

    held, pend, cash = set(), set(), None
    conn = _db(acc)
    if conn is not None:
        try:
            pos = pd.read_sql_query(
                "SELECT symbol FROM positions WHERE date=(SELECT MAX(date) FROM positions)", conn)
            held = set(pos["symbol"].astype(str))
            po = pd.read_sql_query(
                "SELECT symbol FROM trade_log WHERE status='pending'", conn)
            pend = set(po["symbol"].astype(str))
            sn = pd.read_sql_query(
                "SELECT cash FROM account_snapshot ORDER BY date DESC LIMIT 1", conn)
            cash = float(sn["cash"].iloc[0]) if len(sn) else None
        finally:
            conn.close()
    try:
        k0 = get_kline("000300", adjust="none", store=store)
        latest = str(pd.to_datetime(k0["date"]).max().date())
    except Exception:  # noqa: BLE001
        latest = None
    rows = []
    names, inds = _meta_maps()
    for i, r in df.iterrows():
        sym = str(r["symbol"])
        chg = r.get("pct_chg")
        try:
            chg = float(chg)
        except (TypeError, ValueError):
            chg = None
        status = ("持仓中" if sym in held
                  else "待成交" if sym in pend else f"备选 #{i + 1}")
        rows.append({"rank": i + 1, "symbol": sym,
                     "name": names.get(sym, ""), "industry": inds.get(sym, ""),
                     "score": round(float(r["score"]), 4),
                     "close": round(float(r["close"]), 2),
                     "pct": (round(chg, 4) if chg is not None else None), "limit": _limit_tag(chg, sym, names.get(sym)),
                     "lot_cost": round(float(r["close"]) * 100, 0),
                     "status": status})
    out = {"strategy": f"{strat['label']}（{'低换手+低波+股息率' if is_div else '低换手+低波+反转'}）",
           "strategy_key": strat["key"], "mechanism": strat["mechanism"],
           "date": latest, "cash": cash, "rows": rows}
    _CAND_CACHE[acc] = (now, out, df_full)
    return out


def _rebalance_timing(cal, today, last_fill=None, rebalance: int = 20) -> dict:
    """D-127：调仓排程与「今天是否换手日」的唯一计算入口。

    与流水线 `W` 的 `dates[::20]` 同锚：面板首个交易日 = `PANEL_START` 之后的首个
    交易日（2018-01-02），**不是**某只股票在库里的首日（600519 可追溯到 2015）。
    此前用 600519 首日导致网格整体错位：真实 2026-12-28 的换手日被算成 12-10，
    12-16 之后 `next_sched` 直接为空——换手日既不显示也不提醒。

    同时按 D-057/D-131 语义计算本账户真正会调仓的日期：全局排程日只是候选日，
    持有不足 rebalance 个交易日会顺延（`next_sched_skipped`）。持有天数含成交日
    （成交日算第 1 天）——否则 T+1 成交后的下一个排程日只数到 19 天，会误顺延。
    """
    empty = {
        "latest": None, "held_days": None, "next_sched": None,
        "sched_today": False, "days_to_sched": None,
        "held_at_next_sched": None, "next_sched_skipped": False,
        "next_rebalance": None, "rebalance_today": False,
        "days_to_rebalance": None, "held_at_next_rebalance": None,
    }
    cal = pd.DatetimeIndex(pd.to_datetime(cal)).dropna().unique().sort_values()
    if cal.empty:
        return empty
    today = pd.Timestamp(today).normalize()
    prior = cal[cal <= today]
    if prior.empty:
        return empty
    latest = prior.max()
    out = dict(empty, latest=latest)
    held_days = (None if last_fill is None
                 else int(((cal >= pd.Timestamp(last_fill)) & (cal <= latest)).sum()))
    out["held_days"] = held_days

    def _held(d):
        if last_fill is None:
            return None
        return int(((cal >= pd.Timestamp(last_fill)) & (cal <= d)).sum())

    # 与 composite_topn 同锚：面板 start=PANEL_START，再从首日每 20 个交易日切一格
    axis = cal[cal >= pd.Timestamp(PANEL_START)]
    sched = rebalance_dates(axis if len(axis) else cal, rebalance)
    # 用日历上的「今天」取待排程日，而不是 latest（周末/节假日 latest 是上一个
    # 交易日）：否则周五是排程日时，整个周末都会误报"今日调仓日"。
    upcoming = sched[sched >= today]
    if not len(upcoming):
        return out
    ns = upcoming[0]
    out["next_sched"] = ns
    out["sched_today"] = bool(ns == today)
    out["days_to_sched"] = int(((cal > latest) & (cal <= ns)).sum())
    out["held_at_next_sched"] = _held(ns)

    due = [d for d in upcoming if _held(d) is None or _held(d) >= rebalance]
    if due:
        nr = due[0]
        out["next_rebalance"] = nr
        out["rebalance_today"] = bool(nr == today)
        out["days_to_rebalance"] = int(((cal > latest) & (cal <= nr)).sum())
        out["held_at_next_rebalance"] = _held(nr)
    out["next_sched_skipped"] = (out["next_rebalance"] != out["next_sched"])
    return out


def strategy_outlook(acc):
    """策略动向卡片（D-072，用户 2026-11-07 构想）：把 20 日调仓之间的黑箱打开。

    展示三块——① 调仓节奏（已持有 X/20 交易日，含成交日，D-057/D-131 语义）；② 行业迁移对比
    （当前持仓 vs 影子 Top50 的申万一级分布——"策略此刻偏向什么经济体"）；
    ③ 影子调仓（如果今天调仓的新 Top50 与当前持仓的重合度 + 新增/出局明细折叠）。

    纪律边界：数据与流水线完全同分（candidates 的全池打分，含 ST 剔除），
    只展示、不构成调仓建议、无任何操作入口——实际执行严格按 20 日纪律
    （防御性/择时性提前调仓已被 D-022/026/033/061/069 五轮回测否定）。
    """
    out = candidates(acc)                      # 顺带把全池打分算好并缓存
    hit = _CAND_CACHE.get(acc)
    if not hit or len(hit) < 3:
        return {"err": "策略动向暂不可用（候选池未就绪）"}
    df_full = hit[2]
    # D-085：缓存为空/半截（行情正在更新、或缓存刚被另一进程重写）时不能让整页 500——
    # 原来的 `df_full.nlargest(50, "score")` 在空表上直接 KeyError。
    if df_full is None or df_full.empty or "score" not in df_full.columns:
        return {"err": "策略动向暂不可用（候选池为空，行情/快照可能正在更新，稍后刷新）"}
    held, last_fill, pending = set(), None, 0
    conn = _db(acc)
    if conn is not None:
        try:
            pos = pd.read_sql_query(
                "SELECT symbol FROM positions WHERE date=(SELECT MAX(date) FROM positions)", conn)
            held = {str(s) for s in pos["symbol"]}
            lf = pd.read_sql_query(
                "SELECT MAX(fill_date) d FROM trade_log WHERE status='filled'", conn)
            last_fill = str(lf["d"].iloc[0]) if len(lf) and lf["d"].iloc[0] else None
            try:
                pn = pd.read_sql_query(
                    "SELECT COUNT(*) n FROM trade_log WHERE status='pending'", conn)
                pending = int(pn["n"].iloc[0]) if len(pn) else 0
            except Exception:  # noqa: BLE001  测试/旧库可能没有 pending 字段
                pending = 0
        finally:
            conn.close()

    shadow = df_full.nlargest(50, "score")
    shadow_syms = [str(s) for s in shadow.index]
    keep = [s for s in shadow_syms if s in held]
    new = [s for s in shadow_syms if s not in held]
    exit_ = sorted(held - set(shadow_syms))
    names, inds = _meta_maps()

    def _row(sym):
        # D-085：面板里可能没有这个标的（ST 剔除 / 停牌缺因子 / 缓存半截）——
        # 原实现直接 df_full.loc[sym] → KeyError → 整个卡片 HTTP 500。
        score = None
        try:
            if sym in df_full.index:
                r = df_full.loc[sym]
                if isinstance(r, pd.DataFrame):      # 重复 symbol 的兜底
                    r = r.iloc[-1]
                score = round(float(r["score"]), 4)
        except Exception:  # noqa: BLE001
            score = None
        return {"symbol": sym, "name": names.get(sym, sym),
                "industry": inds.get(sym, "-"), "score": score}

    # 行业分布（等权组合：只数占比）
    from collections import Counter
    dist_held = Counter(inds.get(s, "其他") for s in held)
    dist_shadow = Counter(inds.get(s, "其他") for s in shadow_syms)

    # 调仓节奏（D-057/D-131 语义 + D-127 同锚排程）：已持有交易日数（含成交日）/ 20；
    # 满 20 后在下一个全局排程日执行；今天正是换手日时必须在卡片与邮件里提醒。
    timing = {}
    calendar_end = None
    try:
        cal = pd.DatetimeIndex(sorted(pd.to_datetime(pd.read_parquet(
            STORE_DIR / "meta" / "trade_calendar.parquet", columns=["date"])["date"]).unique()))
        calendar_end = str(cal.max().date()) if len(cal) else None
        timing = _rebalance_timing(cal, pd.Timestamp.now().normalize(),
                                  last_fill=last_fill, rebalance=20)
    except Exception:  # noqa: BLE001
        pass

    def _date_text(v):
        if v is None or pd.isna(v):
            return None
        return str(pd.Timestamp(v).date())

    return {"date": (str(out.get("date")) if out.get("date") else None),
            "pool": int(len(df_full)),
            "held_days": timing.get("held_days"), "rebalance": 20,
            "next_sched": _date_text(timing.get("next_sched")),
            "next_rebalance": _date_text(timing.get("next_rebalance")),
            "sched_today": bool(timing.get("sched_today")),
            "rebalance_today": bool(timing.get("rebalance_today")),
            "days_to_sched": timing.get("days_to_sched"),
            "days_to_rebalance": timing.get("days_to_rebalance"),
            "next_sched_skipped": bool(timing.get("next_sched_skipped")),
            "held_at_next_sched": timing.get("held_at_next_sched"),
            "held_at_next_rebalance": timing.get("held_at_next_rebalance"),
            "calendar_end": calendar_end,
            "pending": pending, "last_fill": last_fill,
            "overlap_pct": round(len(keep) / max(len(shadow_syms), 1), 3),
            "counts": {"keep": len(keep), "new": len(new), "exit": len(exit_)},
            "industry_held": dict(dist_held), "industry_shadow": dict(dist_shadow),
            "rows_new": [_row(s) for s in new],
            "rows_exit": [_row(s) for s in exit_],
            "note": "影子调仓仅展示策略的当前打分结果，不构成调仓建议；实际执行严格按 20 日纪律"}


def factor_view(acc):
    """因子面板：持仓标的 + 候选前 15 的因子原值 / 截面分位 / 综合分。

    分位是"在当日 PIT 成分股池里的百分位"（0=最低，1=最高），只有分位才可跨因子比较；
    原值用来理解量级（例如换手 0.8% vs 波动 21%）。
    """
    out = candidates(acc)                      # 顺带把全池结果算好并缓存
    hit = _CAND_CACHE.get(acc)
    if not hit or len(hit) < 3:
        return {"err": "因子面板暂不可用（候选池未就绪）"}
    df_full = hit[2]
    # D-085：同策略动向——空/半截缓存直接给可读提示，不要整页 500
    if df_full is None or df_full.empty or "score" not in df_full.columns:
        return {"err": "因子面板暂不可用（候选池为空，行情/快照可能正在更新，稍后刷新）"}
    strat = _account_strategy(acc)
    is_div = strat["key"] == "dividend"

    held = set()
    conn = _db(acc)
    if conn is not None:
        try:
            pos = pd.read_sql_query(
                "SELECT symbol FROM positions WHERE date=(SELECT MAX(date) FROM positions)", conn)
            held = {str(s) for s in pos["symbol"]}
        finally:
            conn.close()

    top = df_full.nlargest(15, "score")
    order = list(dict.fromkeys([s for s in df_full.index if s in held]
                               + [str(s) for s in top.index]))
    names, inds = _meta_maps()
    keys = ["turnover_20", "vol_20", ("dy_ttm" if is_div else "rev_5")]
    rows = []
    for sym in order:
        if sym not in df_full.index:
            continue
        r = df_full.loc[sym]
        row = {"symbol": sym, "name": names.get(sym, ""), "industry": inds.get(sym, ""),
               "held": sym in held, "score": round(float(r["score"]), 4),
               "rank": (int((df_full["score"] > float(r["score"])).sum()) + 1)}
        for k in keys:
            v = float(r[k])
            rk = float(r.get("r_" + k, float("nan")))
            row[k] = round(v, 4)
            row["r_" + k] = (round(rk, 4) if pd.notna(rk) else None)
        rows.append(row)

    factors = [
        {"key": "turnover_20", "label": "换手率 20日(%)", "dir": -1,
         "hint": "20 日平均换手率（百分数，0.67 即 0.67%），越低越好（拥挤度低、冲击成本小）"},
        {"key": "vol_20", "label": "波动率 20日(年化)", "dir": -1,
         "hint": "日收益标准差 × √250，越低越好（低波异象）"},
    ]
    if is_div:
        factors.append({"key": "dy_ttm", "label": "股息率 TTM", "dir": 1,
                        "hint": "近 12 个月分红 / 现价，越高越好"})
    else:
        factors.append({"key": "rev_5", "label": "5日反转", "dir": -1,
                        "hint": "近 5 日涨幅，越低越好（短期反转）"})
    return {"date": out.get("date"), "strategy": out.get("strategy"),
            "strategy_key": strat["key"], "mechanism": strat["mechanism"],
            "pool": int(len(df_full)), "factors": factors, "rows": rows,
            "note": "分位 = 该因子在当日全部 PIT 成分股中的百分位；综合分 = 三个因子方向的等权平均"}


def position_alerts(acc):
    """持仓预警：距持有期最高收盘回撤 <= -10% 的标的。

    仅提醒、不自动处置——处置类规则（减半/清仓/条件式）已被回测否定（D-026）：
    该策略属低波/低换手横截面组合，个股止损系统性卖在低点、回撤却不改善。
    """
    conn = _db(acc)
    if conn is None:
        return {"rows": []}
    try:
        pos = pd.read_sql_query(
            "SELECT symbol, shares, close FROM positions "
            "WHERE date=(SELECT MAX(date) FROM positions)", conn)
        first = pd.read_sql_query(
            "SELECT symbol, MIN(date) AS first_date FROM positions GROUP BY symbol", conn)
    finally:
        conn.close()
    first_map = {str(r.symbol): pd.Timestamp(r.first_date)
                 for r in first.itertuples(index=False)}
    rows = []
    for r in pos.itertuples(index=False):
        sym = str(r.symbol)
        try:
            k = get_kline(sym, adjust="qfq", store=_store)
            s = pd.Series(k["close"].astype(float).values,
                          index=pd.to_datetime(k["date"])).sort_index()
            since = s[s.index >= first_map.get(sym, s.index[0])]
            if len(since) < 2:
                continue
            peak, last = float(since.max()), float(since.iloc[-1])
            dd = last / peak - 1.0
            if dd <= -0.10:
                rows.append({"symbol": sym, "close": last, "peak": peak,
                             "dd_peak": dd,
                             "held_since": str(first_map.get(sym, pd.NaT))[:10],
                             "level": "重度" if dd <= -0.15 else "预警"})
        except Exception:  # noqa: BLE001
            continue
    rows.sort(key=lambda x: x["dd_peak"])
    return {"rows": rows}


def _read_nav_file(path):
    """读 05/06 净值产物（date 列或索引 + nav 列）。D-125 抽出以便测试口径后缀。"""
    df = pd.read_parquet(path)
    if "date" in df.columns:
        df = df.set_index("date")
    s = df["nav"].astype(float).sort_index()
    s.index = pd.to_datetime(s.index)
    return s


def backtest(acc=None, universe="mainboard"):
    """回测/样本外结果（05/06 的 parquet 产物 + 基准），供前端回测面板。

    账户 div 对应红利版产物（*_div 后缀，05/06 以 dividend 策略生成），其余为现行版。
    D-125：默认读**无门槛主板池**产物（*_mb）；universe=csi300 可看旧口径对照。"""
    acc = acc or default_account()
    mb = "_mb" if universe == "mainboard" else ""
    import numpy as np

    try:
        bench = _store.read("daily", "000300__none").set_index("date")["close"].astype(float)
        bench.index = pd.to_datetime(bench.index)
        bench = bench.sort_index()

        _nav = _read_nav_file

        def _stats(nav):
            r = nav.pct_change().dropna()
            years = max((nav.index[-1] - nav.index[0]).days / 365.25, 1e-9)
            total = float(nav.iloc[-1] / nav.iloc[0] - 1)
            b = bench.reindex(nav.index).ffill().dropna()
            bt = float(b.iloc[-1] / b.iloc[0] - 1) if len(b) else None
            return {"total": total,
                    "ann": float((1 + total) ** (1 / years) - 1),
                    "mdd": float((nav / nav.cummax() - 1).min()),
                    "sharpe": float(r.mean() / r.std() * 250 ** 0.5) if r.std() > 0 else None,
                    "bench_total": bt,
                    "excess": (total - bt) if bt is not None else None,
                    "start": str(nav.index[0].date()), "end": str(nav.index[-1].date())}

        def _pack(nav):
            b = bench[(bench.index >= nav.index[0]) & (bench.index <= nav.index[-1])]
            bn = (b / b.iloc[0]).reindex(nav.index).ffill()
            return {"dates": [str(d.date()) for d in nav.index],
                    "nav": [round(float(v), 4) for v in nav.values],
                    "bench": [round(float(v), 4) for v in bn.values],
                    "stats": _stats(nav)}

        # 账户 -> 回测产物映射（D-032）：
        #   large=现行版；topk=TopkDropout 版(_tk)；div=红利版(_div)；
        #   small 无独立回测（3只整手执行验证组合）——展示现行版并明确标注"参考"
        suffix = ALL_ACCOUNTS.get(acc, {}).get("suffix", "")
        name = ("红利版：低换手+低波+股息率" if suffix == "_div" else
                "TopkDropout 版：同现行因子+换手上界（n_drop=5/期）" if suffix == "_tk" else
                "现行版：低换手+低波+反转")
        if acc == "small":
            name = "参考：现行版（小账户为 3 只整手执行验证，无独立历史回测）"
        if mb:
            name += " · 主板池（00/60）"
        nav_full = _nav(STORE_DIR / "portfolio_results" / f"nav_000300_top50_reb20{suffix}{mb}.parquet")
        nav_oos = _nav(STORE_DIR / "walkforward_results" / f"nav_oos_000300{suffix}{mb}.parquet")
        # 样本内 = 全周期曲线在 walk-forward 起点之前的那一段；样本外单独一条（不拼成一条线）
        nav_is = nav_full[nav_full.index < nav_oos.index[0]]
        out = {"strategy": name,
               "full": _pack(nav_full),
               "is": _pack(nav_is) if len(nav_is) > 2 else None,
               "oos": _pack(nav_oos)}
        out["oos_start"] = str(nav_oos.index[0].date())
        out["is_end"] = str(nav_is.index[-1].date()) if len(nav_is) else None

        # ---- 同轴对比（D-048）：两条线都从 walk-forward 起点开始，同一段时间比 ----
        #   固定线 = Top50/20 全程不变（参数是看全样本定的，等于"作弊"）
        #   走向线 = walk-forward（每年只用之前的数据重选 N）
        start = nav_oos.index[0]
        end = nav_full.index[-1]          # 两条线截到同一终点（05 的产物可能比 06 早几天）
        nav_walk = nav_oos[nav_oos.index <= end]
        fixed = nav_full[nav_full.index >= start]
        if len(fixed) > 2 and len(nav_walk) > 2:
            idx = nav_walk.index
            fx = (fixed / fixed.iloc[0]).reindex(idx).ffill()
            wx = nav_walk / nav_walk.iloc[0]
            b = bench[(bench.index >= start) & (bench.index <= idx[-1])]
            bn = (b / b.iloc[0]).reindex(idx).ffill()
            out["cmp"] = {
                "start": str(start.date()), "end": str(idx[-1].date()),
                "dates": [str(d.date()) for d in idx],
                "fixed": [round(float(v), 4) for v in fx.values],
                "walk": [round(float(v), 4) for v in wx.values],
                "bench": [round(float(v), 4) for v in bn.values],
                "fixed_stats": _stats(fixed),
                "walk_stats": _stats(nav_walk),
            }

        sy = {}
        for y, g in nav_full.groupby(nav_full.index.year):
            if len(g) > 2:
                sy[int(y)] = float(g.iloc[-1] / g.iloc[0] - 1)
        by = {int(y): float((g / g.iloc[0] - 1).iloc[-1])
              for y, g in bench.groupby(bench.index.year)}
        wy = {}
        for y, g in nav_oos.groupby(nav_oos.index.year):
            if len(g) > 1:
                wy[int(y)] = float(g.iloc[-1] / g.iloc[0] - 1)
        oos_year = nav_oos.index[0].year
        out["yearly"] = [{"year": y, "strategy": sy.get(y), "walk": wy.get(y),
                          "bench": by.get(y),
                          "seg": ("样本外" if y >= oos_year else "样本内")}
                         for y in sorted(set(sy) | set(by) | set(wy))]
        fp = STORE_DIR / "walkforward_results" / f"folds_000300{suffix}.parquet"
        if fp.exists():
            def _jsonable(v):
                if v is None:
                    return None
                if hasattr(v, "tolist"):
                    return v.tolist()
                try:
                    return float(v)
                except (TypeError, ValueError):
                    return str(v)
            out["folds"] = [{k: _jsonable(v) for k, v in r.items()}
                            for r in pd.read_parquet(fp).to_dict("records")]
            # 逐年：当年采用的 N（只/天）+ 两条线当年收益，直接回答"24/25 年用的什么参数"
            n_used = {}
            for f in out["folds"]:
                c = f.get("combo")
                if isinstance(c, list) and len(c) == 2:
                    n_used[int(f["test_year"])] = [int(c[0]), int(c[1])]
            out["yearly_cmp"] = [
                {"year": r["year"],
                 "n_used": n_used.get(r["year"]) if r["seg"] == "样本外" else None,
                 "fixed": r["strategy"], "walk": r.get("walk"), "bench": r["bench"]}
                for r in out["yearly"]]
        return out
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}


def orders(acc):
    conn = _db(acc)
    if conn is None:
        return []
    try:
        df = pd.read_sql_query(
            "SELECT id,symbol,side,qty,price,fill_date,status,note FROM trade_log "
            "WHERE status='pending' ORDER BY id", conn)
        return _with_names(df.to_dict("records"))
    finally:
        conn.close()


_KLINE_LIVE_CACHE: dict = {}          # sym -> (ts, df)：D-122 展示级实时日线
_LAST_TD_CACHE: list = [None, None]     # [day_key, "YYYY-MM-DD"]：最近已过交易日，按天缓存


def _last_trade_date():
    """最近一个已过去的交易日（YYYY-MM-DD）；读不到日历返回 None。"""
    key = time.strftime("%Y-%m-%d")
    if _LAST_TD_CACHE[0] == key:
        return _LAST_TD_CACHE[1]
    try:
        cal = pd.to_datetime(pd.read_parquet(
            STORE_DIR / "meta" / "trade_calendar.parquet", columns=["date"])["date"])
        last = str(cal[cal <= pd.Timestamp.now()].max().date())
    except Exception:  # noqa: BLE001
        last = None
    _LAST_TD_CACHE[:] = [key, last]
    return last


def _fetch_kline_em(sym: str):
    """东财 qfq 日线（stock_zh_a_hist）。该端点偶发断连（2026-12-07 实录：
    adjust=qfq 报 RemoteDisconnected、不复权正常）——失败返回 None 走新浪降级。"""
    try:
        from src.data.sources import ak
        start = (pd.Timestamp.now() - pd.Timedelta(days=400)).strftime("%Y%m%d")
        end = pd.Timestamp.now().strftime("%Y%m%d")
        raw = ak.stock_zh_a_hist(symbol=sym, period="daily",
                                 start_date=start, end_date=end, adjust="qfq")
    except Exception:  # noqa: BLE001
        return None
    if raw is None or not len(raw) or "日期" not in raw.columns:
        return None
    return pd.DataFrame({
        "date": pd.to_datetime(raw["日期"]).dt.strftime("%Y-%m-%d"),
        "open": pd.to_numeric(raw["开盘"], errors="coerce"),
        "close": pd.to_numeric(raw["收盘"], errors="coerce"),
        "high": pd.to_numeric(raw["最高"], errors="coerce"),
        "low": pd.to_numeric(raw["最低"], errors="coerce"),
        "volume": pd.to_numeric(raw["成交量"], errors="coerce"),
        "amount": pd.to_numeric(raw["成交额"], errors="coerce"),
        "pct_chg": pd.to_numeric(raw["涨跌幅"], errors="coerce"),
        "turnover": pd.to_numeric(raw["换手率"], errors="coerce"),
    }).dropna(subset=["close"])


def _fetch_kline_sina(sym: str):
    """新浪 qfq 日线（stock_zh_a_daily）——东财断连时的降级源。

    换手率新浪给的是小数（0.188=18.8%），×100 对齐仓库百分比口径；
    涨跌幅源里没有，用收盘价差分补。"""
    try:
        from src.data.sources import ak
        prefix = "sh" if sym.startswith(("6", "9", "5")) else "sz"
        start = (pd.Timestamp.now() - pd.Timedelta(days=400)).strftime("%Y%m%d")
        end = pd.Timestamp.now().strftime("%Y%m%d")
        raw = ak.stock_zh_a_daily(symbol=prefix + sym, start_date=start,
                                  end_date=end, adjust="qfq")
    except Exception:  # noqa: BLE001
        return None
    if raw is None or not len(raw) or "close" not in raw.columns:
        return None
    df = pd.DataFrame({
        "date": pd.to_datetime(raw["date"]).dt.strftime("%Y-%m-%d"),
        "open": pd.to_numeric(raw["open"], errors="coerce"),
        "close": pd.to_numeric(raw["close"], errors="coerce"),
        "high": pd.to_numeric(raw["high"], errors="coerce"),
        "low": pd.to_numeric(raw["low"], errors="coerce"),
        "volume": pd.to_numeric(raw["volume"], errors="coerce"),
        "amount": pd.to_numeric(raw["amount"], errors="coerce"),
    }).dropna(subset=["close"])
    if "turnover" in raw.columns:
        df["turnover"] = pd.to_numeric(raw["turnover"], errors="coerce") * 100.0
    if len(df) > 1:
        df["pct_chg"] = (df["close"].pct_change() * 100.0).round(2)
    return df if len(df) else None


def _fetch_kline_live(sym: str):
    """按需拉 qfq 日线（**只做展示，不落库**——避免拼接源污染仓库，D-110 教训）。

    D-122：涨跌停面板改读全市场三池后，点开的标的常在策略池外（仓库无文件），
    或已离开更新池（仓库停在离池那天，如 603708 家家悦停在 11-27）。
    东财优先、新浪降级；进程内 10 分钟缓存；两条路都失败返回 None，
    由调用方降级到仓库旧数据并如实标注 as_of。
    """
    now = time.time()
    hit = _KLINE_LIVE_CACHE.get(sym)
    if hit and now - hit[0] < 600:
        return hit[1]
    df = _fetch_kline_em(sym)
    if df is None or not len(df):
        df = _fetch_kline_sina(sym)
    if df is None or not len(df):
        return None
    _KLINE_LIVE_CACHE[sym] = (now, df)
    return df


def _kline_for_display(sym: str):
    """走势弹窗取数：仓库 qfq 优先；停更/缺失时按需实时拉（展示口径）。

    返回 (df|None, as_of|None)。as_of 非空 = 实时拉取失败、只能给到仓库截止日
    （如实标注，前端提示"数据截至"）。离池标的的仓库数据停在离开更新池那天——
    例：603708 家家悦 2026-12-07 涨停，仓库 qfq 停在 11-27。
    """
    k = None
    try:
        k = get_kline(sym, adjust="qfq", store=_store)
    except Exception:  # noqa: BLE001
        k = None
    stale = k is None or not len(k)
    last_td = _last_trade_date()
    if not stale and last_td:
        try:
            stale = str(pd.to_datetime(k["date"]).max().date()) < last_td
        except Exception:  # noqa: BLE001
            pass
    if not stale:
        return k, None
    live = _fetch_kline_live(sym)
    if live is not None and len(live):
        return live, None
    if k is not None and len(k):
        try:
            return k, str(pd.to_datetime(k["date"]).max().date())
        except Exception:  # noqa: BLE001
            return k, None
    return None, None


def kline(symbol, acc=None, days=250):
    """单标的近 N 个交易日行情 + 该账户的持有起始日（点持仓/涨跌停面板看走势用）。

    D-122：仓库缺或停更时按需拉东财实时日线（只做展示不落库）；两条路都失败
    才报"没有行情数据"，且实时失败仓库有旧数据时返回 as_of 供前端如实标注。
    """
    sym = str(symbol or "").strip()
    acc = acc or default_account()
    if not (len(sym) == 6 and sym.isdigit()):
        return {"err": "代码须为 6 位数字"}
    names, inds = _meta_maps()
    out = {"symbol": sym, "name": names.get(sym, ""), "industry": inds.get(sym, "")}
    k, as_of = _kline_for_display(sym)
    if k is None or not len(k):
        return {**out, "err": f"没有 {sym} 的行情数据（非池内标的且实时拉取失败）"}
    if as_of:
        out["as_of"] = as_of
    k = k.sort_values("date").tail(max(20, int(days)))
    dts = pd.to_datetime(k["date"])
    out.update({
        "dates": [str(d)[:10] for d in dts],
        "close": [round(float(v), 3) for v in k["close"]],
        "pct": [(round(float(v) / 100.0, 4) if pd.notna(v) else None)
                for v in (k["pct_chg"] if "pct_chg" in k.columns else [None] * len(k))],
        "last": round(float(k["close"].iloc[-1]), 3),
    })
    for col in ("open", "high", "low"):
        if col in k.columns:
            out[col] = [round(float(v), 3) if pd.notna(v) else None for v in k[col]]
    try:                                  # 该账户从哪天开始持有（非持仓返回空）
        conn = _db(str(acc))
        if conn is not None:
            try:
                row = pd.read_sql_query(
                    "SELECT MIN(date) d FROM positions WHERE symbol=?", conn, params=(sym,))
                if len(row) and row["d"].iloc[0]:
                    out["held_since"] = str(row["d"].iloc[0])
            finally:
                conn.close()
    except Exception:  # noqa: BLE001
        pass
    return out


def symbol_lookup(symbol):
    """手工下单时边输代码边看标的：名称/行业/最新价/涨跌停。"""
    sym = str(symbol or "").strip()
    if not (len(sym) == 6 and sym.isdigit()):
        return {"err": "代码须为 6 位数字"}
    names, inds = _meta_maps()
    out = {"symbol": sym, "name": names.get(sym, ""), "industry": inds.get(sym, "")}
    try:
        k = get_kline(sym, adjust="qfq", store=_store)
        if k is None or not len(k):
            out["err"] = f"没有 {sym} 的行情数据"
            return out
        out["close"] = round(float(k["close"].iloc[-1]), 2)
        out["date"] = str(pd.to_datetime(k["date"]).max().date())
        pct = k["pct_chg"].iloc[-1] if "pct_chg" in k.columns else None
        if pct is not None and pd.notna(pct):
            pct = float(pct) / 100.0        # 仓库里是百分数 -> 小数口径
            out["pct"] = round(pct, 4)
            out["limit"] = _limit_tag(pct, sym, out.get("name"))
    except Exception:  # noqa: BLE001
        out["err"] = f"没有 {sym} 的行情数据"
    return out


def cancel_order(acc, order_id):
    conn = _db(acc)
    if conn is None:
        return {"ok": False, "msg": "账户不存在"}
    try:
        cur = conn.execute(
            "UPDATE trade_log SET status='cancelled', note=note || '（人工取消）' "
            "WHERE id=? AND status='pending'", (int(order_id),))
        conn.commit()
        # 审计留痕由调用层 _audit 记录
        return {"ok": cur.rowcount > 0, "msg": "已取消" if cur.rowcount else "订单不存在或非 pending"}
    finally:
        conn.close()


def _pending_count(conn) -> int:
    try:
        return int(conn.execute(
            "SELECT COUNT(*) FROM trade_log WHERE status='pending'").fetchone()[0])
    except Exception:  # noqa: BLE001
        return -1


def cancel_orders_bulk(acc, max_amount=None, ids=None, all_pending=False):
    """批量否决待成交单：全部（all_pending）/ 按 id 列表 / 按"成交额低于阈值"。

    小额单的问题：最低佣金 5 元，单笔 500 元 → 佣金占比 1%，远高于它想修正的
    权重偏差（<0.3% NAV）。这类单长期是负期望，所以给一个一键清理入口。

    D-135（审批反转事故）：`all_pending=True` 必须**服务端按账户重查全部 pending**
    （不信前端传来的 id 列表）；单事务 UPDATE + 再查 pending 数，只有剩余=0 才 ok。
    返回 pending_before / pending_after，UI/报告能验证"全部否决"真的完成。
    """
    conn = _db(acc)
    if conn is None:
        return {"ok": False, "msg": "账户不存在"}
    try:
        conn.execute("BEGIN IMMEDIATE")
        before = _pending_count(conn)
        if all_pending:
            cur = conn.execute(
                "UPDATE trade_log SET status='cancelled', note=note || '（全部否决）' "
                "WHERE status='pending'")
        elif ids:
            clean = [int(i) for i in ids if str(i).strip().lstrip("-").isdigit()]
            if not clean:
                conn.rollback()
                return {"ok": False, "msg": "没有合法的订单号"}
            marks = ",".join("?" * len(clean))
            cur = conn.execute(
                f"UPDATE trade_log SET status='cancelled', note=note || '（批量否决）' "
                f"WHERE status='pending' AND id IN ({marks})", clean)
        else:
            thr = float(max_amount or 0)
            if thr <= 0:
                conn.rollback()
                return {"ok": False, "msg": "阈值必须为正数"}
            cur = conn.execute(
                "UPDATE trade_log SET status='cancelled', note=note || '（小额单否决）' "
                "WHERE status='pending' AND amount < ?", (thr,))
        n = cur.rowcount
        after = _pending_count(conn)
        conn.commit()
    except Exception as e:  # noqa: BLE001
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        return {"ok": False, "msg": f"批量取消失败：{str(e)[:80]}"}
    finally:
        conn.close()
    if all_pending:
        ok = after == 0
        if ok:
            msg = (f"已全部否决 {n} 笔，待成交 0 笔" if n
                   else "没有待成交订单（已为 0 笔）")
        else:
            msg = f"已否决 {n} 笔，但仍有 {after} 笔待成交（可能并发新单），请刷新后重试"
        return {"ok": ok, "n": n, "pending_before": before, "pending_after": after,
                "all_pending": True, "msg": msg}
    msg = f"已否决 {n} 笔" if n else "没有匹配的待成交单"
    if after > 0:
        msg += f"（剩余待成交 {after} 笔）"
    return {"ok": n > 0, "n": n, "pending_before": before, "pending_after": after,
            "all_pending": False, "msg": msg}


def add_order(acc, symbol, side, qty, price=None):
    symbol = str(symbol).strip()
    if side not in ("buy", "sell"):
        return {"ok": False, "msg": "方向只能是 buy/sell"}
    try:
        qty = int(float(qty))
    except (TypeError, ValueError):
        return {"ok": False, "msg": "数量必须是数字"}
    if qty <= 0 or qty % 100 != 0:
        return {"ok": False, "msg": "数量必须是 100 的整数倍"}
    try:
        k = get_kline(symbol, adjust="qfq", store=_store)
    except Exception:  # noqa: BLE001
        return {"ok": False, "msg": f"没有 {symbol} 的行情数据"}
    import math as _math
    try:
        px = float(price) if price else float(k["close"].iloc[-1])
    except (TypeError, ValueError):
        return {"ok": False, "msg": "价格非法"}
    last_px = float(k["close"].iloc[-1])
    if not _math.isfinite(px) or px <= 0 or px > last_px * 1.25:
        return {"ok": False, "msg": f"价格非法（须为正数且不超过现价 125%: {last_px:.2f}）"}
    import pandas as pd2
    cal = pd2.read_parquet(STORE_DIR / "meta" / "trade_calendar.parquet")
    cal = pd2.to_datetime(cal["date"]).sort_values()
    # R3-08：基点=账户最新快照日与个股行情末日的较大者再取下一交易日
    # （停牌股按自身末日推算会落过去/永 pending）
    conn0 = _db(acc)
    snap_day = None
    if conn0 is not None:
        try:
            sd = pd2.read_sql_query(
                "SELECT MAX(date) d FROM account_snapshot", conn0)
            snap_day = pd2.to_datetime(sd["d"].iloc[0]) if len(sd) and sd["d"].iloc[0] else None
        finally:
            conn0.close()
    last = max(pd2.to_datetime(k["date"]).max(),
               snap_day) if snap_day is not None else pd2.to_datetime(k["date"]).max()
    nxt = cal[cal > last]
    fill = str(nxt.iloc[0].date()) if len(nxt) else str((last + pd2.Timedelta(days=1)).date())
    conn = _db(acc)
    if conn is None:
        return {"ok": False, "msg": "账户不存在"}
    try:
        amount = px * qty
        # 深检修复（2026-11-22）：费率改从 config 取（D-044 单一事实来源）——
        # 此前四个费率字面量散在本函数，config 改动不传导（pipeline 曾出过同类漂移）
        fee = max(amount * FEE_RATE, MIN_FEE) + amount * TRANSFER_RATE
        # 资金/持仓校验（D-034，外部评审指出）：买查现金（扣已挂买单占用），卖查持仓（扣已挂卖单）
        snap = pd.read_sql_query(
            "SELECT cash FROM account_snapshot ORDER BY date DESC LIMIT 1", conn)
        cash = float(snap["cash"].iloc[0]) if len(snap) else 0.0
        pend = pd.read_sql_query(
            "SELECT symbol, side, amount, qty FROM trade_log WHERE status='pending'", conn)
        if side == "buy":
            committed = float(pend[pend["side"] == "buy"]["amount"].sum()) if len(pend) else 0.0
            need = amount + fee + amount * SLIP_RATE
            if need > cash - committed + 1e-6:
                return {"ok": False,
                        "msg": f"现金不足：需 {need:,.0f} 元，可用 {cash - committed:,.0f} 元（含已挂单占用）"}
        else:
            held = pd.read_sql_query(
                "SELECT shares FROM positions WHERE symbol=? "
                "AND date=(SELECT MAX(date) FROM positions)", conn, params=(symbol,))
            have = float(held["shares"].iloc[0]) if len(held) else 0.0
            committed_q = float(pend[(pend["side"] == "sell") &
                                     (pend["symbol"] == symbol)]["qty"].sum()) if len(pend) else 0.0
            if qty > have - committed_q + 1e-6:
                return {"ok": False,
                        "msg": f"持仓不足：卖 {qty} 股，可用 {have - committed_q:.0f} 股（含已挂卖单）"}
        conn.execute(
            "INSERT INTO trade_log(signal_date,fill_date,symbol,side,qty,price,amount,"
            "fee,stamp_duty,status,note) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (str(last.date()), fill, symbol, side, qty, px, amount,
             fee, amount * STAMP_RATE if side == "sell" else 0.0, "pending", "人工下单"))
        conn.commit()
        return {"ok": True, "msg": f"已挂单：{symbol} {side} {qty} 股，成交日 {fill}",
                "_audit": f"add_order {acc} {symbol} {side} {qty}"}
    except sqlite3.IntegrityError:
        # D-059：同一 (signal_date, symbol, side) 的 pending 已存在（ux_trade_pending）
        conn.rollback()
        return {"ok": False,
                "msg": "该标的当日已有同方向的待成交订单（防重复下单保护，D-059）"}
    finally:
        conn.close()


def _pool_items(df: pd.DataFrame, kind: str) -> list:
    """东财池行 → 面板条目（pct 转小数口径，与旧扫描一致）。

    kind: up=涨停池 / down=跌停池 / broke=炸板池；池字段缺失时附加项为 None，
    前端按有无渲染徽章。池子成员资格=交易所事实（含 ST ±5% 的判定），不再用
    本地 board_limit 重判——旧扫描自判只覆盖策略池，正是 D-122 要修的漏报。
    """
    out = []
    for r in df.to_dict("records"):
        sym = str(r.get("代码", "")).zfill(6)
        try:
            pct = round(float(r.get("涨跌幅")) / 100.0, 4)
        except (TypeError, ValueError):
            continue

        def _num(key):
            v = r.get(key)
            try:
                return round(float(v), 2) if v is not None and pd.notna(v) else None
            except (TypeError, ValueError):
                return None

        def _int(key):
            v = r.get(key)
            try:
                return int(v) if v is not None and pd.notna(v) else None
            except (TypeError, ValueError):
                return None

        item = {"symbol": sym, "name": str(r.get("名称", sym)),
                "industry": str(r.get("所属行业") or "-"), "pct": pct}
        if kind == "up":
            item.update(streak=_int("连板数"), breaks=_int("炸板次数"),
                        seal_amt=_num("封板资金"), first_seal=str(r.get("首次封板时间") or ""))
        elif kind == "down":
            item.update(streak=_int("连续跌停"), seal_amt=_num("封单资金"),
                        opens=_int("开盘次数"))
        else:                                   # broke：盘中触板、收盘未封住
            item.update(breaks=_int("炸板次数"), limit_price=_num("涨停价"),
                        first_seal=str(r.get("首次封板时间") or ""))
        out.append(item)
    return out


def _limit_watch_pools():
    """东财三池（涨停/跌停/炸板，全市场收盘口径）→ 面板数据；ztpool 缺失返回 None（降级）。"""
    zdir = STORE_DIR / "market" / "ztpool"
    zp = zdir / "ztpool.parquet"
    if not zp.exists():
        return None
    try:
        z = pd.read_parquet(zp)
        zdate = pd.to_datetime(z["date"]).max()
        up = _pool_items(z[pd.to_datetime(z["date"]) == zdate], "up")
    except Exception:  # noqa: BLE001
        return None
    if not up and zdate is pd.NaT:
        return None
    up.sort(key=lambda x: -x["pct"])

    down, broke, notes = [], [], []
    for fname, kind, label in (("dtpool.parquet", "down", "跌停池"),
                               ("zbp.parquet", "broke", "炸板池")):
        p = zdir / fname
        if not p.exists():
            notes.append(f"{label}未采集（跑一次 scripts/50）")
            continue
        try:
            d = pd.read_parquet(p)
            ddate = pd.to_datetime(d["date"]).max()
            items = _pool_items(d[pd.to_datetime(d["date"]) == ddate], kind)
        except Exception:  # noqa: BLE001
            notes.append(f"{label}读取失败")
            continue
        if ddate < zdate:
            notes.append(f"{label}截至 {ddate.date()}")
        items.sort(key=lambda x: x["pct"] if kind == "down" else -x["pct"])
        if kind == "down":
            down[:] = items
        else:
            broke[:] = items

    date = str(zdate.date())
    note = "东财三池·全市场收盘口径（夜链 19:00 后含当日）；炸板=盘中触板但收盘未封住"
    if notes:
        note += "；" + "、".join(notes)
    try:                        # 池子落后于日线分区时如实提示（夜链未跑的信号）
        parts = sorted(p.stem for p in (STORE_DIR / "market" / "daily_by_date").glob("*.parquet"))
        if parts and date < parts[-1]:
            note += f"；池子截至 {date}，分区已到 {parts[-1]}（等夜链 19:00 采集）"
    except Exception:  # noqa: BLE001
        pass
    return {"date": date, "up": up, "down": down, "broke": broke, "n_pool": None,
            "source": "pool", "note": note}


def _limit_watch_scan():
    """降级路径（D-122 前的旧实现）：扫 daily_by_date 分区自判涨跌停。

    分区只含策略池（000300/000905 PIT 成分，~880 只）——**不是全市场**，
    只在东财三池缺失时兜底，且必须如实标注口径。
    """
    names, inds = _meta_maps()
    pdir = STORE_DIR / "market" / "daily_by_date"
    parts = sorted(p.stem for p in pdir.glob("*.parquet")) if pdir.exists() else []
    if len(parts) < 2:
        return {"date": None, "up": [], "down": [], "broke": [], "n_pool": 0,
                "source": "scan",
                "note": "降级：策略池扫描（非全市场）——按日分区缺失（先跑 18 号重建）"}
    date = parts[-1]
    try:
        today = pd.read_parquet(pdir / f"{date}.parquet", columns=["symbol", "close"])
        prev = pd.read_parquet(pdir / f"{parts[-2]}.parquet", columns=["symbol", "close"])
    except Exception as e:  # noqa: BLE001
        return {"date": date, "up": [], "down": [], "broke": [], "n_pool": 0,
                "source": "scan", "note": f"分区读取失败: {e}"}
    m = today.merge(prev, on="symbol", how="inner", suffixes=("", "_prev"))
    m = m[(m["close"] > 0) & (m["close_prev"] > 0)]
    m["pct"] = m["close"] / m["close_prev"] - 1.0
    up, down = [], []
    for r in m.itertuples(index=False):
        sym = str(r.symbol)
        tag = _limit_tag(float(r.pct), sym, names.get(sym))
        if tag is None:
            continue
        item = {"symbol": sym, "name": names.get(sym, sym),
                "industry": inds.get(sym, "-"), "pct": round(float(r.pct), 4)}
        (up if tag == "涨停" else down).append(item)
    up.sort(key=lambda x: -x["pct"])
    down.sort(key=lambda x: x["pct"])
    return {"date": date, "up": up, "down": down, "broke": [],
            "n_pool": int(len(m)), "source": "scan",
            "note": f"降级口径：策略池日线扫描（{len(m)} 只，非全市场）——东财三池缺失，"
                    "先跑 scripts/50；判定与撮合同源（ST ±5%/创科 ±20%/主板 ±10%）"}


def limit_watch():
    """全池涨跌停观察（D-063；D-122 修正数据源）。

    旧实现扫 daily_by_date 分区自判——分区只含策略池（~880 只），"全池"名不副实：
    2026-12-07 实况全市场涨停 51 只（东财池），面板只显示池内 6 只，中央商场/
    家家悦等池外真涨停全部漏报（用户实录）。现主源=50 号采集的东财三池
    （涨停/跌停/炸板，全市场收盘口径，含连板数/封板资金/炸板次数）；
    三池缺失时降级回旧扫描并如实标注。300 秒缓存不变。
    """
    now = time.time()
    if _cache["limit"][1] is not None and now - _cache["limit"][0] < 300:
        return _cache["limit"][1]
    out = _limit_watch_pools()
    if out is None:
        out = _limit_watch_scan()
    _cache["limit"] = (now, out)
    return out


def universe_compare():
    """两池回测对比（D-124）：沪深300 成分 vs 无门槛主板全池。

    数据由 scripts/65_universe_compare.py 生成（research_results/universe_compare.json），
    面板只读不算——回测重跑一次要几分钟，不该由页面请求触发。
    """
    p = STORE_DIR / "research_results" / "universe_compare.json"
    if not p.exists():
        return {"ok": False, "note": "尚未生成——先跑 scripts/65_universe_compare.py"}
    try:
        out = json.loads(p.read_text(encoding="utf-8"))
        out["ok"] = True
        return out
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "note": f"读取失败: {e}"}


def regime():
    now = time.time()
    if _cache["regime"][1] is not None and now - _cache["regime"][0] < 600:
        return _cache["regime"][1]
    b = _store.read("daily", "000300__none").set_index("date")["close"].astype(float)
    b.index = pd.to_datetime(b.index)
    b = b.sort_index()
    last = float(b.iloc[-1])
    ma20 = float(b.rolling(20).mean().iloc[-1])
    ma60 = float(b.rolling(60).mean().iloc[-1])
    ma200 = float(b.rolling(200).mean().iloc[-1])
    peak = float(b.iloc[-250:].max())
    out = {"date": str(b.index[-1].date()), "close": last, "ma20": ma20,
           "ma60": ma60, "ma200": ma200,
           "ret20": float(last / b.iloc[-21] - 1),
           "ret60": float(last / b.iloc[-61] - 1),
           "ret120": float(last / b.iloc[-121] - 1),
           "dd": float(last / peak - 1),
           "above20": last > ma20, "above60": last > ma60, "above200": last > ma200,
           "breadth": None}
    try:
        import glob

        import numpy as np
        files = glob.glob(os.path.join(str(STORE_DIR / "market" / "daily"), "*.parquet"))[:200]
        above = tot = 0
        for p in files:
            df = pd.read_parquet(p, columns=["date", "close"])
            if len(df) < 70:
                continue
            c = df["close"].astype(float).sort_index()
            tot += 1
            if c.iloc[-1] > c.rolling(60).mean().iloc[-1]:
                above += 1
        out["breadth"] = above / tot if tot else None
    except Exception:  # noqa: BLE001
        pass
    _cache["regime"] = (now, out)
    return out


def reports(acc):
    if acc not in ALL_ACCOUNTS:
        return []
    d = STORE_DIR / "reports" / acc
    if not d.exists():
        return []
    return sorted([p.stem for p in d.glob("*.md")], reverse=True)


def report_text(acc, date):
    """读日报文本。account 必须在注册表内（含已归档账户，只读历史）、date 必须是
    YYYY-MM-DD——防路径遍历（D-034）。"""
    import re as _re
    if acc not in ALL_ACCOUNTS:
        return "未找到日报（账户不存在）"
    if not _re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(date or "")):
        return "未找到日报（日期非法）"
    p = STORE_DIR / "reports" / acc / f"{date}.md"
    return p.read_text(encoding="utf-8") if p.exists() else "未找到日报"


def calendar_data(month: str = "") -> dict:
    """日历面板数据（D-101）：一个月里每个交易日的完整性一览。

    每天四列状态：行情分区 / 各账户账本快照 / 各账户日报 / 邮件。动机：11-23 的
    19:00 任务未触发，账本快照/日报/邮件整日静默消失，用户翻净值曲线才发现——
    "哪天缺了什么"必须打开控制台一眼可见。邮件取 mail.log（D-101 起记录，
    更早的日期为 null=未知，如实显示不猜）。
    """
    import sqlite3
    now = pd.Timestamp.now()
    m = month or f"{now:%Y-%m}"
    try:
        y, mm = (int(x) for x in m.split("-"))
        first = pd.Timestamp(year=y, month=mm, day=1)
    except Exception:  # noqa: BLE001
        return {"error": f"非法月份 {m!r}（应为 YYYY-MM）"}
    nxt_m = mm + 1 if mm < 12 else 1
    nxt_y = y + (1 if mm == 12 else 0)
    last = pd.Timestamp(year=nxt_y, month=nxt_m, day=1) - pd.Timedelta(days=1)
    cal = pd.to_datetime(
        pd.read_parquet(STORE_DIR / "meta" / "trade_calendar.parquet")["date"])
    trading = {str(d.date()) for d in cal if first <= d <= last}
    market = {p.stem for p in
              (STORE_DIR / "market" / "daily_by_date").glob("*.parquet")}
    accs = []
    snap: dict[str, set] = {}
    rep: dict[str, set] = {}
    try:
        from src.strategies.registry import enabled_accounts as _ea
        for key, cfg in _ea().items():
            accs.append(key)
            con = sqlite3.connect(
                f"file:{STORE_DIR / 'sim' / cfg['ledger']}?mode=ro", uri=True)
            try:
                snap[key] = set(pd.read_sql(
                    "SELECT DISTINCT date FROM account_snapshot", con)["date"])
            finally:
                con.close()
            rep[key] = {q.stem for q in
                        (STORE_DIR / "reports" / cfg["reports"]).glob("*.md")}
    except Exception as e:  # noqa: BLE001
        _log_500('calendar_data', e)
    mail: set = set()
    mail_known = False
    ml = STORE_DIR / "logs" / "mail.log"
    if ml.exists():
        mail_known = True
        for ln in ml.read_text(encoding="utf-8", errors="ignore").splitlines():
            parts = ln.split("\t")
            if parts and parts[0]:
                mail.add(parts[0])
    days = []
    d = first
    while d <= last:
        ds = f"{d:%Y-%m-%d}"
        row = {"date": ds, "trading": ds in trading, "market": ds in market,
               "snap": {k: ds in snap.get(k, set()) for k in accs},
               "report": {k: ds in rep.get(k, set()) for k in accs},
               "mail": (ds in mail) if mail_known else None,
               "future": d > now}
        if row["trading"] and not row["future"] and accs:
            row["complete"] = bool(row["market"]) \
                and all(row["snap"].values()) and all(row["report"].values())
        days.append(row)
        d += pd.Timedelta(days=1)
    past = [r for r in days if r["trading"] and not r["future"]]
    gaps = [r["date"] for r in past if not r.get("complete", True)]
    return {"month": m, "accounts": accs, "first_weekday": int(first.dayofweek),
            "days": days, "mail_known": mail_known,
            "summary": {"trading": len(past), "complete": len(past) - len(gaps),
                        "gaps": gaps}}


def day_detail(date: str) -> dict:
    """某交易日的账户全景（D-103）：全部账户（含归档）净值/当日收益/持仓/成交/日报。

    日历面板点选某天后展示：值取自账本快照（按当日收盘价），当日成交取
    trade_log（fill_date=当日），日报取 reports/<账户>/<当日>.md。缺快照的
    账户如实显示缺口（nav=None）——点缺口日能看到"那天什么都没跑"；D-128 起
    归档账户仍可查历史，带 `archived` 标记，不会被误报为当日缺口。
    """
    import re as _re
    import sqlite3
    if not _re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(date or "")):
        return {"error": "日期非法（应为 YYYY-MM-DD）"}
    cal = pd.to_datetime(
        pd.read_parquet(STORE_DIR / "meta" / "trade_calendar.parquet")["date"])
    out = {"date": date, "trading": pd.Timestamp(date) in set(cal),
           "market": (STORE_DIR / "market" / "daily_by_date" / f"{date}.parquet").exists(),
           "accounts": []}
    try:
        accs = all_accounts()
    except Exception:  # noqa: BLE001
        accs = {}
    for key, cfg in accs.items():
        archived_at = cfg.get("archived_at")
        is_archived = (not cfg.get("enabled")
                       and (not archived_at or date >= archived_at))
        entry = {"key": key, "label": cfg["label"], "group": cfg["group"], "nav": None,
                 "archived": bool(is_archived), "archived_at": archived_at}
        db = STORE_DIR / "sim" / cfg["ledger"]
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            snap = pd.read_sql("SELECT date, cash, market_value, total_nav "
                               "FROM account_snapshot ORDER BY date", con)
            row = snap[snap["date"] == date]
            if len(row):
                r = row.iloc[0]
                prior = snap[snap["date"] < date]
                prev_nav = float(prior["total_nav"].iloc[-1]) if len(prior) else None
                base = float(snap["total_nav"].iloc[0]) if len(snap) else None
                nav = float(r["total_nav"])
                entry.update({"cash": float(r["cash"]),
                                "mv": float(r["market_value"]), "nav": nav,
                                "day_ret": (nav / prev_nav - 1.0) if prev_nav else None,
                                "cum_ret": (nav / base - 1.0) if base else None})
                pos = pd.read_sql("SELECT symbol, shares, close, weight FROM positions "
                                  "WHERE date = ? ORDER BY weight DESC", con,
                                  params=(date,))
                pct: list = []
                if len(prior):
                    prev_d = str(prior["date"].iloc[-1])
                    pp = pd.read_sql("SELECT symbol, close FROM positions WHERE date = ?",
                                      con, params=(prev_d,))
                    pm = {str(s): float(c) for s, c in
                          zip(pp["symbol"], pp["close"], strict=False)}
                    pct = [((float(c) / pm[str(s)] - 1.0)
                            if str(s) in pm and pm[str(s)] else None)
                           for s, c in zip(pos["symbol"], pos["close"], strict=False)]
                entry["positions"] = [
                    {"symbol": str(t.symbol), "shares": float(t.shares),
                     "close": (float(t.close) if pd.notna(t.close) else None),
                     "weight": (float(t.weight) if pd.notna(t.weight) else None),
                     "pct": p}
                    for t, p in zip(pos.itertuples(index=False), pct, strict=False)] if len(pos) else []
                entry["n_pos"] = int(len(pos))
                fills = pd.read_sql("SELECT symbol, side, qty, price, status FROM trade_log "
                                    "WHERE fill_date = ? ORDER BY id", con,
                                    params=(date,))
                entry["fills"] = [
                    {"symbol": str(t.symbol), "side": str(t.side),
                     "qty": float(t.qty), "price": float(t.price),
                     "status": str(t.status)}
                    for t in fills.itertuples(index=False)] if len(fills) else []
            con.close()
        except Exception as e:  # noqa: BLE001
            entry["err"] = str(e)[:80]
        rp = STORE_DIR / "reports" / cfg["reports"] / f"{date}.md"
        entry["report"] = rp.read_text(encoding="utf-8") if rp.exists() else None
        out["accounts"].append(entry)
    ml = STORE_DIR / "logs" / "mail.log"
    if ml.exists():
        out["mail"] = any(ln.split("\t")[0] == date
                          for ln in ml.read_text(
                              encoding="utf-8", errors="ignore").splitlines())
    return out


def _job_cmd(name: str) -> list:
    """任务名 -> 命令行。D-045：把"只更新行情"和"跑完整每日流程（含发信）"分开。"""
    py = sys.executable
    daily = [py, str(ROOT / "scripts" / "10_daily_run.py")]
    update = [py, str(ROOT / "scripts" / "02b_update_pit.py")]
    return {
        # 只更新行情（手动「更新行情」用；不发信、不跑流水线）
        # D-090：跳过 5 分钟线——那一段要 10~40 分钟并**一直占着 .pipeline.lock**，
        # 会把 19:00 的任务计划挡在门外（2026-11-18 18:36 的手动更新就这样挡掉了当天日报）。
        "update": update + ["--skip-minute"],
        # 只补 5 分钟线（可选任务；同样与 19:00 任务链互斥）
        "minute": update + ["--minute-only"],
        # 完整每日流程：更新行情 + 启用账户流水线 + 合并日报邮件（自动链用）
        # 分钟线已挪到 10_daily_run 的邮件之后（D-090），不再拖慢发信
        "daily": daily,
        # 数据已是最新，只补流水线 + 合并日报邮件（自动链用）
        "report": daily + ["--skip-update"],
        # 手动「跑流水线」：不发信（避免手动调试惊动收件箱）
        "pipeline": daily + ["--skip-update", "--no-push"],
    }.get(name, daily + ["--skip-update", "--no-push"])


def start_job(name):
    with _job_lock:                                   # R3-21：双击竞态
        if _job["proc"] is not None and _job["proc"].poll() is None:
            return {"ok": False, "msg": f"已有任务在跑：{_job['name']}"}
        import subprocess
        cmd = _job_cmd(name)
        LOG.parent.mkdir(parents=True, exist_ok=True)
        f = open(LOG, "a", encoding="utf-8")
        f.write(chr(10) + "===== " + time.strftime('%Y-%m-%d %H:%M:%S') + " " + name + " =====")
        f.flush()
        # 子进程强制 UTF-8：否则它按 GBK 写进 UTF-8 日志文件，面板里全是乱码
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        _job["proc"] = subprocess.Popen(cmd, cwd=str(ROOT), stdout=f, stderr=f, env=env)
        _job["name"] = name
        return {"ok": True, "msg": f"已启动：{name}"}


def job_status():
    p = _job["proc"]
    busy = _job["busy"]
    running = bool(busy) or (p is not None and p.poll() is None)
    tail = ""
    if LOG.exists():
        lines = LOG.read_text(encoding="utf-8", errors="ignore").splitlines()
        tail = "\n".join(lines[-25:])
    return {"running": running, "name": busy or _job["name"], "log": tail}


def _missing_days(ttl: int = 60) -> list:
    """本地日线"整天缺失"的交易日（D-080）。/api/freshness 每 15 秒被轮询一次，
    所以带 60 秒 TTL——够快，也不会把 2878 个分区的目录扫成瓶颈。"""
    now = time.time()
    hit = _cache.get("holes")
    if hit and now - hit[0] < ttl:
        return hit[1]
    from src.data.snapshot import missing_trade_days
    holes = missing_trade_days(_store)
    _cache["holes"] = (now, holes)
    return holes


def freshness_info():
    try:
        f = data_freshness(_store)
        f["missing_reports"] = _report_missing(f.get("last_closed"))
        try:
            f["missing_days"] = _missing_days()
            if f["missing_days"]:
                # 中间整天缺失 = 没更新到最新（最新日期看着对，洞在序列中间）
                f["stale"] = True
        except Exception as e:  # noqa: BLE001
            f["missing_days"] = []
            f["gap_error"] = str(e)
        ts = _state().get("last_auto_update")
        f["last_auto"] = time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else None
        return f
    except Exception as e:  # noqa: BLE001
        return {"error": str(e), "stale": True}


def ops(acc, limit=14):
    conn = _db(acc)
    if conn is None:
        return []
    try:
        df = pd.read_sql_query(
            "SELECT date,action,status,summary FROM daily_ops ORDER BY date DESC LIMIT ?",
            conn, params=(limit,))
        return df.to_dict("records")
    except Exception:  # noqa: BLE001
        return []
    finally:
        conn.close()


def _holes_now() -> list:
    """当前"整天缺失"的交易日（重新检测，不吃 60 秒缓存）。检测失败返回空：
    检测本身出问题不应该挡住行情更新。"""
    try:
        return _missing_days(ttl=0)
    except Exception as e:  # noqa: BLE001
        _note(f"[gap] 缺失交易日检查失败（不影响快照）：{e}")
        return []


def _gap_repair(auto: bool, holes: list) -> bool:
    """漏跑交易日 → 启动"区间重抓"（快照只能写最近一个收盘日，补不了历史）。

    自动链跑完整每日流程（重抓 + 启用账户流水线 + 合并日报），手动点「更新行情」
    只补行情不发信（与两个按钮原本的语义一致）。返回任务是否真的启动了。
    """
    span = holes[0] if len(holes) == 1 else f"{holes[0]} … {holes[-1]}"
    act = ("完整每日流程（区间重抓 + 流水线 + 日报邮件）" if auto
           else "区间重抓（02b，只补行情不发信）")
    _note(f"[gap] 本地日线整天缺失 {len(holes)} 个交易日（{span}）→ 启动{act}")
    jr = start_job("daily" if auto else "update")
    if not jr.get("ok"):
        _note(f"[gap] 补齐任务未启动：{jr.get('msg')}")
        return False
    return True


def _note_pending_reports(day: str | None) -> None:
    """行情已到位但当日日报/邮件还没生成 → 明确告诉用户点哪里（D-045：手动更新不发信）。"""
    if not day:
        return
    miss = _report_missing(day)
    if miss:
        _note(f"[spot] 行情已到 {day}，但 {day} 的日报/邮件还没生成（{'/'.join(miss)}）"
              f"→ 点「跑流水线」即可补（下次打开控制台也会自动补）")


def _spot_work(auto=False):
    """先更新指数（基准），再快照股票；失败则回退 baostock 补齐。

    auto=True（打开服务触发的自动链，D-045）时顺带把当日日报+邮件补齐：
      - 快照成功 → 当日日报缺失则只跑流水线+发信（report）
      - 快照失败 → 跑完整每日流程（更新行情+流水线+发信，daily）
    手动点「更新行情」auto=False：只更新行情，不发信（保持原行为）。

    D-080：① 落库日期交给 snapshot_date（开盘前=上一个交易日，凌晨补跑才拉得到昨天）；
           ② 日期为 None（盘中）时不写任何文件——旧实现先 update_indexes 再判日期，
              会把指数推到个股前面，留下"指数有一天、个股没有"的假象；
           ③ 快照写完后若本地**仍有**整天缺失的交易日（快照刚补上的那天不算），
              只能靠区间重抓补——纯增量永远看不到中间的洞。
    D-081：自动链**没干成任何事**时不占用 60 分钟节流窗口（此前一次失败的空跑会把
           下一次打开也挡住，用户 2026-11-10 02:03 就卡在这里，邮件因此没发出）；
           手动更新完成后若当日日报仍缺，日志明确提示"点跑流水线"。
    """
    from src.data.snapshot import snapshot_date, update_indexes
    did = False                       # 这次自动链是否真的推进了（决定要不要占节流窗口）
    try:
        d0 = snapshot_date(_store)
        if d0 is None:
            # 交易日 09:15~15:00：快照是盘中价，落库会污染收盘价
            holes = _holes_now()
            if holes:
                _note(f"[gap] 本地日线整天缺失 {len(holes)} 个交易日（{holes[0]} 起），"
                      f"当前盘中不落库 → 收盘后再打开会自动补齐")
            else:
                _note("[spot] 交易日盘中（09:15~15:00）不落库；收盘后再打开会自动更新")
            return
        # 深检修复（2026-11-22）：直写仓库的段落与 19:00 流水线互斥。此前锁体系
        # 只覆盖 02b/08/10/29 的进程入口，本线程绕过锁直接 upsert 全池 + 注册表 +
        # 按日分区——与计划任务并发写同一批文件（注册表丢条目 D-059 实测发生过）。
        # 子进程任务（daily/report/update）自己会拿同一把锁，所以拿锁范围只包住
        # 指数+快照两段直写，启动子进程前必须先释放。
        from src.live.proclock import try_lock as _try_lock
        lock_f = _try_lock(STORE_DIR / "sim" / ".pipeline.lock")
        if lock_f is None:
            _note("[spot] 流水线/更新实例在跑（19:00 任务或手动触发）——"
                  "快照更新让路跳过，待其结束后再打开自动补")
            return
        try:
            try:
                update_indexes(_store)
            except Exception as e:  # noqa: BLE001
                _note(f"[index] 基准指数更新失败（不影响个股快照）：{e}")
            fed = None
            try:
                r = update_spot_snapshot(_store)
                if r.get("ok"):
                    fed = r.get("date")
                elif r.get("kind") == "intraday":
                    _note("[spot] 盘中，收盘前不落库；收盘后再打开会自动更新")
                    return
            except Exception as e:  # noqa: BLE001
                _note(f"[spot] 东财快照源不可用（{e}），自动改用 baostock 逐只补齐")
        finally:
            lock_f.close()
        # 快照会补上"最近那一个"收盘日，所以必须在写完之后再检测一次
        holes = _holes_now()
        if holes:
            did = _gap_repair(auto, holes)
            if not auto:
                _note("[spot] 补齐只更新行情、不发信；完成后要日报/邮件请点「跑流水线」")
            return
        if not auto:
            if fed:
                _note_pending_reports(fed)
                return
            jr = start_job("update")
            did = bool(jr.get("ok"))
            if not jr.get("ok"):
                _note(f"[spot] 快照未取到数据，且补齐任务未启动：{jr.get('msg')}")
            return
        # ---- 自动链：把当日日报/邮件也补齐 ----
        if fed:
            miss = _report_missing(fed)
            if miss:
                _note(f"[auto] 行情已更新到 {fed}，但日报缺失（{'/'.join(miss)}）"
                      f"→ 跑流水线并合并发信")
                _set_state(last_report_update=time.time())
                did = bool(start_job("report").get("ok"))
            else:
                _note("[auto] 行情已更新且当日日报齐全，无需再跑流水线")
        else:
            _note("[auto] 快照不可用 → 跑完整每日流程（更新行情 + 启用账户流水线 + 合并日报邮件）")
            did = bool(start_job("daily").get("ok"))
    finally:
        _job["busy"] = None
        if auto and not did:
            # 什么也没推进（盘中/源不可用且无洞/已是最新）→ 归还节流窗口：
            # 否则这次"空跑"会把下一次打开也按 60 分钟挡住，用户只能手动点。
            _set_state(last_auto_update=0)


def start_spot_update(auto=False):
    with _job_lock:                                   # 防止连点开出一堆线程
        running = (_job["proc"] is not None and _job["proc"].poll() is None)
        if _job["busy"] or running:
            return {"ok": False, "msg": f"已有任务在跑：{_job['busy'] or _job['name']}"}
        _job["busy"] = "spot"
    threading.Thread(target=_spot_work, args=(auto,), daemon=True).start()
    return {"ok": True, "msg": "已开始检查并更新行情（快照优先，失败自动回退 baostock）"}


def auto_update_on_start():
    """打开服务时的自动链（D-045）：记启动时间戳 + 节流，别一天开几次就跑几次。"""
    try:
        f = freshness_info()
        day = f.get("last_closed")
        stale = bool(f.get("stale"))
        miss = f.get("missing_reports") or []
        holes = f.get("missing_days") or []
        _log_start(event="startup", stale=stale, up_to_date=f.get("up_to_date"),
                   sample=f.get("sample"), last_closed=day, missing_reports=miss,
                   missing_days=holes)
        now = time.time()
        st = _state()
        if stale:
            last = float(st.get("last_auto_update") or 0)
            left = AUTO_UPDATE_COOLDOWN - (now - last)
            if last and left > 0:
                more = (f"；另有 {len(holes)} 个交易日整天缺失（{holes[0]} 起）" if holes else "")
                _note(f"[startup] 距上次自动更新仅 {int((now - last) / 60)} 分钟，本次跳过"
                      f"（{int(left / 60)} 分钟后才会再自动补；急用请点「更新行情」）{more}")
                _log_start(event="skip-cooldown", reason="stale",
                           minutes=int((now - last) / 60))
                return
            _set_state(last_auto_update=now)
            _log_start(event="auto-update")
            start_spot_update(auto=True)
            return
        if miss:
            last = float(st.get("last_report_update") or 0)
            left = AUTO_REPORT_COOLDOWN - (now - last)
            if last and left > 0:
                _note(f"[startup] {day} 日报缺失（{'/'.join(miss)}），但 {int((now - last) / 60)} "
                      f"分钟前刚补过，本次跳过（{int(left / 60)} 分钟后重试）")
                _log_start(event="skip-cooldown", reason="report", missing_reports=miss)
                return
            _set_state(last_report_update=now)
            _note(f"[startup] 数据已最新，但 {day} 的日报缺失（{'/'.join(miss)}）"
                  f"→ 跑流水线并合并发信")
            _log_start(event="catch-up-report", missing_reports=miss)
            start_job("report")
            return
        _note(f"[startup] 数据已最新（{f.get('up_to_date')}/{f.get('sample')}）、"
              f"当日日报齐全，无需后台任务")
        _log_start(event="nothing-to-do")
    except Exception as e:  # noqa: BLE001
        _note(f"[startup] 自动检查失败（不影响使用）：{e}")


PAGE = ""  # 旧内嵌页面已移除（dist 随 git 提交，见 D-034）


LOGIN_PAGE = """<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">
<title>QuantDex 控制台 · 登录</title><style>
body{margin:0;font-family:"Microsoft YaHei",system-ui;background:#0f172a;color:#e2e8f0;
     display:flex;align-items:center;justify-content:center;min-height:100vh}
.box{background:#1e293b;border:1px solid #334155;border-radius:16px;padding:34px 38px;width:320px}
h1{font-size:18px;margin:0 0 6px}.sub{color:#64748b;font-size:12px;margin-bottom:20px}
input{width:100%;box-sizing:border-box;padding:10px 12px;margin-bottom:12px;border:1px solid #334155;
      border-radius:8px;background:#0f172a;color:#e2e8f0;font-size:14px}
input:focus{outline:none;border-color:#38bdf8}
button{width:100%;padding:11px;border:0;border-radius:8px;background:#2563eb;color:#fff;
       font-size:14px;cursor:pointer}button:hover{background:#1d4ed8}
#msg{color:#f87171;font-size:12px;min-height:18px;margin-top:10px;text-align:center}
</style></head><body><div class="box">
<h1>QuantDex 控制台</h1><div class="sub">本机私有工具 · 请登录（D-037）</div>
<input id="u" placeholder="账号" autocomplete="username">
<input id="p" type="password" placeholder="密码" autocomplete="current-password">
<button onclick="go()">登 录</button><div id="msg"></div></div>
<script>
async function go(){
  const r=await fetch('/api/login',{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({user:u.value,pass:p.value})});
  if(r.ok){location.reload()}else{msg.textContent=(await r.json()).msg||'登录失败'}
}
p.addEventListener('keydown',e=>{if(e.key==='Enter')go()});
</script></body></html>"""


# ---------------------------------------------------------------- 路由表
# 深检重构（2026-11-23）：do_GET/do_POST 的 30+ 段 if u.path == ... 链改为声明式
# 路由表——加端点 = 这里一行 + 一个处理函数，不再碰 Handler；参数提取集中在
# _qparam/_acc（垃圾参数 → 400 而非 500）。保持零依赖（纯标准库），不上框架。
class _BadParam(ValueError):
    """query 参数解析失败 → HTTP 400（区别于处理逻辑异常的 500）。"""


def _qparam(q: dict, name: str, default: str, cast=None):
    """取 query 参数（parse_qs 产出 {k: [v, ...]}）；cast 失败抛 _BadParam。"""
    vals = q.get(name)
    raw = vals[0] if vals else default
    if cast is None:
        return raw
    try:
        return cast(raw)
    except (TypeError, ValueError):
        raise _BadParam(f"参数 {name}={raw!r} 非法") from None


def _acc(q: dict, default: str | None = None) -> str:
    return q.get("account", [default or default_account()])[0]


# path -> 处理器(parse_qs 后的 query dict) -> 可 JSON 化 payload（统一 200 返回）
_GET_ROUTES: dict = {
    "/api/overview":         lambda q: overview(_acc(q)),
    "/api/nav_history":      lambda q: nav_history(_acc(q)),
    "/api/trades":           lambda q: trades(_acc(q), _qparam(q, "limit", "30", cast=int)),
    "/api/backtest":         lambda q: backtest(_acc(q), _qparam(q, "universe", "mainboard")),
    "/api/rebalance_diff":   lambda q: rebalance_diff(_acc(q)),
    "/api/fees":             lambda q: fees(_acc(q)),
    "/api/factors":          lambda q: factor_view(_acc(q)),
    "/api/strategy_outlook": lambda q: strategy_outlook(_acc(q)),
    "/api/candidates":       lambda q: candidates(_acc(q)),
    "/api/preflight":        lambda q: preflight_check(_qparam(q, "L", "20000", cast=float)),
    "/api/school":           lambda q: school_data(),
    "/api/research":         lambda q: research_list(),
    "/api/research_detail":  lambda q: research_detail(_qparam(q, "name", "")),
    "/api/strategies":       lambda q: {"default": default_account(), "accounts": [
        {"key": k, "label": v["label"], "strategy": v["group"]}
        for k, v in ACCOUNTS.items()]},
    "/api/position_alerts":  lambda q: position_alerts(_acc(q)),
    "/api/positions":        lambda q: {"rows": positions(_acc(q))},
    "/api/orders":           lambda q: {"rows": orders(_acc(q))},
    "/api/lookup":           lambda q: symbol_lookup(_qparam(q, "symbol", "")),
    "/api/kline":            lambda q: kline(_qparam(q, "symbol", ""), _acc(q),
                                             _qparam(q, "days", "250", cast=int)),
    "/api/limit_watch":      lambda q: limit_watch(),
    "/api/regime":           lambda q: regime(),
    "/api/universe_compare": lambda q: universe_compare(),
    "/api/reports":          lambda q: {"dates": reports(_acc(q))},
    "/api/calendar":        lambda q: calendar_data(_qparam(q, "month", "")),
    "/api/day_detail":     lambda q: day_detail(_qparam(q, "date", "")),
    "/api/report":           lambda q: {"text": report_text(_acc(q),
                                                            _qparam(q, "date", ""))},
    "/api/run/status":       lambda q: job_status(),
    "/api/freshness":        lambda q: freshness_info(),
    "/api/ops":              lambda q: {"rows": ops(_acc(q))},
}


# POST 处理器：签名 (self, body) -> payload；审计副作用写在各自处理器里
# （/api/run、/api/update 无条件审计，orders/* 仅成功时审计——与旧分支语义一致）
def _post_cancel(self, body):
    r = cancel_order(body.get("account") or default_account(), body.get("id"))
    if r.get("ok"):
        self._audit("cancel", f"{body.get('account')} #{body.get('id')}")
    return r


def _post_cancel_batch(self, body):
    all_pending = bool(body.get("all_pending"))
    r = cancel_orders_bulk(body.get("account") or default_account(),
                           max_amount=body.get("max_amount"), ids=body.get("ids"),
                           all_pending=all_pending)
    if r.get("ok") or all_pending:
        self._audit("cancel_batch",
                    f"{body.get('account')} all={int(all_pending)} "
                    f"n={r.get('n')} pending_before={r.get('pending_before')} "
                    f"pending_after={r.get('pending_after')} "
                    f"max_amount={body.get('max_amount')}")
    return r


def _post_add_order(self, body):
    r = add_order(body.get("account") or default_account(),
                  body.get("symbol", ""), body.get("side", "buy"),
                  body.get("qty", 0), body.get("price"))
    if r.get("ok"):
        self._audit("add_order",
                    f"{body.get('account')} {body.get('symbol')} "
                    f"{body.get('side')} {body.get('qty')}")
    return r


def _post_run(self, body):
    self._audit("run_job", body.get("job", "pipeline"))
    return start_job(body.get("job", "pipeline"))


def _post_update(self, body):
    self._audit("run_job", "spot_update")
    return start_spot_update()


_POST_ROUTES: dict = {
    "/api/orders/cancel":       _post_cancel,
    "/api/orders/cancel_batch": _post_cancel_batch,
    "/api/orders/add":          _post_add_order,
    "/api/run":                 _post_run,
    "/api/update":              _post_update,
}


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, obj, ctype="application/json; charset=utf-8",
              cache=None, cookie=None):
        body = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if cache:
            self.send_header("Cache-Control", cache)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        renew = getattr(self, "_renew_cookie", None)      # D-105 滑动续期
        if renew:
            self.send_header("Set-Cookie", renew)
        self.end_headers()
        self.wfile.write(body)

    def _authed(self) -> bool:
        c = self.headers.get("Cookie", "")
        if "qd_session=" not in c:
            return False
        tok = c.split("qd_session=", 1)[1].split(";", 1)[0].strip()
        ok = _check_token(tok)
        # D-105 滑动续期：token 有效但 24h 内到期 → 顺手换发新 7 天 token。
        # 控制台是"常年开着的标签页"，固定 TTL 会在第 7 天突然全体 401（2026-11-25
        # 实录：更新行情 401，页面还停在 SPA 里、没有任何回登录的路径）。
        if ok:
            try:
                exp = int(tok.split(".", 1)[0])
                if exp - time.time() < 24 * 3600:
                    self._renew_cookie = (f"qd_session={_make_token()};"
                                          f" Max-Age={SESSION_TTL}; Path=/")
            except Exception:  # noqa: BLE001
                pass
        return ok

    def _audit(self, action: str, detail: str = "") -> None:
        AUDIT.parent.mkdir(parents=True, exist_ok=True)
        with AUDIT.open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} "
                    f"{self.client_address[0]} {action} {detail}" + chr(10))  # newline

    def do_GET(self):
        u = urlparse(self.path)
        if not self._authed():
            if u.path.startswith("/api/"):
                return self._send(401, {"authed": False})
            return self._send(200, LOGIN_PAGE.encode("utf-8"),
                              "text/html; charset=utf-8", cache="no-cache")
        try:
            if u.path in ("/", "/index.html"):
                static = _serve_static("index.html")
                if static:
                    # 入口页不缓存：保证发版后刷新即得新版（assets 文件名带哈希可长缓存）
                    return self._send(200, static[0], static[1], cache="no-cache")
                return self._send(503, "前端未构建：请运行 cd frontend && npm run build".encode(),
                                  "text/plain; charset=utf-8")
            if not u.path.startswith("/api/"):
                static = _serve_static(u.path)      # /assets/*.js|css 等前端产物
                if static:
                    return self._send(200, static[0], static[1],
                                       cache="public, max-age=604800")
            handler = _GET_ROUTES.get(u.path)
            if handler is None:
                return self._send(404, {"err": "not found"})
            return self._send(200, handler(parse_qs(u.query)))
        except _BadParam as e:                      # 垃圾 query 参数 → 400（原为 500）
            return self._send(400, {"err": str(e)})
        except Exception as e:  # noqa: BLE001
            _log_500(self.path, e)          # D-085：500 必须留痕
            return self._send(500, {"err": str(e)})

    def do_POST(self):
        u = urlparse(self.path)
        # 防 CSRF（D-034）：表单/simple request 的 Content-Type 不是 application/json；
        # 跨站 JSON 请求需预检（本服务不回 CORS 头即被拦）。Origin 若存在必须同源。
        ctype = self.headers.get("Content-Type", "")
        origin = self.headers.get("Origin") or self.headers.get("Referer") or ""
        if not ctype.split(";")[0].strip() == "application/json":
            return self._send(403, {"err": "forbidden: Content-Type 必须为 application/json"})
        if origin:
            from urllib.parse import urlparse as _up
            if _up(origin).netloc not in ALLOWED_ORIGINS:   # R3-18：精确比对防前缀绕过
                return self._send(403, {"err": "forbidden: 跨源请求被拒绝"})
        n = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
        except json.JSONDecodeError:                # 深检补强：坏 JSON 原为无响应断连
            return self._send(400, {"err": "请求体不是合法 JSON"})
        if u.path == "/api/login":
            if _verify_login(str(body.get("user", "")), str(body.get("pass", ""))):
                _LOGIN_FAILS["n"] = 0
                self._audit("login", "ok")
                ck = (f"qd_session={_make_token()}; HttpOnly; SameSite=Strict; "
                      f"Max-Age={SESSION_TTL}; Path=/")
                return self._send(200, {"ok": True}, cookie=ck)
            _LOGIN_FAILS["n"] += 1
            if _LOGIN_FAILS["n"] >= 5:
                # 深检补强（2026-11-22）：本机服务此前对登录失败零节流，本机任意
                # 进程可无限速爆破 10 位密码。递增延时（ThreadingHTTPServer 每个
                # 请求独立线程，sleep 只拖慢攻击者自己的请求）。
                time.sleep(min(1.0 * (_LOGIN_FAILS["n"] - 4), 10.0))
            self._audit("login", "FAIL")
            return self._send(401, {"ok": False, "msg": "账号或密码错误"})
        if u.path == "/api/logout":
            ck = "qd_session=; HttpOnly; Max-Age=0; Path=/"
            return self._send(200, {"ok": True}, cookie=ck)
        if not self._authed():
            return self._send(401, {"authed": False})
        handler = _POST_ROUTES.get(u.path)
        if handler is None:
            return self._send(404, {"err": "not found"})
        try:
            return self._send(200, handler(self, body))
        except Exception as e:  # noqa: BLE001
            _log_500(self.path, e)          # D-085：500 必须留痕
            return self._send(500, {"err": str(e)})

    def log_message(self, *args):  # 静默
        pass


class Server(ThreadingHTTPServer):
    """浏览器关页/刷新/取消请求会 RST 连接，属正常现象——不打印整段 traceback。"""
    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def main():
    # 单实例：Windows 的 SO_REUSEADDR 允许"重复绑定"同一端口——旧实例还活着时，
    # 新实例会静默绑定成功但永远收不到连接，于是"改了代码没生效 / 重启了还在报错"。
    # 用跨进程文件锁挡住，并把话说清楚（锁随进程退出由 OS 释放，无陈旧锁）。
    from src.live.proclock import try_lock
    global _instance_lock
    _instance_lock = try_lock(STORE_DIR / "logs" / "webapp.lock")
    if _instance_lock is None:
        print("[启动失败] 已经有一个控制台在跑（webapp.lock 被占用），本实例不启动。")
        print("  关掉那个窗口即可；若窗口已关、进程还在：")
        print("    PowerShell: Get-Process python | Stop-Process -Force")
        raise SystemExit(3)
    try:
        srv = Server((HOST, PORT), Handler)
    except OSError as e:
        print(f"[启动失败] 端口 {PORT} 绑定不上：{e}")
        print("  多半被别的程序占着，换端口或先结束占用它的进程。")
        raise SystemExit(3) from e
    _rotate_log()                                  # 运行日志按大小轮转，防无限长
    threading.Thread(target=auto_update_on_start, daemon=True).start()
    print(f"QuantDex 控制台: http://{HOST}:{PORT}  （也可用 http://localhost:{PORT}）")
    print("（Ctrl+C 退出）启动后自动检查：行情过期→先快照、失败回退 baostock；"
          "当日日报缺失→补跑流水线并发邮件")
    print(f"（每次启动记一行：{START_LOG} ；重复启动 60 分钟内不会重复跑更新）")
    srv.serve_forever()


if __name__ == "__main__":
    main()
