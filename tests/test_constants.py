"""M00 验收测试 · 常量一致性（对应 docs/modules/M00 §4）。

这组测试的目的不是"验证代码写得对"，而是**防止数字散落与漂移**：
历史上印花税错了七轮、盈亏比改了三次，全部因为同一个数在多处各写一遍。
"""

from __future__ import annotations

import pytest

from config import constants as C
from src.common.validate import (
    ConstantError,
    scan_magic_numbers,
    validate_abstain_rules,
    validate_all,
    validate_cap_ordering,
    validate_derived_costs,
    validate_drawdown_thresholds,
    validate_event_windows,
    validate_hypotheses,
    validate_kpi,
    validate_rating_ordering,
    validate_weights_sum,
)

# 裸数字黑名单：这些值只允许出现在 config/constants.py，src/ 里不许有
FORBIDDEN_IN_SRC = {
    "0.07",
    "0.12",
    "0.15",
    "0.45",
    "0.25",
    "2.4",
    "0.0020",
    "0.00202",
}


# ---------------- 必测五项（M00 §4） ----------------


def test_weights_sum_to_one():
    """六维权重之和必须为 1.0，且大盘环境权重为 0。"""
    total = sum(C.DIM_WEIGHTS.values())
    assert abs(total - 1.0) < 1e-9, f"权重和 = {total}"
    assert C.W_MARKET == 0.0, "大盘环境权重必须为 0（战略 §6 架构红线）"
    assert set(C.DIM_WEIGHTS) == {"tech", "flow", "news", "fund", "val", "ai"}


def test_round_trip_cost_under_redline():
    """单笔往返成本不得超过 0.20% 红线（战略 §0.3）。"""
    assert C.ROUND_TRIP_COST <= C.ROUND_TRIP_COST_REDLINE + C.ROUND_TRIP_COST_EPS
    # 具体值也要钉死，防止悄悄改分项
    assert abs(C.ROUND_TRIP_COST - 0.00202) < 1e-9


def test_stop_loss_by_board():
    """止损表只含主板；双创/北交所必须不在表里（战略 §1.2 + §4.3 v1.4）。"""
    assert C.BOARD_MAIN in C.STOP_LOSS_BY_BOARD
    assert C.STOP_LOSS_BY_BOARD[C.BOARD_MAIN] == C.STOP_LOSS_MAIN
    for board, pct in C.STOP_LOSS_BY_BOARD.items():
        assert pct < 0, f"{board} 止损应为负"
    # 排除项与止损表同步：排除了就不该留档位
    for board in (C.BOARD_GEM, C.BOARD_STAR, C.BOARD_BSE):
        assert board not in C.STOP_LOSS_BY_BOARD, (
            f"{board} 已排除（§1.2），不应保留止损档位"
        )


def test_get_stop_loss_raises_for_excluded_board():
    """未启用板块必须抛异常，不得静默兜底成主板止损。

    兜底成 −7% 的后果：20% 涨跌幅板块会被日内噪声打掉，属静默错误。
    """
    assert C.get_stop_loss(C.BOARD_MAIN) == C.STOP_LOSS_MAIN
    for board in (C.BOARD_GEM, C.BOARD_STAR, C.BOARD_BSE):
        try:
            C.get_stop_loss(board)
        except NotImplementedError:
            pass
        else:
            raise AssertionError(f"get_stop_loss({board}) 应抛 NotImplementedError")


def test_pool_excludes_gem_and_bse():
    """股票池排除项（战略 §1.2，2026-11-12 确认）。"""
    assert C.EXCLUDE_GEM is True
    assert C.EXCLUDE_BSE is True
    assert C.EXCLUDE_ST is True


def test_pool_amount_threshold_not_missing_a_zero():
    """日均成交额门槛必须是 5000 万，不是 500 万（曾差 10 倍）。"""
    assert C.MIN_AVG_AMOUNT_20D == 50_000_000
    assert C.MIN_AVG_AMOUNT_20D / 10_000 == 5000, "换算成万元应为 5000"


