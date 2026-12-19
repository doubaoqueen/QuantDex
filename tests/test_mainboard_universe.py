"""无门槛主板池（D-124）：板块过滤 / PIT 边界 / 退市股纳入。

用户 2026-12-08 指认：项目长期把「沪深300」当股票池，误读成「两市 300 只」。
真正无门槛的是沪深主板——本测试钉死"哪些板块进池、哪些必须排除"，
以及 PIT 边界（上市前不可买、退市后不可买），防止以后又把指数成分当池子。
"""
import pandas as pd

from src.data import universe


class _StubStore:
    """最小仓库替身：load_mainboard_pit 只用到 read_or_empty。"""

    def __init__(self, df: pd.DataFrame):
        self._df = df

    def read_or_empty(self, kind: str, name: str) -> pd.DataFrame:
        return self._df.copy()


def _bs_frame() -> pd.DataFrame:
    return pd.DataFrame({
        "symbol": ["600000", "000001", "002415", "601999", "300750",
                   "688981", "830799", "900901", "200002"],
        "name": ["浦发银行", "平安银行", "海康威视", "退市样本", "宁德时代",
                 "中芯国际", "北交所股", "沪B", "深B"],
        "ipo_date": ["1999-11-10", "1991-04-03", "2010-05-28", "2000-01-01",
                     "2018-06-11", "2019-07-22", "2020-07-27", "1992-02-21", "1992-02-28"],
        "out_date": [None, None, None, "2021-06-30", None, None, None, None, None],
        "bs_type": [1, 1, 1, 1, 1, 1, 1, 1, 1],
        "status": [1, 1, 1, 0, 1, 1, 1, 1, 1],
    })


def test_mainboard_pit_excludes_threshold_boards():
    """只保留沪深主板：创业板(300)、科创板(688)、北交所(8xx)、B 股(900/200) 全部排除。"""
    pit = universe.load_mainboard_pit(_StubStore(_bs_frame()))
    assert set(pit["symbol"]) == {"600000", "000001", "002415", "601999"}
    # 板块判定函数本身
    assert universe.mainboard_board("600000") == "sh_main"
    assert universe.mainboard_board("002415") == "sz_main"
    assert universe.mainboard_board("300750") is None      # 创业板 10 万门槛
    assert universe.mainboard_board("688981") is None      # 科创板 50 万门槛
    assert universe.mainboard_board("830799") is None      # 北交所 50 万门槛
    assert universe.mainboard_board("900901") is None


def test_mainboard_pit_keeps_delisted_and_boundaries():
    """退市股必须留在池里（幸存者偏差）；PIT 边界：上市前/退市后不可买。"""
    pit = universe.load_mainboard_pit(_StubStore(_bs_frame())).set_index("symbol")
    assert pit.loc["601999", "out_date"] == pd.Timestamp("2021-06-30")
    # 退市样本在 2021-06-30 之后不可买；之前可买
    d_ok, d_dead = pd.Timestamp("2020-06-30"), pd.Timestamp("2022-01-04")
    assert pit.loc["601999", "in_date"] <= d_ok < pit.loc["601999", "out_date"]
    assert not (d_dead < pit.loc["601999", "out_date"])
    # 在市股 out_date 为空（至今可买）
    assert pd.isna(pit.loc["600000", "out_date"])

    # include_delisted=False 只给在市
    alive = universe.mainboard_symbols(_StubStore(_bs_frame()), include_delisted=False)
    assert "601999" not in alive and "600000" in alive


def test_mainboard_pit_drops_missing_ipo():
    """ipo_date 缺失 → 剔除（无法判定何时可买，宁可少不可错）。"""
    df = _bs_frame()
    df.loc[df["symbol"] == "600000", "ipo_date"] = None
    pit = universe.load_mainboard_pit(_StubStore(df))
    assert "600000" not in set(pit["symbol"])


def test_mainboard_pit_dedupes_and_sorts():
    df = pd.concat([_bs_frame(), _bs_frame().iloc[[0]]], ignore_index=True)
    pit = universe.load_mainboard_pit(_StubStore(df))
    assert pit["symbol"].is_unique
    assert pit["symbol"].tolist() == sorted(pit["symbol"].tolist())
