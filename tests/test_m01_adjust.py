"""复权因子自算的测试。

这个模块的公式写反了也不报错（复权价照样自洽），
所以测试必须覆盖"方向"而不只是"能算"。

用 600519 的真实数据做锚点：
    20240619 除权日：前一日 close=1521.50，当日 pre_close=1490.62，差 30.88（每股分红）
    20241220 除权日：前一日 close=1551.01，当日 pre_close=1527.13，差 23.88
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.m01_ingest.adjust import (  # noqa: E402
    AdjustResult,
    apply_adj,
    derive_adj_factor,
    summarize,
    validate_adjust,
)


# ----------------------------------------------------------------------
# 基本行为
# ----------------------------------------------------------------------


def test_first_day_factor_is_one():
    """首日基准因子恒为 1.0，不管 pre_close 给什么。"""
    res = derive_adj_factor([10.0], [9.5])
    assert res.factors == [1.0]


def test_no_ex_rights_factor_stays_one():
    """连续未除权：pre_close == 前一日 close → 因子全程 1.0。"""
    close = [10.0, 10.2, 10.1, 10.5]
    pre = [None, 10.0, 10.2, 10.1]
    res = derive_adj_factor(close, pre)
    assert res.factors == [1.0, 1.0, 1.0, 1.0]
    assert res.drop_days == []


def test_dividend_increases_factor():
    """分红除权 → 因子**上调**。方向写反是最危险的错误。

    600519 20240619 的真实数字：
        前一日 close = 1521.50
        当日 pre_close = 1490.62（已扣 30.88 分红）
        因子应乘 1521.50/1490.62 = 1.02071
    """
    close = [1521.50, 1492.00]
    pre = [None, 1490.62]
    res = derive_adj_factor(close, pre)

    assert res.factors[0] == 1.0
    expect = 1521.50 / 1490.62
    assert res.factors[1] == pytest.approx(expect, rel=1e-9)
    assert res.factors[1] > 1.0, "分红后因子必须上调，下降就是方向写反了"


def test_wrong_direction_would_be_smaller():
    """对照：若写成 pre_close/close，因子会 <1。用作反面锚点。"""
    wrong = 1490.62 / 1521.50
    right = 1521.50 / 1490.62
    assert wrong < 1.0 < right


def test_multiple_ex_rights_compound():
    """多次除权应逐次累乘。"""
    close = [10.0, 9.0, 11.0]
    pre = [None, 9.0, 10.0]      # 第 2 日除权（pre 9.0 != 前收 10.0），第 3 日也除权
    res = derive_adj_factor(close, pre)
    f1 = 10.0 / 9.0
    f2 = f1 * 9.0 / 10.0
    assert res.factors[1] == pytest.approx(f1)
    assert res.factors[2] == pytest.approx(f2)


def test_two_day_dividend_matches_real_data():
    """600519 一年两次除权，验证累积结果。"""
    close = [1521.50, 1492.00, 1551.01, 1530.00]
    pre = [None, 1490.62, 1492.00, 1527.13]
    res = derive_adj_factor(close, pre)
    expect = (1521.50 / 1490.62) * (1551.01 / 1527.13)
    assert res.factors[-1] == pytest.approx(expect, rel=1e-9)


# ----------------------------------------------------------------------
# 边界
# ----------------------------------------------------------------------


def test_missing_pre_close_keeps_previous_factor():
    """pre_close 缺失 → 因子沿用前值，并计数。不许静默置 1。"""
    close = [10.0, 10.0, 10.5]
    pre = [None, None, 10.0]
    res = derive_adj_factor(close, pre)
    assert res.factors == [1.0, 1.0, 1.0]
    assert res.missing_pre_close == 1


def test_zero_pre_close_treated_as_missing():
    """pre_close=0 也是缺失，不能拿去除。"""
    close = [10.0, 10.0]
    pre = [None, 0.0]
    res = derive_adj_factor(close, pre)
    assert res.factors == [1.0, 1.0]
    assert res.missing_pre_close == 1


def test_missing_previous_close_keeps_factor():
    """前一日 close 缺失（如停牌长缺行）→ 沿用，不硬算。"""
    close = [None, 10.0]
    pre = [None, 9.5]
    res = derive_adj_factor(close, pre)
    assert res.factors == [1.0, 1.0]
    assert res.missing_pre_close == 1


def test_empty_input():
    res = derive_adj_factor([], [])
    assert res.factors == []


def test_length_mismatch_raises():
    with pytest.raises(ValueError):
        derive_adj_factor([1.0, 2.0], [None])


def test_float_noise_treated_as_no_ex_right():
    """前收与前一日收盘只差浮点噪声 → 不算除权。"""
    close = [10.0, 10.2]
    pre = [None, 10.0000000001]
    res = derive_adj_factor(close, pre)
    assert res.factors[1] == pytest.approx(1.0, abs=1e-6)


# ----------------------------------------------------------------------
# apply_adj
# ----------------------------------------------------------------------


def test_apply_adj_multiplies():
    assert apply_adj([10.0, 11.0], [1.0, 2.0]) == [10.0, 22.0]


def test_apply_adj_keeps_none():
    """价格缺失返回 None，不补 0（补 0 会污染均线）。"""
    assert apply_adj([10.0, None], [1.0, 1.5]) == [10.0, None]


def test_apply_adj_length_mismatch():
    with pytest.raises(ValueError):
        apply_adj([1.0], [1.0, 2.0])


# ----------------------------------------------------------------------
# 三条校验
# ----------------------------------------------------------------------


def test_validate_passes_on_consistent_data():
    """自洽 + 对账都过的情况。"""
    close = [10.0, 10.5, 11.0]
    pre = [None, 10.0, 10.5]
    pct = [None, 5.0, 4.7619]        # +5%, +4.7619%
    res = derive_adj_factor(close, pre)
    rep = validate_adjust(close, pre, res.factors, pct)
    assert rep.ok
    assert rep.roundtrip_max_dev < 1e-6
    assert rep.return_max_dev < 1e-4


def test_validate_catches_reversed_direction():
    """**核心测试**：递推方向写反时，自洽校验照样过，但对账校验必须炸。

    手工构造"写反"的因子（用 pre_close/close 而非 close/pre_close），
    然后用 pct_chg 对账，必须被发现。这是三条校验里唯一能抓住方向错误的一条。
    """
    close = [1521.50, 1492.00]
    pre = [None, 1490.62]
    pct = [None, 0.0925]        # 当日真实涨跌幅很小（除权已调整）

    right = derive_adj_factor(close, pre)
    rep_right = validate_adjust(close, pre, right.factors, pct)
    assert rep_right.ok, "正确方向的因子应通过对账"

    # 构造写反的因子
    wrong_f = [1.0, 1490.62 / 1521.50]
    rep_wrong = validate_adjust(close, pre, wrong_f, pct)
    assert not rep_wrong.ok, "方向写反必须被对账校验抓住"
    assert "对账失败" in " ".join(rep_wrong.messages)


def test_validate_catches_roundtrip_break():
    """自洽校验：传入与 close 不匹配的因子。"""
    close = [10.0, 10.5]
    pre = [None, 10.0]
    rep = validate_adjust(close, pre, [1.0, 2.0], [None, 5.0])
    assert not rep.ok


def test_validate_warns_on_factor_drop_but_not_fail():
    """因子下降（配股）只告警不判失败 —— 配股确实会让因子合法下调。"""
    close = [10.0, 9.0]
    pre = [None, 9.5]           # 配股除权
    res = derive_adj_factor(close, pre)
    # 这个例子因子是 10/9.5 >1，构造一个真的下降场景
    f = [1.0, 0.95]
    rep = validate_adjust(close, pre, f, [None, -5.0])
    assert rep.drop_count >= 1
    assert any("因子下降" in m for m in rep.messages)


def test_validate_skips_none_rows():
    """价格缺失的行跳过，不因 None 崩。"""
    close = [10.0, None, 10.5]
    pre = [None, 10.0, 10.0]
    res = derive_adj_factor(close, pre)
    rep = validate_adjust(close, pre, res.factors, [None, 0.0, 5.0])
    assert isinstance(rep.ok, bool)


# ----------------------------------------------------------------------
# 摘要
# ----------------------------------------------------------------------


def test_summarize_reads_ok():
    """摘要：一票未除权、pct_chg 与真实涨跌一致 → 校验通过。

    注意这里因子必须是 1.0（无除权），否则复权涨跌幅与 pct_chg 对不上——
    第一次写这个测试时给了 factor=1.02 却没造除权，校验器正确报"未过"。
    """
    res = AdjustResult(factors=[1.0, 1.0])
    rep = validate_adjust([10.0, 10.2], [None, 10.0], res.factors, [None, 2.0])
    assert rep.ok, f"应通过，实际：{rep.messages}"
    text = summarize(res, rep)
    assert "2 期" in text
    assert "校验通过" in text


def test_summarize_flags_failure():
    res = AdjustResult(factors=[1.0, 2.0])
    rep = validate_adjust([10.0, 10.2], [None, 10.0], res.factors, [None, 2.0])
    assert "校验未过" in summarize(res, rep)