def test_pool_rebalance_is_month_end():
    """池子必须月末快照，否则回测有「今天入池、昨天不在」的前视偏差。"""
    assert C.POOL_REBALANCE == "month_end"
    assert C.ADV_WINDOW >= 5


def test_min_ticket_for_rate_derived():
    """临界单笔金额必须由佣金分项推导，不能手写。"""
    assert abs(C.MIN_TICKET_FOR_RATE - 20_000) < 1e-9
    assert abs(C.MIN_TICKET_FOR_RATE - C.COMMISSION_MIN / C.COMMISSION_RATE) < 1e-9
    assert abs(C.MIN_VIABLE_CAPITAL - 160_000) < 1e-9


def test_capital_below_min_viable():
    """记录当前事实：实际资金低于最小可行值。

    这条不是"测试失败"，而是把这个约束钉在测试里——哪天补足资金、把
    CAPITAL 改到 ≥16 万，这条会失败，提醒同步 M06 撤掉"未达最小可行"的告警。
    """
    assert C.CAPITAL == 20_000
    assert C.CAPITAL < C.MIN_VIABLE_CAPITAL


def test_guard_functions_exist():
    """宪法 21 条校验器全部存在且可调用（M11 填充实现）。"""
    from src.m11_guard.checks import RULE_REGISTRY, TOTAL_RULES

    assert TOTAL_RULES == 21
    assert sorted(RULE_REGISTRY) == list(range(1, 22))
    for no, fn in RULE_REGISTRY.items():
        assert callable(fn), f"第 {no} 条不可调用"
        assert fn.__name__.startswith(
            ("check_", "apply_", "audit_")
        ), f"第 {no} 条命名不符合约定：{fn.__name__}"


def test_no_duplicate_numbers():
    """src/ 下所有 .py 不许出现来自常量表的魔法数。"""
    hits = scan_magic_numbers(forbidden=FORBIDDEN_IN_SRC)
    if hits:
        detail = "\n".join(f"  {p}:{ln}  出现 {num}" for p, num, ln in hits)
        pytest.fail(f"发现 {len(hits)} 处裸数字，应改用 config.constants：\n{detail}")


# ---------------- 专项一致性 ----------------


@pytest.mark.parametrize(
    "checker",
    [
        validate_weights_sum,
        validate_derived_costs,
        validate_cap_ordering,
        validate_rating_ordering,
        validate_drawdown_thresholds,
        validate_abstain_rules,
        validate_event_windows,
        validate_kpi,
        validate_hypotheses,
    ],
    ids=lambda f: f.__name__,
)
def test_individual_validators_pass(checker):
    """每个单独自检都应通过。"""
    checker()


def test_validate_all_passes():
    """整体自检应无异常——这是 main.py 启动前的必过关卡。"""
    validate_all()


def test_validate_all_raises_on_broken_weights(monkeypatch):
    """自检必须抛异常，不能降级为警告（M00 §5 坑表）。"""
    bad = dict(C.DIM_WEIGHTS)
    bad["tech"] = 0.50
    monkeypatch.setattr(C, "DIM_WEIGHTS", bad)
    with pytest.raises(ConstantError):
        validate_weights_sum()


def test_derived_cost_matches_components():
    """往返成本必须由分项推导，不许手写。"""
    expected = (
        C.COMMISSION_RATE * 2
        + C.STAMP_TAX_RATE
        + C.TRANSFER_FEE_RATE * 2
        + C.SLIPPAGE_RATE * 2
    )
    assert abs(C.ROUND_TRIP_COST - expected) < 1e-12


def test_stamp_tax_is_half_of_old_rate():
    """印花税必须是 0.05%（2023-08-28 起减半），不是 0.10%。"""
    assert C.STAMP_TAX_RATE == 0.0005
    assert C.STAMP_TAX_RATE != 0.001


def test_effective_hold_with_stop():
    """含止损的有效持有期应为 9.9 天（0.7×12 + 0.3×5）。"""
    assert abs(C.EFFECTIVE_HOLD_WITH_STOP - 9.9) < 1e-9


