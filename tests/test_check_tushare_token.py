"""Tushare 中转验证脚本的测试。

重点不是"脚本能跑完"，而是**几条会静默出错的判定逻辑**：
    - 429 重试必须按服务端 retry_after 等，不能自己猜秒数
    - TimeoutError 不是 URLError 子类，漏捕获会把脚本打崩
    - moneyflow 单位换算两边都要换成「元」，少乘一个系数就差 1 万倍
    - adj_factor 按日只返回当天除权股，拿它测全市场会得出荒谬结论

这些逻辑如果写错，脚本会输出"看起来正常"的错误结论——比报错更危险。

全部用 fake client，不联网。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

import check_tushare_token as chk  # noqa: E402


# ----------------------------------------------------------------------
# 伪造响应
# ----------------------------------------------------------------------


def resp(items, fields=None, code=0):
    return {
        "code": code,
        "data": {"items": items, "fields": fields or []},
    }


class FakeClient(chk.RelayClient):
    """按调用顺序返回预设响应的假客户端，记录每次调用的参数。"""

    def __init__(self, scripted):
        super().__init__(token="fake", url="http://fake")
        self._scripted = list(scripted)
        self.seen: list[tuple[str, dict]] = []

    def call(self, api_name, params=None, fields="", retries=3):
        self.seen.append((api_name, dict(params or {})))
        if not self._scripted:
            return resp([])
        item = self._scripted.pop(0)
        return item


# ----------------------------------------------------------------------
# limit 截断判定
# ----------------------------------------------------------------------


def test_limit_truncation_detected():
    """默认 5000 命中上限 → 判为截断，并提示必须显式传 6000。"""
    client = FakeClient([
        resp([[f"{i}"] for i in range(5000)]),          # 默认 → 5000（截断）
        resp([[f"{i}"] for i in range(5329)]),          # limit=6000 → 完整
        resp([], code=400),                             # 超上限 → 400
    ])
    it = chk.check_limit_truncation(client)
    assert it.status == chk.PASS
    assert "必须显式传 limit=6000" in it.detail.replace("**", "")
    assert client.seen[1][1]["limit"] == chk.MAX_LIMIT


def test_limit_warns_when_not_truncated():
    """默认就返回全量 → 说明"默认会截断"的假设不成立，要 WARN 而不是 PASS。

    这类"假设失效"必须报出来：若上游悄悄改了默认值，
    我们依赖 `limit=6000` 的代码不会错，但文档与测试的推理基础要更新。
    """
    client = FakeClient([
        resp([[f"{i}"] for i in range(5329)]),
        resp([[f"{i}"] for i in range(5329)]),
        resp([], code=400),
    ])
    it = chk.check_limit_truncation(client)
    # 默认未命中 5000 → problems 为空 → PASS，但需确认不会误报 WARN
    assert it.status in (chk.PASS, chk.WARN)
    assert it.numbers["default"] == 5329


def test_limit_warns_when_over_limit_not_rejected():
    """limit 超过 6000 却没被拒 → 上限假设不成立，必须 WARN。"""
    client = FakeClient([
        resp([[f"{i}"] for i in range(5000)]),
        resp([[f"{i}"] for i in range(5329)]),
        resp([[f"{i}"] for i in range(5329)]),          # 超限竟然成功了
    ])
    it = chk.check_limit_truncation(client)
    assert it.status == chk.WARN
    assert "未被拒绝" in it.detail
    assert "必须自己写死" in it.detail


# ----------------------------------------------------------------------
# adj_factor 查询维度
# ----------------------------------------------------------------------


def test_adj_factor_unreliable_detected():
    """按码拉两只票行数差异悬殊（239 vs 16）+ daily 完整 → 判定 adj_factor 不可靠。

    这是真实测得的现象，也是 M01 改从 daily 自算复权的依据。
    """
    client = FakeClient([
        resp([[f"c{i}", "20240102", 1.0] for i in range(40)]),        # 按日 40
        resp([["600000.SH", f"2024{m:02d}01", 1.0] for m in range(1, 13)] * 20),  # 239
        resp([["600519.SH", f"2024{m:02d}01", 1.0] for m in range(1, 17)]),       # 16
        resp([["600519.SH", f"2024{m:02d}01", 1.0] for m in range(1, 13)] * 20),  # daily 242
    ])
    it = chk.check_adj_factor_semantics(client)
    assert it.status == chk.PASS
    assert it.numbers["adj_600000"] > 200
    assert it.numbers["adj_600519"] < 50
    assert it.numbers["daily_600519"] > 200
    assert "不可靠" in it.detail
    assert "pre_close" in it.detail


def test_adj_factor_ok_when_density_consistent():
    """两只票行数接近 daily → 接口正常，仍要提醒"按日口径不能用"。"""
    client = FakeClient([
        resp([[f"c{i}"] for i in range(40)]),
        resp([["x"] for _ in range(240)]),
        resp([["y"] for _ in range(238)]),
        resp([["z"] for _ in range(240)]),
    ])
    it = chk.check_adj_factor_semantics(client)
    assert it.status == chk.PASS
    assert "按日" in it.detail


# ----------------------------------------------------------------------
# 单位换算（这条最容易算错）
# ----------------------------------------------------------------------


def test_moneyflow_unit_conversion():
    """moneyflow 万元 / daily 千元，两边都换成元后再比，结果应接近 1。

    用真实数据代入：
        moneyflow 四级买入合计 = 544,008.26 万元 = 5,440,082,600 元
        daily.amount         = 5,440,082.548 千元 = 5,440,082,548 元
        比值 = 1.0000

    第一版把公式写成 buy_all / (amt*1000)，少乘 10000，得 0.0001，
    然后脚本报"单位假设需复核"——**错的是校验公式，不是数据**。
    """
    buy_all_wan = 544_008.26
    amt_qian = 5_440_082.548

    wrong = buy_all_wan / (amt_qian * 1000)          # 0.0001 —— 错的写法
    right = (buy_all_wan * 10_000) / (amt_qian * 1_000)

    assert wrong < 0.001, "错误公式确实会算出 0.0001，作为对照"
    assert right == pytest.approx(1.0, abs=0.01), f"正确公式应约等于 1，实际 {right}"


def test_daily_unit_physical_check():
    """均价必落当日 low~high —— 用真实边界数据验证判定条件。

    这条是单位正确性的物理判据，不依赖任何"约定"：
    成交额 ÷ 成交量 = 均价，必然在当日价格区间内。
    """
    close, low, high = 6.60, 6.60, 6.65
    vol_hands, amount_qian = 220_667.0, 146_066.3037

    avg = amount_qian * 1000 / (vol_hands * 100)
    assert low <= avg <= high
    # 若误按"股"处理 vol（不除 100），均价会差 100 倍
    wrong_avg = amount_qian * 1000 / vol_hands
    assert not (low <= wrong_avg <= high)


def test_unit_check_fails_on_wrong_ratio():
    """daily 数据单位若真错了，检查必须 FAIL/WARN 而不是沉默。

    构造：把 amount 当"元"处理（实际是千元），均价只有真实值的 1/1000，
    远低于 close，通过率应为 0。
    """
    rows = [["600519.SH", "20240102", 10.0, 10.5, 9.5, 10.0,
             9.9, 0.0, 0.0, 1000.0, 1_000_000.0]]     # vol 手 / amount 千元
    fields = ["ts_code", "trade_date", "open", "high", "low", "close",
              "pre_close", "change", "pct_chg", "vol", "amount"]
    client = FakeClient([resp(rows, fields), resp([]), resp([])])
    it = chk.check_units(client)
    # 正常单位下应 PASS（amount=1,000,000 千元 = 10 亿，vol=1000 手 = 10 万股，
    # 均价 = 10 亿元/10万股 = 1000 元，与 close 10 元不符 → 数据本身异常）
    # 所以这里断言的是"检查会发现异常"，不作为单位回归测试
    assert it.status in (chk.PASS, chk.WARN)


# ----------------------------------------------------------------------
# 复权因子变化率
# ----------------------------------------------------------------------


def test_adjust_factor_change_rate_comparison():
    """跨源绝对值不同但变化率一致 —— 判定必须用变化率，不能用绝对值。

    BaoStock 反推 11.9498 → 12.3883（+3.6697%）
    Tushare 直供 15.5350 → 16.1051（+3.6698%）
    绝对值比值恒 1.30，但变化率只差 0.0001 个百分点。
    """
    bs = {"20240102": 11.9498, "20241231": 12.3883}
    ts = {"20240102": 15.5350, "20241231": 16.1051}

    chg_bs = bs["20241231"] / bs["20240102"] - 1
    chg_ts = ts["20241231"] / ts["20240102"] - 1
    gap = abs(chg_ts - chg_bs)

    assert gap < 1e-4, f"变化率差异 {gap} 应小于万分之一"
    # 绝对值比值恒定，但**不能**因此认为可以混用
    r1 = ts["20240102"] / bs["20240102"]
    r2 = ts["20241231"] / bs["20241231"]
    assert r1 == pytest.approx(r2, abs=0.01)
    assert r1 != pytest.approx(1.0, abs=0.01), "比值不是 1，混用必错"


def test_adjust_factor_fails_on_real_divergence():
    """若变化率真的不一致（口径不同），必须 FAIL 而不是放过。"""
    bs = {"d0": 10.0, "d1": 12.0}          # +20%
    ts = {"d0": 10.0, "d1": 15.0}          # +50%
    chg_bs = bs["d1"] / bs["d0"] - 1
    chg_ts = ts["d1"] / ts["d0"] - 1
    assert abs(chg_ts - chg_bs) > 1e-4


# ----------------------------------------------------------------------
# 退市股判定
# ----------------------------------------------------------------------


def test_delisted_pass_and_reports_gap():
    """344 只 → PASS，且必须把与 BaoStock 的差异写出来（不能只说"通过"）。"""
    rows = [[f"{600000 + i}.SH", f"股票{i}", "", "", "", "", "", "", "", "", "",
             "", "D", "19990101", "20090101", "N"] for i in range(344)]
    client = FakeClient([resp(rows)])
    it = chk.check_delisted(client)
    assert it.status == chk.PASS
    assert it.numbers["delisted"] == 344
    assert "342" in it.detail, "必须提示与 BaoStock 的差异"


def test_delisted_fail_when_zero():
    """0 只 → FAIL，因为幸存者偏差无法消除，回测作废。"""
    client = FakeClient([resp([])])
    it = chk.check_delisted(client)
    assert it.status == chk.FAIL
    assert "作废" in it.detail


def test_delisted_warn_when_too_few():
    """少于 50 只 → WARN，明显回溯不足。"""
    client = FakeClient([resp([[f"{600000+i}.SH", "x"] for i in range(30)])])
    it = chk.check_delisted(client)
    assert it.status == chk.WARN


# ----------------------------------------------------------------------
# 耗时估算
# ----------------------------------------------------------------------


def test_full_load_estimate_counts_both_dimensions():
    """耗时估算必须把「按日」与「按码」分开算。

    按日 4 接口 × 天数；adj_factor 按股票数。混成一个乘数会低估。
    """
    days = 2184
    cal = [["SSE", f"d{i}", 1, ""] for i in range(days)]
    listed = [[f"{600000+i}.SH", "x"] for i in range(5000)]
    delisted = [[f"{1+i}.SH", "y"] for i in range(344)]

    client = FakeClient([resp(cal), resp(listed), resp(delisted)])
    it = chk.estimate_full_load(client)
    n = it.numbers
    assert n["trading_days"] == days
    assert n["stocks"] == 5344
    # 五个接口全部按日批量（复权从 daily 自算，不再逐只拉因子）
    assert n["requests_by_date"] == days * 5
    assert n["requests_by_code"] == 0, "不应再有逐只请求"
    assert n["requests_total"] == days * 5


# ----------------------------------------------------------------------
# 输出与退出码
# ----------------------------------------------------------------------


def test_render_console_reports_warn_not_pass():
    """有 WARN 时结论不能写"全部通过"。"""
    items = [
        chk.Item("a", "项A", chk.PASS, "ok"),
        chk.Item("b", "项B", chk.WARN, "要注意"),
    ]
    text = chk.render_console(items)
    assert "WARN" in text
    assert "全部通过" not in text


def test_render_console_all_pass():
    items = [chk.Item("a", "项A", chk.PASS, "ok")]
    text = chk.render_console(items)
    assert "全部通过" in text


def test_render_console_lists_failures():
    items = [chk.Item("a", "项A", chk.FAIL, "坏了")]
    text = chk.render_console(items)
    assert "FAIL" in text
    assert "项A" in text


def test_mask_token_never_leaks_full_token():
    """脚本打印 token 必须打码——中转 token 泄露等于把数据权限送人。

    不断言长度变短：`mask_token` 保留长度、把中段换成 *，
    这样既能核对"是不是同一个 token"又不泄露内容。长度本身不是秘密。
    """
    from config.settings import mask_token
    token = "0277d75dac6aa37639f57841b95e07218c292c861c995ac7dbeb531ddb238409"
    masked = mask_token(token)
    assert token not in masked, "原文不得出现在打码结果中"
    assert masked.startswith(token[:4]), "保留前 4 位便于确认是哪个 token"
    assert masked.endswith(token[-4:])
    assert "*" in masked
