"""T11 验证脚本的纯逻辑测试。

只测"判定"，不测"取数"——取数要靠真 token，属于人工验证的一部分
（跑完写 docs/T11-验证结果.md 留档）。

这里的每条判据都曾经或可能出错，测试的作用是钉住阈值语义，
避免以后调参数时把"恰好通过"当成"通过"。
"""

from __future__ import annotations

from scripts.check_tushare import (
    FAIL,
    PASS,
    SKIP,
    WARN,
    Item,
    classify_error,
    judge_delisted,
    judge_truncation,
    render_console,
)


# ---------------- 退市股：唯一会让回测作废的一项 ----------------


def test_delisted_zero_is_fail():
    """0 只退市股 = 幸存者偏差无法消除，必须是 FAIL 而不是 WARN。"""
    status, msg = judge_delisted(0, 5400)
    assert status == FAIL
    assert "回测" in msg


def test_delisted_too_few_is_warn():
    """A 股 2016 年至今退市 200+ 家；只有 50 只说明历史回溯不足。"""
    status, msg = judge_delisted(50, 5400)
    assert status == WARN
    assert "偏少" in msg


def test_delisted_normal_is_pass():
    status, _ = judge_delisted(230, 5400)
    assert status == PASS


def test_delisted_zero_listed_does_not_crash():
    """除零保护：在市数为 0 时不能抛 ZeroDivisionError。"""
    status, _ = judge_delisted(10, 0)
    assert status in (PASS, WARN)


# ---------------- 截断：判据是"差太多"，不是"等于 6000" ----------------


def test_truncation_hitting_cap_is_warn():
    status, msg = judge_truncation(6000, 5400)
    assert status == WARN
    assert "上限" in msg


def test_truncation_small_gap_is_pass():
    """少几十只是正常（停牌/退市/新股），不该报警。"""
    status, _ = judge_truncation(5380, 5400)
    assert status == PASS


def test_truncation_big_gap_is_warn():
    status, msg = judge_truncation(3000, 5400)
    assert status == WARN
    assert "少" in msg


def test_truncation_unknown_expected_is_skip():
    status, _ = judge_truncation(5000, 0)
    assert status == SKIP


# ---------------- 报错归类：别把网络抖动当权限问题 ----------------


def test_classify_permission():
    assert classify_error(Exception("抱歉，您没有访问该接口的权限")) == "PERMISSION"
    assert classify_error(Exception("您的积分不足")) == "PERMISSION"


def test_classify_network():
    assert classify_error(Exception("HTTPSConnectionPool: Max retries exceeded")) == "NETWORK"
    assert classify_error(Exception("Read timed out")) == "NETWORK"


def test_classify_other():
    assert classify_error(KeyError("ts_code")) == "OTHER"


# ---------------- 汇总：空列表不能显示"全过" ----------------


def test_empty_items_is_not_pass():
    """曾经的 bug：无 token 时 items 为空，汇总却打印"三项全过"。

    零项验证不可能"全过"——这句必须明确写"未执行"，否则会误导人以为验证过了。
    """
    out = render_console([], token_ok=False)
    assert "未执行任何验证" in out
    assert "三项全过" not in out


def test_summary_with_fail():
    out = render_console([Item("delisted", "退市股", FAIL, "0 只")], token_ok=True)
    assert "不要先拉数" in out


def test_summary_all_pass():
    out = render_console([Item("a", "x", PASS, "ok")], token_ok=True)
    assert "三项全过" in out or "可以开工" in out


def test_token_masked_in_output():
    """汇总里绝不能出现完整 token。"""
    import os

    os.environ["TUSHARE_TOKEN"] = "abcdefghijklmnop1234"
    try:
        out = render_console([], token_ok=True)
        assert "abcdefghijklmnop1234" not in out
    finally:
        os.environ.pop("TUSHARE_TOKEN", None)


def test_classify_invalid_token_counts_as_token_not_other():
    """"您的token不对" 必须归 TOKEN，不能落到 OTHER。

    这是真跑出来的：第一次接假 token 请求，tushare 返回"您的token不对，请确认。"
    因为文案里既没有"权限"也没有"网络"，被归到 OTHER，提示变成了"检查网络"，
    会把人往完全错误的方向带。已把 token 关键词提到最先判断。
    """
    assert classify_error(Exception("您的token不对，请确认。")) == "TOKEN"


def test_conn_advice_covers_all_kinds():
    """每类错误都要有可执行的处置建议，不能出现 KeyError。"""
    from scripts.check_tushare import CONN_ADVICE

    for kind in ("TOKEN", "PERMISSION", "NETWORK", "OTHER"):
        assert kind in CONN_ADVICE
        assert len(CONN_ADVICE[kind]) > 10