def test_annual_cost_ordering():
    """12 天口径的成本应低于含止损口径（止损会推高周转）。"""
    assert C.ANNUAL_COST_AT_12D < C.ANNUAL_COST_WITH_STOP
    assert abs(C.ANNUAL_COST_AT_12D - 0.042) < 0.001
    assert abs(C.ANNUAL_COST_WITH_STOP - 0.051) < 0.001


def test_limit_pct_by_board_increasing():
    """涨跌幅必须分板块且递增：主板 < 双创 < 北交所（战略 §4.5）。"""
    assert C.LIMIT_PCT_BY_BOARD[C.BOARD_MAIN] == 0.10
    assert C.LIMIT_PCT_BY_BOARD[C.BOARD_GEM] == 0.20
    assert C.LIMIT_PCT_BY_BOARD[C.BOARD_BSE] == 0.30


def test_st_limit_pct_switches_on_20260706():
    """主板 ST 涨跌幅 2026-07-06 由 5% 放宽到 10%。

    ⛔ 原断言 LIMIT_PCT_ST == 0.05 已过期。依据：上交所《交易规则（2026 年修订）》
    2026-04-24 发布、2026-07-06 实施，「主板风险警示股票涨跌幅由 5% 调整为 10%」。
    这条规则在项目期间变过，所以必须按日期取，不能用一个常量。
    """
    assert C.LIMIT_PCT_ST_SWITCH_DATE == "20260706"
    assert C.LIMIT_PCT_ST_BEFORE_20260706 == 0.05
    assert C.LIMIT_PCT_ST_SINCE_20260706 == 0.10

    # 切换日前后各取一天
    assert C.get_limit_pct(C.BOARD_ST, "20260703") == 0.05   # 周五，仍 5%
    assert C.get_limit_pct(C.BOARD_ST, "20260706") == 0.10   # 切换当日即 10%
    assert C.get_limit_pct(C.BOARD_ST, "20160101") == 0.05
    assert C.get_limit_pct(C.BOARD_ST, "20261117") == 0.10

    # 横杠格式也支持
    assert C.get_limit_pct(C.BOARD_ST, "2026-07-06") == 0.10
    assert C.get_limit_pct(C.BOARD_ST, "2026-07-03") == 0.05


def test_get_limit_pct_non_st_boards_ignore_date():
    """非 ST 板块不受日期影响，传任意日期都返回同一值。"""
    for board, expect in [
        (C.BOARD_MAIN, 0.10),
        (C.BOARD_GEM, 0.20),
        (C.BOARD_STAR, 0.20),
        (C.BOARD_BSE, 0.30),
    ]:
        for d in ("20160101", "20260703", "20260706", "20261231"):
            assert C.get_limit_pct(board, d) == expect


def test_get_limit_pct_rejects_bad_input():
    """板块不存在要抛异常；日期格式错也要抛，不许静默返回默认值。"""
    import pytest
    with pytest.raises(NotImplementedError):
        C.get_limit_pct("SOMETHING", "20260101")
    for bad in ("2026-7-6", "202607", "", "abcdefgh"):
        with pytest.raises(ValueError):
            C.get_limit_pct(C.BOARD_ST, bad)


def test_kpi_giveup_line():
    """放弃线参数必须齐全（宪法 21）。

    C 方案（目标 8%）下回退区间改为 (4%, 6%)。但要注意：
    4-6% 年化在 2 万本金上只有 800-1200 元/年，扣除精力投入后基本无意义。
    **因此 C 方案下"触发放弃线"应直接视为策略失败并停用，而不是真的去做 4-6%。**
    """
    assert C.GIVEUP_K == 1.8
    assert C.GIVEUP_WINRATE == 0.40
    assert C.GIVEUP_RETURN_FALLBACK == (0.04, 0.06)
    assert C.P3_MIN_TRADES == 200
    # 回退上限必须低于主目标，否则"回退"没有意义
    assert C.GIVEUP_RETURN_FALLBACK[1] < C.KPI_ANNUAL_RETURN


