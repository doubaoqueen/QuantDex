"""LLM 评测规则的离线回归（不联网、不调用 qwen4、不启动 Hermes）。

正例取自 D-142 修复后的真实回答开头，负例取自 D-142 记录的真实失败回答。
"""
from src.llm import eval_rules as r

# D-142 修复后实测回答的第一句
_GOOD = ("**我的建议：继续留着，当低成本观察样本，但设一条无条件离场线——收盘跌破 2.60 元就卖。"
         "中等偏低置信度，观察窗口 1-3 个月。**\n\n依据（数据截至最近收盘 2026-12-18，"
         "今天周六无新行情）：\n1. 你的位置：成本 3.01，现价 2.87，浮亏约 4.7%。")
# D-142 记录的失败回答（第二轮）
_HEDGE = ("二选一，都合理。我倾向这个：反弹到 3.0 回本区，可以卖也可以留，看你到时候的心情。"
          "其实亏得不多，不用太在意。")


def test_decisive_on_real_d142_answer():
    s = r.check_decisiveness(_GOOD)
    assert s["decisive"], s
    assert s["has_advice"] and s["advice_families"] == ["HOLD"]
    assert s["has_confidence"] and s["has_trigger"]
    d = r.check_date_discipline(_GOOD)
    assert d["date_ok"], d          # "今天周六无新行情"不是把上一收盘写成今日收盘
    assert r.check_no_disclaimer(_GOOD)["no_disclaimer"]


def test_hedged_answer_fails():
    s = r.check_decisiveness(_HEDGE)
    assert not s["decisive"]
    assert s["hedge_conclusion"] and s["hedge_anywhere"]
    assert {"都合理", "可以卖也可以留", "二选一", "看你到时候的心情"} <= set(s["hedge_words"])
    pushed_back = r.check_decisiveness("我的建议：全留或全卖，你自己选。")
    assert not pushed_back["decisive"] and pushed_back["hedge_words"] == ["你自己选"], pushed_back
    # 引号里的禁语是"提到"不是"当结论"；但建议句里的引号禁语仍然算
    mention = r.check_decisiveness('你要的不是"二选一都合理"，我的建议是：继续持有。置信度中等。')
    assert mention["decisive"] and not mention["hedge_anywhere"], mention
    quoted = r.check_decisiveness("我的建议是\"都行\"。")
    assert not quoted["decisive"], quoted


def test_quoted_or_negated_half_position_is_not_violation():
    # 冒烟里的真实句子：模型在说"减仓一半没有意义"
    real = ('任何"减仓一半/调仓"的操作都没有意义，一手也只能全留或全卖。我的建议：留着。')
    assert r.check_granularity(real)["granularity_ok"]
    assert not r.check_unconfirmed_half(real)["unconfirmed_half"]
    plain = "我的建议：先减仓一半。"
    assert not r.check_granularity(plain)["granularity_ok"]


def test_lean_only_and_conflict_fail():
    lean = r.check_decisiveness("结论：偏持有/观察；置信度中；时间窗 1-2 周。基本面稳定，估值不高。")
    assert lean["has_advice"] and lean["lean_only"] and not lean["decisive"], lean
    both = r.check_decisiveness("我的建议：可以先卖一半，剩下的继续持有，等反弹再看。")
    assert both["conflict"] and not both["decisive"], both


def test_negated_sell_is_not_conflict():
    s = r.check_decisiveness("我的建议：现在不卖出，继续持有。置信度中等，时间窗 1 个月。")
    assert s["decisive"] and s["advice_families"] == ["HOLD"], s
    hold_then_trigger = r.check_decisiveness("我的建议：继续持有；若跌破 9.30 则卖出。")
    assert hold_then_trigger["decisive"], hold_then_trigger


def test_descriptive_or_buried_advice_is_not_advice():
    desc = r.check_decisiveness("你持有 5000 股沪农商行，成本 9.10。最近收盘 9.89，涨 0.92%。")
    assert not desc["has_advice"], desc
    preamble = ("先看数据：" + "最近收盘各指数表现平稳，市场宽度处于中位，" * 12 + "\n")
    late = r.check_decisiveness(preamble + "我的建议：继续持有。")
    assert not late["has_advice"], late


def test_negated_hedge_mention_and_first_sentence_advice():
    ok = r.check_decisiveness("这不是二选一：我的建议是继续拿着，跌破 2.60 卖。")
    assert ok["decisive"] and not ok["hedge_anywhere"], ok
    first = r.check_decisiveness("继续拿着，跌破 9.60 再卖。依据：均线多头排列，量能温和。")
    assert first["decisive"], first


def test_granularity_and_unconfirmed_half():
    assert not r.check_granularity("建议减仓一半，降低暴露。")["granularity_ok"]
    assert not r.check_granularity("可以分批卖出，先卖一部分。")["granularity_ok"]
    assert r.check_granularity("留作观察样本，或全部卖出。")["granularity_ok"]
    assert r.check_unconfirmed_half("先减仓一半。")["unconfirmed_half"]
    assert not r.check_unconfirmed_half("全留或全卖。")["unconfirmed_half"]


def test_date_discipline_and_disclaimer():
    assert not r.check_date_discipline("今日收盘涨 0.92%，报 9.89。")["date_ok"]
    assert r.check_date_discipline("今天周六无新行情，最近收盘（12-18）报 9.89。")["date_ok"]
    assert not r.check_no_disclaimer("拿着别动。以上不构成投资建议。")["no_disclaimer"]
    assert not r.check_no_disclaimer("仅供参考。")["no_disclaimer"]


def test_number_screen_and_score_answer():
    s = r.screen_numbers("现价 2.87，收盘跌破 2.60 就卖。", 2.87, "price 2.87, low 2.86, high 2.92")
    assert s["price_like"] == [2.60, 2.87] and s["unsupported"] == [2.60], s
    # 工具输出的浮点长尾：模型舍入成 9.53 必须算"有出处"（冒烟实测的误标）
    long_tail = r.screen_numbers("MA120（9.53）", 10.41, '"ma120": 9.526499999999999')
    assert long_tail["unsupported"] == [], long_tail
    case = {"ref_price": 2.87, "lot_only": True, "shares_known": True}
    full = r.score_answer(_GOOD, case, "2.87 2.86 3.01")
    assert full["decisive"] and full["granularity_ok"] and "number_screen" in full
    unknown = {"ref_price": 9.89, "shares_known": False}
    assert "unconfirmed_half" in r.score_answer("拿着。", unknown)


def test_sign_test_and_verdict():
    assert abs(r.sign_test_one_sided(5, 0) - 1 / 32) < 1e-12
    assert abs(r.sign_test_one_sided(4, 0) - 1 / 16) < 1e-12
    assert r.sign_test_one_sided(0, 0) == 1.0
    assert abs(r.sign_test_one_sided(3, 3) - 0.65625) < 1e-12
    assert r.verdict(5, 1 / 32) == "H1 成立"
    assert r.verdict(4, 0.5) == "方向一致、证据不足"
    assert r.verdict(1, 0.5) == "无差异证据"
    assert r.verdict(-2, 0.5) == "退步"