def test_c_plan_kpi_consistency():
    """C 方案的 KPI 必须彼此自洽，不能只改一个。

    这几个数是同一条推导链上的，改一个不改另一个必然对不上：
      年化 8% → 夏普 (8%-2%)/波动 → 卡玛 8%/回撤 → 期望值 净收益/L
    """
    assert C.KPI_ANNUAL_RETURN == 0.08
    assert C.KPI_SHARPE == 0.45
    assert C.KPI_CALMAR == 0.55
    assert C.KPI_EXPECTANCY == 0.16
    # 夏普必须与年化、波动、Rf 自洽（容差放宽，因为波动是 7 只口径 13.9%）
    implied_sharpe = (C.KPI_ANNUAL_RETURN - C.RF_ANNUAL) / 0.139
    assert abs(implied_sharpe - C.KPI_SHARPE) < 0.05, (
        f"夏普与年化/波动不自洽：隐含 {implied_sharpe:.2f} vs 设定 {C.KPI_SHARPE}"
    )
    # P2 门槛必须低于最终目标，否则 P2 就是最终目标了
    assert C.P2_SHARPE_MIN < C.KPI_SHARPE


def test_avg_cap_gate_by_stage():
    """avg_cap 硬门禁只在 P2 生效，P3 仅记录（避免死锁）。"""
    assert C.AVG_CAP_MIN == 0.70
    assert C.AVG_CAP_ENFORCE_STAGE == "P2"


def test_large_order_caliber_locked():
    """大单口径写死，换源即视为新因子（宪法 B4）。

    ⛔ 2026-11-16 修：原断言 LARGE_ORDER_THRESHOLD == 1_000_000 把"特大单"当成了"大单"。
    Tushare 官方分档：大单 20–100 万、特大单 ≥100 万。现按区间 + 字段名双重锁定，
    防止有人只改阈值不改字段（或反之）造成差一档。
    """
    assert C.LARGE_ORDER_MIN == 200_000
    assert C.LARGE_ORDER_MAX == 1_000_000
    assert C.LARGE_ORDER_FIELD == "lg"
    assert C.ELG_ORDER_MIN == 1_000_000
    assert C.LARGE_ORDER_SOURCE == "tushare_moneyflow"
    # 区间必须首尾相接于特大单下界，否则中间留档空档
    assert C.LARGE_ORDER_MAX == C.ELG_ORDER_MIN


def test_amount_unit_is_yuan_everywhere():
    """金额入库统一为元，源头单位单独标注。

    这条防的是"隐性单位不统一"：不报错、但流动性门槛差 1000 倍。
    """
    assert C.AMOUNT_DB_UNIT == 1
    assert C.MV_DB_UNIT == 1
    assert C.PRICE_DB_UNIT == 1
    # 源头单位是数据源事实，不是可调参数
    assert C.AMOUNT_SOURCE_UNIT == 1_000        # Tushare 千元
    assert C.MV_SOURCE_UNIT == 10_000           # Tushare 万元
    assert C.MONEYFLOW_SOURCE_UNIT == 10_000    # Tushare 万元


def test_rank_buffer_forms_hysteresis_band():
    """换手缓冲：买入门槛必须严于持有门槛，且两者不能相等。"""
    assert 0 < C.BUY_RANK_PCT < C.HOLD_RANK_PCT < 1
    # 扫描点里必须包含生效值，否则 P2 扫完没法直接替换
    assert (C.BUY_RANK_PCT, C.HOLD_RANK_PCT) in C.RANK_PCT_SCAN_CANDIDATES


def test_forbidden_list_targets_actually_exist_in_constants():
    """黑名单里的数应当确实是常量值，否则说明清单本身漂移了。"""
    known = {
        abs(C.STOP_LOSS_MAIN),
        # STOP_LOSS_GEM_REFERENCE 是参考值（未启用），但 0.12 仍在黑名单里，
        # 所以要计入 known，否则会误报"清单漂移"。
        abs(C.STOP_LOSS_GEM_REFERENCE),
        C.MAX_WEIGHT_PER_STOCK,
        C.W_TECH,
        C.CAP_CHANGE_LIMIT,
        C.KPI_PROFIT_LOSS_RATIO,
        C.ROUND_TRIP_COST_REDLINE,
        C.ROUND_TRIP_COST,
    }
    for num in FORBIDDEN_IN_SRC:
        assert abs(float(num)) in known, f"黑名单里的 {num} 已不在常量表中，请更新清单"


# ---------------- v1.5：资金口径与数据源 ----------------

def test_three_capital_calibers_distinct():
    """三个资金口径不许混用（02 §2.2）。"""
    assert C.BACKTEST_CAPITAL == 1_000_000
    assert C.PILOT_CAPITAL == 20_000
    assert C.CAPITAL == C.PILOT_CAPITAL
    # 回测口径必须够 8 只等权的单笔门槛，否则回测用的是小资金假设
    assert C.BACKTEST_CAPITAL >= C.MIN_VIABLE_CAPITAL
    assert C.PILOT_CAPITAL < C.BACKTEST_CAPITAL


def test_snapshot_lead_days_covers_adv_window():
    """拉数提前量必须 ≥ ADV 窗口，否则首个快照全池为空。"""
    assert C.POOL_SNAPSHOT_LEAD_DAYS >= C.ADV_WINDOW
    assert C.POOL_SNAPSHOT_LEAD_DAYS == 60


def test_st_source_declared():
    """ST 数据源必须显式声明，不许留空——空着就意味着没人想清楚过。"""
    assert C.ST_SOURCE in C.ST_SOURCE_ALLOWED
    assert C.ST_SOURCE == "namechange", (
        "首选 namechange；若无权限需降级为 limit_price，"
        "并同步修改此断言与报告中的标注"
    )


# ---------------- v1.6：P3 辅账本门槛（门槛 B） ----------------

def test_pilot_thresholds_sane():
    """四项门槛必须能真的区分"行"与"不行"。"""
    assert 0 < C.PILOT_EXEC_RATE_MIN <= 1
    assert 0 < C.PILOT_WEIGHT_DEV_MAX <= 1
    assert C.PILOT_EXPECTANCY_MIN >= 0, "辅账本不许允许亏损上实盘"
    # 成本上限必须高于基准成本，否则门槛永远达标 = 形同虚设
    assert C.PILOT_COST_MAX > C.ROUND_TRIP_COST


def test_two_worst_case_costs_bracket_pilot_cost_max():
    """两种持仓数的成本要分列门槛两侧，否则门槛没有区分力。

    2 万 / 3 只 ≈ 0.302%（应能过）；2 万 / 8 只 ≈ 0.552%（必须不过）。
    """
    def cost(per):
        comm = max(per * C.COMMISSION_RATE, C.COMMISSION_MIN) / per
        return comm * 2 + C.STAMP_TAX_RATE + C.TRANSFER_FEE_RATE * 2 + C.SLIPPAGE_RATE * 2

    cost_3 = cost(C.PILOT_CAPITAL / 3)
    cost_8 = cost(C.PILOT_CAPITAL / 8)
    assert cost_3 < C.PILOT_COST_MAX, f"3 只成本 {cost_3:.4f} 应低于门槛"
    assert cost_8 > C.PILOT_COST_MAX, f"8 只成本 {cost_8:.4f} 应高于门槛"


# ---------------- v1.6：资金是时变量（02 §2.6–2.9） ----------------

def test_round_trip_cost_equals_constant_at_min_ticket():
    """单笔恰好 = MIN_TICKET_FOR_RATE 时，动态成本应等于常数 ROUND_TRIP_COST。

    这条钉住两者的衔接：回测用常数、辅账本用动态函数，在临界点上必须连续，
    否则会出现"同一笔交易，两处算出不同成本"。
    """
    assert abs(C.round_trip_cost(C.MIN_TICKET_FOR_RATE) - C.ROUND_TRIP_COST) < 1e-12


def test_round_trip_cost_piecewise():
    """成本随单笔增大而单调不增，且分两段。

    < MIN_TICKET_FOR_RATE（2 万）：佣金取下限 5 元，单笔越小费率越高 → 严格递减
    ≥ MIN_TICKET_FOR_RATE：佣金按万 2.5 计 → **恒定 0.202%，不再下降**

    这个分界很重要：说明"再加大资金也不会更省"，16 万是这条平坦段的起点。
    """
    below = [C.round_trip_cost(x) for x in (1000, 2000, 5000, 10000, 19000)]
    for a, b in zip(below, below[1:]):
        assert a > b, f"2 万以下成本应严格递减：{a} !> {b}"

    above = [C.round_trip_cost(x) for x in (C.MIN_TICKET_FOR_RATE, 50000, 200000)]
    for v in above:
        assert abs(v - C.ROUND_TRIP_COST) < 1e-12, (
            f"单笔 ≥2 万时成本应恒为 {C.ROUND_TRIP_COST}，实际 {v}"
        )


def test_min_capital_matches_documented_table():
    """02 §2.7 的表格数字必须能由函数复现，不许文档写一套、代码算另一套。"""
    assert abs(C.min_capital_for_cost(0.0035, 8) - 40_404) < 20
    assert abs(C.min_capital_for_cost(0.0035, 7) - 35_354) < 20
    assert abs(C.min_capital_for_cost(0.0045, 7) - 23_490) < 20


def test_pilot_capital_is_already_yellow():
    """2 万 / 8 只 = 年化成本约 11.5%，起点就在黄灯区。

    这条不是"测试失败"，是把一个事实钉死：2 万尚未亏损就已经进入告警带。
    若将来 CAPITAL 提高到可用线（4 万），本测试应同步更新为断言 NORMAL。
    """
    assert C.account_halt_level(C.PILOT_CAPITAL, 8) == "YELLOW"
    # 而未达"可用线"正是原因
    assert C.PILOT_CAPITAL < C.CAPITAL_USABLE_LINE


def test_account_halt_levels_ordering():
    """熔断级别必须随资金下降单调恶化。"""
    seq = [C.account_halt_level(c, 8) for c in (160000, 40000, 20000, 15000, 10000)]
    order = {"NORMAL": 0, "YELLOW": 1, "ORANGE": 2, "RED": 3}
    ranks = [order[s] for s in seq]
    assert ranks == sorted(ranks), f"熔断级别应单调恶化，实际 {seq}"
    assert seq[-1] == "RED", "1 万元 / 8 只 应已到红线"


def test_ideal_line_equals_min_viable():
    """理想线就是 MIN_VIABLE_CAPITAL（16 万），两者定义上必须一致。"""
    assert C.CAPITAL_IDEAL_LINE == C.MIN_VIABLE_CAPITAL
    # 且 16 万时确实回到常数成本
    assert abs(C.round_trip_cost(C.CAPITAL_IDEAL_LINE / 8) - C.ROUND_TRIP_COST) < 1e-12


# ---------------- v1.10：两套风控口径仲裁（T17 决议） ----------------

def test_halt_policy_calibers():
    """三条口径必须是已定值，不许留空（留空意味着实现时各写各的）。"""
    assert C.ACCOUNT_HALT_BASIS == "initial_capital", "熔断按初始资金，不按峰值"
    assert C.HALT_POLICY == "strict"
    assert C.HALT_MERGE_WITH_DRAWDOWN is False


def test_should_halt_scenario_b_account_profitable():
    """核心场景 B：账户还赚 5.5%，但组合从峰值回撤 12%。

    这是最容易被实现错的一个——只看账户盈亏会得出「不用停」，
    实际必须停。这条测试钉住「取严」不是口号。
    """
    cap = 20_000 * 1.055          # 假设起点 2 万，峰值 2.4 万，现 2.11 万
    # 账户口径只到 YELLOW（告警，不停开新仓）——注意 2 万/7 只本身已是 YELLOW，
    # 所以这个场景里账户侧永远不会喊停，只有组合回撤能发现该停手。
    assert C.account_halt_level(cap, 7) == "YELLOW"
    r = C.should_halt_new_position("YELLOW", "HALT")
    assert r["halt"] is True, "组合回撤触发时必须停，即使账户还赚钱"
    assert r["reasons"] == ["组合回撤=HALT"]


def test_should_halt_scenario_d_drawdown_worse():
    """场景 D：从 2.6 万跌到 1.66 万，组合 -36%，账户仅 -17%。

    严重度必须取两个机制中更严重的那个，而不是账户口径。
    """
    # 亏 20% → 16,000 元，年化成本 12.3%，刚好踩进 ORANGE
    assert C.account_halt_level(16_000, 7) == "ORANGE"
    r = C.should_halt_new_position(
        C.account_halt_level(16_000, 7),
        "PAUSE",                            # 回撤 -36%，已超 -15%
    )
    assert r["halt"] is True
    assert r["severity"] == 3               # PAUSE 的严重度
    assert len(r["reasons"]) == 2, "两个机制都触发时，两条原因都要记"


def test_should_halt_records_both_states():
    """即使只有一个触发，另一个的状态也要记下来——复盘时要能回答「它为什么没触发」。"""
    r = C.should_halt_new_position("YELLOW", "HALT")
    assert r["halt"] is True
    assert r["both"] == {"account": "YELLOW", "drawdown": "HALT"}
    assert r["reasons"] == ["组合回撤=HALT"], "未触发的机制不该进 reasons"


def test_should_halt_not_triggered():
    """都不触发时不拦（2.4 万跌到 2.16 万：回撤 -10%、账户还赚 8%）。"""
    r = C.should_halt_new_position("NORMAL", "REDUCE")
    assert r["halt"] is False
    assert r["reasons"] == []


def test_should_halt_rejects_unknown_level():
    """拼错的级别必须抛异常，不许当 NORMAL 静默放过。"""
    import pytest
    with pytest.raises(ValueError):
        C.should_halt_new_position("ORANGE2", "OK")
    with pytest.raises(ValueError):
        C.should_halt_new_position("NORMAL", "HALF")


def test_halt_red_is_tighter_than_target_after_c_plan():
    """目标降到 8% 后，红线 15% 的含义变了（更严重），这条钉住新口径。

    年化成本 15% 时：打平需 15% 毛收益 = 目标的 1.9 倍；
    要做到 8% 净收益需 23% 毛收益 = 目标的 2.9 倍。
    """
    assert C.KPI_ANNUAL_RETURN == 0.08
    assert C.ACCOUNT_HALT_ANNUAL_COST_RED / C.KPI_ANNUAL_RETURN > 1.8


# ----------------------------------------------------------------------
# 2026-11-16 三条拍板决议的钉死断言
# ----------------------------------------------------------------------


def test_ladder_disabled_so_cost_model_holds():
    """取消分批止盈后，round_trip_cost() 的「1 买 1 卖」前提才成立。

    这是本轮最关键的一条防御：如果有人把 LADDER_ENABLED 改回 True，
    成本会从 0.502% 跳到 0.638%（年化 10.4%→13.3%），但代码不会报错。
    常量模块里的 assert 已能拦住，这里再从测试侧拦一次。
    """
    assert C.LADDER_ENABLED is False
    assert C.ORDERS_PER_ROUND_TRIP == 2

    # 2 万 / 7 只 = 2,857 元/票，往返必须是 0.502% 而不是 0.638%
    cost = C.round_trip_cost(2857)
    assert abs(cost - 0.00502) < 1e-6, f"往返成本 {cost:.6f} 偏离 0.502%"
    assert cost < 0.006, "若超 0.6%，说明成本模型又按多笔委托算了"


def test_take_profit_levels_are_ordered():
    """启动线 < 绝对止盈线，且移动止盈回撤小于启动线（否则一启动就清仓）。"""
    assert 0 < C.TAKE_PROFIT_ARM < C.TAKE_PROFIT_ALL
    assert 0 < C.TRAILING_DRAWDOWN < C.TAKE_PROFIT_ARM


def test_p3_dual_channel_constants():
    """门槛 A 双通道：笔数沿用旧常量，新增时间通道，且两者都要能用。"""
    assert C.P3_MIN_TRADES == 200
    assert C.P3_MIN_DAYS == 250
    # 分块长度必须能整除出一个合理的块数，否则自助法退化
    assert 2 <= C.P3_BOOTSTRAP_BLOCK <= 30
    assert C.P3_MIN_DAYS / C.P3_BOOTSTRAP_BLOCK >= 8
    assert 0 < C.P3_BOOTSTRAP_ALPHA < 0.5
    assert C.P3_BOOTSTRAP_ITER >= 1000, "抽样次数太少，分位数不稳"


def test_backtest_round1_excludes_untrustworthy_dims():
    """轮 1 只能用量价与资金流——财务/估值/消息/AI 历史不可信。"""
    assert C.BACKTEST_ROUND == 1
    assert set(C.ROUND1_AVAILABLE_DIMS) == {"technical", "moneyflow"}
    for bad in ("fundamental", "valuation", "news", "ai"):
        assert bad not in C.ROUND1_AVAILABLE_DIMS, f"{bad} 历史不可信，不该在轮 1 里"
    assert C.FINAPIT_MIN_MONTHS_FOR_ROUND2 >= 6


def test_giveup_fallback_consistent_with_c_plan():
    """放弃线回落区间必须低于当前目标 8%，否则"回落"不成立。"""
    lo, hi = C.GIVEUP_RETURN_FALLBACK
    assert 0 < lo < hi < C.KPI_ANNUAL_RETURN


# ----------------------------------------------------------------------
# 整手约束（2026-11-16 新增）
# ----------------------------------------------------------------------


def test_shares_always_multiple_of_lot():
    """买入股数必须是 100 的整数倍，且只能向下取整（向上会超预算）。"""
    assert C.shares_from_budget(2857, 10.0) == 200        # 285 股 → 200
    assert C.shares_from_budget(2857, 28.57) == 100       # 恰好一手
    assert C.shares_from_budget(2857, 28.58) == 0         # 差一分钱就买不起
    assert C.shares_from_budget(100000, 7.33) == 13600    # 13642 股 → 13600
    for budget, price in [(2857, 10.0), (50000, 3.14), (999, 0.99)]:
        assert C.shares_from_budget(budget, price) % C.LOT_SIZE == 0


def test_shares_from_budget_returns_zero_when_unaffordable():
    """买不起一手返回 0，不抛异常——这是真实约束，不是错误。"""
    assert C.shares_from_budget(2857, 30.0) == 0
    assert C.shares_from_budget(100, 100.0) == 0
    assert C.shares_from_budget(0, 10.0) == 0


def test_shares_from_budget_rejects_bad_price():
    """股价为 0 或负必须抛异常，不许静默返回 0 让调用方以为"买不起"。"""
    import pytest
    for bad in (0, -1.5):
        with pytest.raises(ValueError):
            C.shares_from_budget(1000, bad)


def test_min_budget_for_one_lot():
    """一手最低预算 = 股价 × 100。用于池子过滤：买不起的票不该进候选。"""
    assert C.min_budget_for_one_lot(10.0) == 1000.0
    assert C.min_budget_for_one_lot(28.57) == 2857.0


def test_seven_positions_cannot_buy_high_priced_stocks():
    """2 万 / 7 只 → 单票 2857 元 → 股价超 28.57 元买不起一手。

    这条不是"缺陷报告"，是把真实约束钉在测试里。它意味着：
    池子里高价股对 2 万本金实际不可交易，PILOT_EXEC_RATE_MIN=0.70 会因此被拉低。
    C 方案定 7 只时没算这个，P2 必须用真实股价分布复核。
    """
    budget = C.PILOT_CAPITAL / 7
    assert abs(budget - 2857.14) < 0.1
    # 28.57 元能买一手，28.58 元买不起
    assert C.shares_from_budget(budget, 28.57) == 100
    assert C.shares_from_budget(budget, 28.58) == 0
    # 50 元的票需要 5000 元一手，是单票预算的 1.75 倍
    assert C.min_budget_for_one_lot(50.0) > budget * 1.7
