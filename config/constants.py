"""所有阈值的唯一来源。

对应文档：stock-platform/docs/02-全局常量与参数.md

铁则：业务代码只许 `from config.constants import XXX`，禁止出现裸数字。
修改任何值必须同时：
  1. 更新 docs/02-全局常量与参数.md
  2. 更新本文件
  3. 跑 tests/test_constants.py
  4. 在实验台账登记（宪法第 12 条）
"""

from __future__ import annotations

# ============================================================
# 一、交易成本（对应 02 文档 §二）
# ============================================================

COMMISSION_RATE = 0.00025       # 佣金，单边，万 2.5
COMMISSION_MIN = 5.0            # 单笔最低佣金（元）
STAMP_TAX_RATE = 0.0005         # 印花税，仅卖出，万分之五（2023-08-28 起减半）
TRANSFER_FEE_RATE = 0.00001     # 过户费，双向，万 0.1
SLIPPAGE_RATE = 0.0005          # 滑点/冲击，单边，万 5（保守估计）

# 推导值：不许手写，必须由上面算出来
ROUND_TRIP_COST = (
    COMMISSION_RATE * 2
    + STAMP_TAX_RATE
    + TRANSFER_FEE_RATE * 2
    + SLIPPAGE_RATE * 2
)
# = 0.0005 + 0.0005 + 0.00002 + 0.001 = 0.00202

# 成本红线（M00 校验用，对应战略 §0.3 的 ≤0.20%）
ROUND_TRIP_COST_REDLINE = 0.0020
ROUND_TRIP_COST_EPS = 0.0001

TRADING_DAYS_PER_YEAR = 250

# 止损提前退出对实际持有期的稀释（用于成本预算，对应 02 §二）
STOP_EXIT_RATIO = 0.30          # 假设 30% 持仓被止损提前打出
STOP_HOLD_DAYS = 5              # 被止损持仓的平均持有天数
EFFECTIVE_HOLD_WITH_STOP = (
    (1 - STOP_EXIT_RATIO) * 12 + STOP_EXIT_RATIO * STOP_HOLD_DAYS
)
# = 0.7 * 12 + 0.3 * 5 = 9.9

ANNUAL_COST_AT_12D = ROUND_TRIP_COST * (TRADING_DAYS_PER_YEAR / 12)        # ≈ 0.042
ANNUAL_COST_WITH_STOP = ROUND_TRIP_COST * (
    TRADING_DAYS_PER_YEAR / EFFECTIVE_HOLD_WITH_STOP
)                                                                          # ≈ 0.051

# --- 资金规模 → 实际成本的耦合（对应 02 §2.1，v1.4 新增）---
# 佣金"最低 5 元"在单笔金额不足时会使实际费率高于万 2.5。
# 临界单笔金额 = COMMISSION_MIN / COMMISSION_RATE，低于它 ROUND_TRIP_COST 就失效。
MIN_TICKET_FOR_RATE = COMMISSION_MIN / COMMISSION_RATE      # = 20_000 元

# 实际可投入资金（老板 2026-11-12 定）。
CAPITAL = 20_000

# --- 三个资金口径，不许混用（对应 02 §2.2）---
# 回测与 P3 主账本：判"策略成不成立"，与真实资金解耦。
BACKTEST_CAPITAL = 1_000_000
# P3 辅账本：用真实资金量预演，暴露"买不进、佣金吃掉一半"这类执行问题。
# 不参与 P3 验收，只供 P4 资金决策参考。
PILOT_CAPITAL = 20_000

# 使佣金下限不主导 8 只等权成本所需的最小本金 = MIN_TICKET_FOR_RATE × 8
MIN_VIABLE_CAPITAL = MIN_TICKET_FOR_RATE * 8                # = 160_000 元

# --- P3 辅账本门槛（对应 01 路线图 §五「门槛 B」）---
# 量的是"被资金规模摧毁到什么程度"，不是"赚多少"。
# 四项全过才能进 P4；任一项不过 = 2 万不可行。
PILOT_EXEC_RATE_MIN = 0.70          # B1 信号执行率：能实际买入的权重占比
PILOT_WEIGHT_DEV_MAX = 0.10         # B2 成交后权重偏离（10 个百分点）
PILOT_COST_MAX = 0.0035             # B3 实际往返成本率上限
PILOT_EXPECTANCY_MIN = 0.0          # B4 扣费后期望值下限（只要求不亏）

# --- 三档资金门槛（对应 02 §2.7）---
# 16 万不是"必需"，只是"成本完全等于设计基准"的完美条件。
CAPITAL_IDEAL_LINE = MIN_VIABLE_CAPITAL      # 16 万：8 只、单笔 2 万、成本 0.202%
CAPITAL_USABLE_LINE = 40_000                 # 4 万：8 只、单笔 5,000、成本 0.352%
# 2.35 万 = 7 只（单票 14.3%）、成本 0.45%，已是边缘，不单独设常量以免被当成目标

# --- 账户级熔断（对应 02 §2.8）---
# 判的是"当前资金规模下策略失效"，与"放弃线"（判策略本身失效）不同。
# 年化成本 = 单次往返成本 × 20.8 次/年。
# 红线 15% 而目标净收益 8%：光打平就要 15% 毛收益（目标的 1.9 倍），
# 要做到 8% 净收益需 23% 毛收益（目标的 2.9 倍）——那是赌博，不是策略。
ACCOUNT_HALT_ANNUAL_COST_YELLOW = 0.10       # 告警，只记录
ACCOUNT_HALT_ANNUAL_COST_ORANGE = 0.12       # 停止开新仓，只允许平仓
ACCOUNT_HALT_ANNUAL_COST_RED = 0.15          # 全部清仓，策略暂停

# --- 与「组合回撤三段式」的口径仲裁（02 §2.8.1，T17 决议 2026-11-12）---
# 系统里有两套机制会输出「停止开新仓」：账户熔断（按初始资金）与组合回撤（按峰值）。
# 三条口径已定，实现时不许自行发挥。
ACCOUNT_HALT_BASIS = "initial_capital"       # 熔断基准：本金安全优先，不按峰值
HALT_POLICY = "strict"                       # 两者并存时取严：任一触发即执行
HALT_MERGE_WITH_DRAWDOWN = False             # 成本红线与回撤 -15% 不合并（钱不够 vs 策略判错）

# 起点即处于 YELLOW 时不做每日推送，只在周报记录（02 §2.8.2）。
# 理由：2 万 / 7 只的年化成本 10.4% 天然过黄灯线，天天报会淹掉真正的告警。
HALT_YELLOW_BASELINE_SUPPRESS = True

# --- 资金变动后的再平衡（对应 02 §2.9）---
# 资金变动超过此比例，必须重算持仓数与单笔金额，不许在旧仓位上打补丁。
CAPITAL_REBALANCE_THRESHOLD = 0.20
# 回撤超过此比例时禁止补仓（与 -7% 止损逻辑冲突：一边说"跌了该卖"，一边说"跌了该买更多"）
NO_ADD_ON_DRAWDOWN_PCT = 0.10


# ============================================================
# 二、持仓与换手（对应 02 §三）
# ============================================================

TARGET_HOLD_DAYS = 12           # 目标持有中枢（交易日）
HOLD_DAYS_MIN = 5               # 最短持有（止损除外）
HOLD_DAYS_MAX = 15              # 持有区间上限
FORCE_REVIEW_DAYS = 10          # 满 10 日强制评估

TURNOVER_MAX_ANNUAL = 20        # 主动调仓口径红线
TURNOVER_WARN_ANNUAL = 20       # 超过即告警（宪法 10）
TURNOVER_ACTUAL_BUDGET = 25     # 含止损提前退出的实际周转，用于成本预算


# ============================================================
# 三、仓位与组合约束（对应 02 §四）
# ============================================================

MAX_WEIGHT_PER_STOCK = 0.15         # 单票上限（宪法 2）
MAX_WEIGHT_PER_INDUSTRY = 0.30      # 单行业上限（宪法 3）
MAX_STOCKS_PER_THEME = 2            # 同题材最多 2 只
MAX_PAIRWISE_CORR = 0.70            # 两两相关性上限
POSITION_COUNT_MAX = 12             # 持仓数上限（宪法 4，硬拒）
POSITION_COUNT_MIN = 5              # 软下限，不足时现金替代，不拒单
ENTRY_BATCH_1 = 0.60                # 首日建仓比例
ENTRY_BATCH_2 = 0.40                # 次日建仓比例
MAX_NEW_PER_DAY = 3                 # 每日新增上限

# --- 换手缓冲区（2026-11-16 新增）---
# 问题：若无缓冲，"每日取排名前 7"会让边缘名次每抖一次就产生一笔无效往返。
# 2 万本金下一笔往返 0.5%，一年抖动 20 次就是 10% 本金。
# 做法：买入门槛严、持有门槛松，形成滞回区间（hysteresis）。
#   持仓且排名 ≤ HOLD_RANK_PCT  → 继续持有
#   持仓且排名 >  HOLD_RANK_PCT  → 卖出
#   空仓且排名 ≤ BUY_RANK_PCT    → 买入
# 初值 10%/30% 为经验起点，P2 回测须扫 5/20、10/30、15/40 三档再定。
BUY_RANK_PCT = 0.10                 # 买入：进池内前 10%
HOLD_RANK_PCT = 0.30                # 持有：跌出前 30% 才卖
RANK_PCT_SCAN_CANDIDATES = (        # P2 待扫点，不是生效值
    (0.05, 0.20),
    (0.10, 0.30),
    (0.15, 0.40),
)
SINGLE_BUILD_MAX_ADV_RATIO = 0.015  # 单票建仓 ≤ 20 日均额 1.5%（宪法 18）

# 仓位上限（状态机输出）
CAP_ATTACK = 1.00
CAP_NEUTRAL = 0.60
CAP_DEFEND = 0.30
CAP_TOP_OUT = 0.10

CAP_BY_STATE = {
    "ATTACK": CAP_ATTACK,
    "NEUTRAL": CAP_NEUTRAL,
    "DEFEND": CAP_DEFEND,
    "TOP_OUT": CAP_TOP_OUT,
}

# 状态机行为约束
AVG_CAP_MIN = 0.70                  # 平均仓位下限（P2 出口条件）
AVG_CAP_ENFORCE_STAGE = "P2"        # 硬门禁生效阶段；P3 期间仅记录
AVG_CAP_EXCLUDE_FIRST_N = 20        # 计算 avg_cap 时剔除的建仓爬坡交易日数
STATE_CONFIRM_DAYS = 2              # 状态切换需连续 N 日确认（逃顶除外）
CAP_CHANGE_LIMIT = 0.25             # 每日 cap 变动上限（逃顶除外）
STATE_SWITCH_MAX_MONTHLY = 0.67     # 年均切换 ≤8 次


# ============================================================
# 四、弃权规则（对应 02 §四 / §八）
# ============================================================

ABSTAIN_CAP_THRESHOLD = 0.02        # R_p < 2% → cap ≤ 30%
ABSTAIN_EMPTY_THRESHOLD = 0.00      # R_p < 0 → 空仓
ABSTAIN_CAP_REDUCED = 0.30          # 触发降仓时的 cap 上限


# ============================================================
# 五、止盈止损与涨跌幅档位（对应 02 §五）
# ============================================================

STOP_LOSS_MAIN = -0.07              # 主板（当前策略唯一启用的档位）

# 参考值，**当前策略不启用**：创业板/科创板已进负面清单（战略 §1.2，2026-11-12 确认），
# 战略 §4.3 的 −12% 分档已删除。此值仅为将来放开时免于重算，不得用于成交判定。
STOP_LOSS_GEM_REFERENCE = -0.12     # 创业板 / 科创板（20% 涨跌幅）

# --- 止盈结构（2026-11-16 老板拍板：2 万本金下取消分批止盈）---
#
# ⛔ 为什么改：原设计 +8% 减 1/3、+15% 再减 1/3、剩余 1/3 交移动止盈，
# 单票完整交易最多 1 买 + 3 卖 = 4 笔委托。但 2,857 元一票、每段卖出仅 952 元，
# 952 × 万2.5 = 0.24 元 < 5 元下限，每段都按 5 元收。
# 实测期望佣金从 0.35% 抬到 0.455%、滑点 0.10% 抬到 0.130%，
# 往返 0.502% → 0.638%（年化 10.4% → 13.3%；含止损口径 16.1%，越过 15% 红线）。
# 8% 净目标下毛收益须做 21.3%，数学上不自洽。
#
# 决议：单笔一次卖出，委托笔数恒为 2（1 买 1 卖）。成本模型 round_trip_cost()
# 正好按 2 笔推导，改完反而变对了——不需要新的成本函数。
#
# 触发顺序（任一满足即全仓卖出）：
#   1. 止损 −7%
#   2. 绝对止盈 +15%
#   3. 移动止盈：自达到 +8% 起跟踪，自最高点回撤 5% 清仓
#   4. 时间止盈：满 12 日且尚未启动移动止盈
LADDER_ENABLED = False              # 分批止盈开关。True 时成本模型失效，见上
TAKE_PROFIT_ARM = 0.08              # 移动止盈启动线（原 TAKE_PROFIT_1，不再减仓）
TAKE_PROFIT_ALL = 0.15              # 绝对止盈：全仓一次卖出（原 TAKE_PROFIT_2）
TRAILING_DRAWDOWN = 0.05            # 自最高点回撤 5% 全仓清仓
ORDERS_PER_ROUND_TRIP = 2           # 1 买 1 卖。成本模型按此推导，改它必须重算全部成本

# 成本模型的前提校验：ladder 开启时委托数 > 2，round_trip_cost() 会低估
assert not LADDER_ENABLED, (
    "分批止盈已启用，但 round_trip_cost() 是按 1 买 1 卖推导的，"
    "会低估分段卖出的最低佣金。启用前必须先实现 expected_round_trip_cost()。"
)
assert ORDERS_PER_ROUND_TRIP == 2, "round_trip_cost() 硬编码 1 买 1 卖，改委托数须同步改函数"

GAP_UP_SKIP = 0.05                  # 高开 >5% 跳过买入
GAP_DOWN_SKIP = -0.03               # 低开 <-3% 跳过买入

# 板块标识（撮合引擎与股票池过滤共用）
BOARD_MAIN = "MAIN"
BOARD_GEM = "GEM"
BOARD_STAR = "STAR"
BOARD_BSE = "BSE"
BOARD_ST = "ST"

# 生效的止损表：只含当前策略实际启用的板块。
# 「排除双创」在这里表现为"表里根本没有那个键"，而不是一个布尔开关——
# 结构上不存在，就没有被误用的可能（比 EXCLUDE_GEM 更硬）。
STOP_LOSS_BY_BOARD = {
    BOARD_MAIN: STOP_LOSS_MAIN,
}


def get_stop_loss(board: str) -> float:
    """按板块取止损线。未启用的板块明确抛异常，不返回默认值。

    为什么要抛异常而不是兜底：若返回主板 −7%，20% 涨跌幅板块会被日内噪声打掉，
    属于静默错误；若不返回，撮合引擎会 KeyError，问题立即暴露。
    """
    if board not in STOP_LOSS_BY_BOARD:
        raise NotImplementedError(
            f"板块 {board} 未启用止损档位。当前策略仅交易主板"
            f"（创业板/科创板/北交所已排除，见战略 §1.2）。"
            f"若确需放开，必须先恢复 STOP_LOSS_BY_BOARD 分档并重跑板块分层回测。"
        )
    return STOP_LOSS_BY_BOARD[board]

# 涨跌幅档位：必须参数化，不得用单一 10% 档（战略 §4.5）
LIMIT_PCT_MAIN = 0.10
LIMIT_PCT_GEM = 0.20
LIMIT_PCT_BSE = 0.30

# ⛔ 2026-11-17 修：主板 ST 的涨跌幅**变过**，不是常数。
#
# 依据（官方，已核）：
#   上交所《交易规则（2026 年修订）》2026-04-24 发布、**2026-07-06 实施**：
#   「将主板风险警示股票价格涨跌幅限制比例由 5% 调整为 10%」
#   来源：sse.com.cn/aboutus/mediacenter/hotandd/c/c_20260424_10816474.shtml
#   旁证：央视网 2026-07-06《A股交易新规今起施行》、中国经济网同日报道
#
# 所以回测跨 2016–2026 时，ST 涨跌幅按日期分两段，不能用一个常量：
#   < 2026-07-06 : 主板 ST ±5%
#   >= 2026-07-06: 主板 ST ±10%（与主板普通股一致）
#   科创板 / 创业板 ST 全程 ±20%；北交所 ST ±30%（本次未变）
#
# 当前策略把 ST 排除在池外，所以这条不影响选股；但两点必须对：
#   ① 校验数据源给的 limit_up/limit_down 时要用对档位
#   ② 将来若放开 ST，按日期取值才不会算错涨跌停
LIMIT_PCT_ST_BEFORE_20260706 = 0.05    # 历史口径
LIMIT_PCT_ST_SINCE_20260706 = 0.10     # 现行口径
LIMIT_PCT_ST_SWITCH_DATE = "20260706"  # 切换日，YYYYMMDD（与全库日期格式一致）
LIMIT_PCT_ST = LIMIT_PCT_ST_SINCE_20260706   # 现行值，仅用于"今天"的口径

LIMIT_PCT_BY_BOARD = {
    BOARD_MAIN: LIMIT_PCT_MAIN,
    BOARD_GEM: LIMIT_PCT_GEM,
    BOARD_STAR: LIMIT_PCT_GEM,
    BOARD_ST: LIMIT_PCT_ST,
    BOARD_BSE: LIMIT_PCT_BSE,
}


def get_limit_pct(board: str, trade_date: str) -> float:
    """按板块 **和日期** 取涨跌幅档位。

    为什么必须带日期：主板 ST 在 2026-07-06 由 5% 放宽到 10%（见上方依据）。
    用固定表去回测跨该日期区间的历史，会给 2026 年 7 月前的 ST 股算出错误的涨跌停价，
    进而让「一字板不可成交」的判断失效——**不报错，只是回测悄悄和实盘不一致**。

    trade_date 用 YYYYMMDD 字符串（与全库日期格式一致，可直接字符串比较）。
    """
    if board not in LIMIT_PCT_BY_BOARD:
        raise NotImplementedError(
            f"板块 {board} 无涨跌幅档位。若为新增板块，先补 LIMIT_PCT_BY_BOARD。"
        )
    if board != BOARD_ST:
        return LIMIT_PCT_BY_BOARD[board]

    d = str(trade_date).replace("-", "")
    if len(d) != 8 or not d.isdigit():
        raise ValueError(f"trade_date 应为 YYYYMMDD，实际 {trade_date!r}")
    return (
        LIMIT_PCT_ST_SINCE_20260706
        if d >= LIMIT_PCT_ST_SWITCH_DATE
        else LIMIT_PCT_ST_BEFORE_20260706
    )

# --- 交易制度：整手与价格档位（2026-11-16 新增）---
#
# 为什么必须显式建模：M03 之前直接按金额下单，等于假设可以买 3.7 股。
# 真实规则是「买入必须 100 股整数倍」，这会引出两个后果：
#   ① 小资金买不起高价股一手 → 信号执行率（PILOT_EXEC_RATE_MIN）被系统性拉低
#   ② 按金额算的仓位会被整手取整向下截断 → 实际仓位低于目标，avg_cap 偏低
#
# 取整方向只能是**向下**：向上会超出可用资金。所以整手约束天然带一个
# 「取整损耗」，在 2 万本金下这个损耗不可忽略（一只 30 元的票，2857 元只够买 95 股 → 0 股）。
LOT_SIZE = 100                      # 一手 = 100 股，买入必须为其整数倍
PRICE_TICK_MAIN = 0.01              # 报价最小变动单位：沪深 0.01 元
# 碎股规则：卖出时不足一手的部分必须一次性全额卖出，不能拆
ODD_LOT_MUST_SELL_ALL = True

# 涨停价取整规则（用于自己算 limit_up/limit_down，BaoStock 不直供）
# 沪深：四舍五入到 0.01 元；北交所：向下取整。当前策略只做主板，但显式写下来防错。
LIMIT_PRICE_ROUNDING = {
    BOARD_MAIN: "round_half_up",
    BOARD_GEM: "round_half_up",
    BOARD_STAR: "round_half_up",
    BOARD_ST: "round_half_up",
    BOARD_BSE: "floor",            # 涨停：向下取整
}

# ⛔ 跌停价单独一张表：北交所**不是**同样向下取整。
#
# 2026-11-18 自算对账实测（8 只北交所票全命中，修正前整体一致率仅 16.7%）：
#   pre=17.93 → ×0.7 = 12.551 → 数据源 12.56（向上）
#   pre=29.92 → ×0.7 = 20.944 → 数据源 20.95（向上）
# 即：北交所涨停向下、跌停向上，两个方向都往「区间更宽」取整。
#
# 这个规则**不是交易所原文**，是从数据源 `stk_limit` 反推出来的，
# 依据是「不这么算就有 83% 的北交所行对不上」。原文待复核（见 A股制度清单 坑 2）。
LIMIT_PRICE_ROUNDING_DOWN = {
    BOARD_MAIN: "round_half_up",
    BOARD_GEM: "round_half_up",
    BOARD_STAR: "round_half_up",
    BOARD_ST: "round_half_up",
    BOARD_BSE: "ceiling",          # 跌停：向上取整
}


def shares_from_budget(budget: float, price: float) -> int:
    """给定预算与股价，算能买几股（整手向下取整）。

    这是 M03/M06 唯一合法的股数计算入口。禁止在业务代码里写 `int(金额/价格)`——
    那会漏掉整手约束，让回测假设「可以买 3.7 股」，系统性高估小资金的可执行性。

    返回 0 表示买不起一手（不是错误，是真实约束）。
    """
    if price <= 0:
        raise ValueError(f"股价必须为正，实际 {price}")
    if budget <= 0:
        return 0
    lots = int(budget // (price * LOT_SIZE))
    return lots * LOT_SIZE


def min_budget_for_one_lot(price: float) -> float:
    """买一手所需的最低预算（不含费用）。用于池子过滤：买不起的票不该进候选。"""
    if price <= 0:
        raise ValueError(f"股价必须为正，实际 {price}")
    return price * LOT_SIZE


# ============================================================
# 六、六维权重（对应 02 §六）
# ============================================================

W_TECH = 0.45
W_FLOW = 0.25
W_NEWS = 0.15
W_FUND = 0.07
W_VAL = 0.03
W_AI = 0.05

# 大盘环境权重必须为 0（移出打分，交给仓位模块；战略 §6 架构红线）
W_MARKET = 0.0

DIM_WEIGHTS = {
    "tech": W_TECH,
    "flow": W_FLOW,
    "news": W_NEWS,
    "fund": W_FUND,
    "val": W_VAL,
    "ai": W_AI,
}

MIN_FACTORS_PER_DIM = 2         # P2 阶段每维至少 2 个因子
DIM_ZSCORE_BEFORE_WEIGHT = True # 加权前必须先做截面 zscore


# ============================================================
# 七、评级校准（对应 02 §七）
# ============================================================

RATING_A_MIN = 0.05
RATING_B_MIN = 0.03
RATING_C_MIN = 0.01

CALIB_BUCKETS = 10
CALIB_MIN_SAMPLES = 200
CALIB_USE_PERCENTILE = True     # 必须按当日百分位分组，不得用绝对分数


# ============================================================
# 八、风控三段式（对应 02 §九）
# ============================================================

DD_SOFT = 0.12                  # 软线（报告标注）
DD_CUT_HALF = -0.08             # 仓位降 50%
DD_NO_NEW = -0.12               # 停止新开仓
DD_HALT = -0.15                 # 暂停策略，全面复盘
DD_REDUCE_RATIO = 0.50          # 触发 −8% 时的仓位乘数


# ============================================================
# 九、事件窗口（对应 02 §十）
# ============================================================

EVENT_WINDOWS = {
    "report":   {"no_buy": (-3, +1), "hold_action": "halve_at", "halve_offset": -1},
    "unlock":   {"no_buy": (-5, +1), "hold_action": "halve_at", "halve_offset": -2},
    "reduce":   {"no_buy": (0, +5),  "hold_action": "clear"},
    "meeting":  {"no_buy": (-2, +1), "hold_action": "none"},
    "dividend": {"no_buy": (-1, +1), "hold_action": "none"},
    "index":    {"no_buy": (-5, 0),  "hold_action": "downweight"},
}

EVENT_TYPES = tuple(EVENT_WINDOWS.keys())


# ============================================================
# 十、因子五道门（对应 02 §十一）
# ============================================================

GATE_IC_MIN = 0.03
GATE_IC_FORWARD_DAYS = 10
GATE_MONOTONIC_GROUPS = 5
GATE_MONOTONIC_MIN_SPEARMAN = 0.80
GATE_STABLE_MONTHS = 8
GATE_STABLE_WINDOW = 12
GATE_INCREMENTAL_MAX_CORR = 0.70

# 因子必须绑定到以下四条假设之一（宪法 1）
HYPOTHESES = ("H1", "H2", "H3", "H4")

# --- 大单口径：必须与 Tushare moneyflow 字段严格对齐（宪法 B4）---
#
# ⛔ 2026-11-16 修：原写 LARGE_ORDER_THRESHOLD = 1_000_000 并称"大单"，
# 但 Tushare 官方分档是——小单 <5万、中单 5–20万、大单 20–100万、特大单 ≥100万。
# 即：≥100 万属特大单（elg），大单（lg）只有 20–100 万。
# 旧写法把阈值和字段错配一档，用它筛"大单"实际筛的是特大单，反之亦然。
# 来源：https://tushare.pro/document/2?doc_id=170（2026-11-16 核对）
LARGE_ORDER_MIN = 200_000           # 大单下界：20 万
LARGE_ORDER_MAX = 1_000_000         # 大单上界：100 万（达到即转特大单）
LARGE_ORDER_FIELD = "lg"            # 对应 buy_lg_amount / sell_lg_amount
ELG_ORDER_MIN = 1_000_000           # 特大单下界：100 万，字段 elg，MVP 不用，留档
LARGE_ORDER_SOURCE = "tushare_moneyflow"
# 单位：moneyflow 的 *_amount 是万元，入库前乘 MONEYFLOW_SOURCE_UNIT


# ============================================================
# 十一、KPI 与验收门禁（对应 02 §十二）
# ============================================================
#
# ⛔ 2026-11-12 老板选定「C 方案 · 降目标」：年化 15% → 8%。
# 不是微调，是承认 2 万本金做不到 15%。本段数字随之下调，
# 原因见 02 §2.5–2.7。下调后夏普 0.45，仅略高于沪深300长期水平。

KPI_ANNUAL_RETURN = 0.08        # C 方案目标（原 0.15）。2万×8% ≈ 一年 1,600 元
KPI_VOL_MAX = 0.13
KPI_MAX_DD = 0.15
KPI_SHARPE = 0.45               # (8%-2%)/13.9% = 0.43（原 1.0）
KPI_CALMAR = 0.55               # 8.3%/15% = 0.55（原 1.0）
KPI_EXPECTANCY = 0.16           # 每笔净 0.398% ÷ L 2.5% = 0.159R（原 0.28）
KPI_PROFIT_LOSS_RATIO = 2.4     # 不变：k=2.4 时年化 8.3% 仍达标

P2_SHARPE_MIN = 0.35            # 取最终目标的 78%（原 0.80）

# --- P3 门槛 A 的双通道（2026-11-16 老板拍板，对应 01 §五）---
# 原口径「3 个月攒 200 笔」算术不成立：7 只 × 12 天 → 60 交易日仅约 5 个周期 ≈ 35 笔，
# 攒满 200 笔需约 348 个交易日 ≈ 16.6 个月。故加时间通道，任一满足即通过。
# 笔数门槛沿用 P3_MIN_TRADES，不另立常量（同一个数字只能有一个名字）。
P3_MIN_TRADES = 200             # 不变：统计功效要求与资金无关
P3_MIN_DAYS = 250               # 新增：时间通道最少交易日（约一年）
P3_BOOTSTRAP_BLOCK = 10         # Block Bootstrap 分块长度（交易日），保留日收益自相关
P3_BOOTSTRAP_ITER = 10_000      # 自助抽样次数
P3_BOOTSTRAP_ALPHA = 0.05       # 取 5% 分位作单侧下界
P3_BOOTSTRAP_SEED = 42          # 固定种子，保证结果可复现

# --- 回测轮次（2026-11-16 老板拍板，对应 M08 §0）---
# 历史财报是修正后值，抓不到原始版本 → 轮 1 只跑历史可信的维度。
BACKTEST_ROUND = 1
ROUND1_AVAILABLE_DIMS = ("technical", "moneyflow")
FINAPIT_MIN_MONTHS_FOR_ROUND2 = 6   # 攒满 6 个月无断档 PIT 才可进轮 2

GIVEUP_K = 1.8
GIVEUP_WINRATE = 0.40
GIVEUP_RETURN_FALLBACK = (0.04, 0.06)   # 目标已是 8%，回落到 4-6%（原 8-10%）
GIVEUP_NEGATIVE_QUARTERS = 2

# C 方案下 2 万 / 7 只的年化成本 = 10.4%，已超黄灯 10%。
# 这是 2 万本金的必然结果（成本占目标收益 130%），不是 bug。
# 报告必须如实显示，不许隐藏。
C_PLAN_YELLOW_FROM_START = True

RF_ANNUAL = 0.02
RISK_PER_TRADE = 0.025          # 单笔风险 2.5%（用于 R 倍数换算）


# ============================================================
# 十二、股票池过滤（对应 02 §十三）
# ============================================================

MIN_LIST_DAYS = 180
MIN_AVG_AMOUNT_20D = 50_000_000     # 5000 万元（战略 §1.2）。曾误写为 500 万，差 10 倍
EXCLUDE_ST = True
EXCLUDE_BSE = True
EXCLUDE_GEM = True                  # 创业板/科创板已排除（战略 §1.2，2026-11-12 确认）
EXCLUDE_SUSPENDED = True

# --- 池子构造方式（对应 02 §十三.3，v1.4 新增）---
# 池子不是一张表，而是一个查询函数：数据层拉全量主板，查询时按规则过滤。
ADV_WINDOW = 20                     # 日均成交额均值窗口（交易日）
POOL_MIN_TOTAL_MV = 3_000_000_000   # 总市值下限 30 亿元（**暂定**，待 T15 用实测分布定稿）
POOL_REBALANCE = "month_end"        # 池子按月末快照重平衡，期内固定
POOL_SNAPSHOT_TABLE = "pool_snapshot"
# 拉数起始日必须早于回测起始日的天数：20 日均成交额 + 缓冲。
# 两者相等会导致第一个快照的 ADV 无数据，全池为空。
POOL_SNAPSHOT_LEAD_DAYS = 60

# --- ST 时点判定的数据源（对应 M01 §7.2.1）---
# "namechange" = A 方案（首选，直接给名称变更历史）
# "limit_price" = B 方案（降级：用 limit_up/pre_close ≈ 1.05 反推，仅主板可靠）
# 报告必须显示实际使用的方案；为空视为配置错误。
ST_SOURCE = "namechange"
ST_SOURCE_ALLOWED = ("namechange", "limit_price")

# --- B 方案（limit_price 反推）的判定阈值 ---
# 主板 ST 涨跌幅在 2026-07-06 前是 ±5%，正常股 ±10%。用 limit_up / pre_close 反推：
#   落在 1.04–1.07  → 判为 ST
#   落在 1.085–1.11 → 判为正常
# 区间放宽是因为涨跌停价要四舍五入到 0.01 元：股价 0.33 时 0.33×1.05=0.3465→0.35，
# 比值变成 1.0606，不能死卡 1.05。
ST_LIMIT_RATIO_MIN = 1.04
ST_LIMIT_RATIO_MAX = 1.07
NORMAL_LIMIT_RATIO_MIN = 1.085
NORMAL_LIMIT_RATIO_MAX = 1.11


# ============================================================
# 十三、字段长度与工程约定
# ============================================================

DATE_FMT = "%Y%m%d"
DATE_LEN = 8
STOCK_CODE_LEN = 9              # 如 600519.SH

# --- 金额单位（见 03-数据契约 §十三）---
#
# ⛔ 2026-11-16 修：原来 03 写"库内千元、计算前转"，M01 写"入库统一转元"，
# 两句话同时成立是不可能的。隐性不统一不会报错，但流动性门槛会差 1000 倍，
# 且这类错误"看起来一切正常"——所以统一为**入库即元**，只在 M01 转一次。
#
# 约定：带 _SOURCE_ 的是数据源原始单位，带 _DB_ 的是入库后单位。
# 业务代码一律假定库内已是元，只读 DB 单位，不许再乘除。
AMOUNT_SOURCE_UNIT = 1_000        # Tushare daily.amount 原始：千元
MV_SOURCE_UNIT = 10_000           # Tushare daily_basic.total_mv/circ_mv 原始：万元
MONEYFLOW_SOURCE_UNIT = 10_000    # Tushare moneyflow.*_amount 原始：万元
PRICE_SOURCE_UNIT = 1             # 价格原始就是元
VOL_SOURCE_UNIT = 100             # Tushare daily.vol 原始：手（1 手 = 100 股）

# ⛔ 2026-11-17 修：BaoStock 的单位与 Tushare **完全不同**，不能共用上面那套。
#
# 实测（sh.600000，2024-01-02）：
#   close = 6.60     元
#   volume = 22,066,700   ← 是「股」，不是手
#   amount = 146,066,303  ← 是「元」，不是千元
#   均价 = 146066303 / 22066700 = 6.619 元，落在当日 6.60–6.65 之间 ✅
#
# 踩过的坑：第一版直接套 Tushare 的 AMOUNT_SOURCE_UNIT=1000 处理 BaoStock，
# 结果 amount 多乘了 1000，单位校验算出「均价/收盘 = 10.00」——差 10 倍而非 1000 倍，
# 因为这个坑被「vol 是手」和「amount 是元」两处错误正好部分抵消。
# **两处错互相掩盖，比一处错更难发现。**
#
# 2026-11-17 起 BaoStock 不再是主源，这组系数仅保留给交叉校验脚本用。
BAOSTOCK_AMOUNT_SOURCE_UNIT = 1      # BaoStock amount 原始就是元
BAOSTOCK_VOL_SOURCE_UNIT = 1         # BaoStock volume 原始就是股（除以 100 转手）

# --- 数据源取数节流（秒）---
# BaoStock 有 IP 层限流，并发采集会被拉黑（实测有人触发错误码 10001011），
# 所以必须单线程 + 温和间隔。0.15 秒/次 ≈ 6.7 次/秒，实测稳定。
# Tushare 按积分档位限频，另见 scripts/check_tushare.py 的 --throttle。
BAOSTOCK_THROTTLE_SECONDS = 0.15

# --- 主数据源与取数约束（2026-11-17）---
#
# 主源 = Tushare 中转（老板拍板接受，非官方直连、无 SLA，降级路径见 M01 §坑表）。
# BaoStock 降为交叉校验，不再参与日常拉数。
DATA_SOURCE_PRIMARY = "tushare"
DATA_SOURCE_VALIDATE = "baostock"

# 单次请求行数上限：官方 6000，中转服务本地校验也拦在 6000。
#
# ⚠️ 默认值是 5000，而全市场有 5300+ 只 —— **每次静默丢 300 多只，不报错**。
# 实测：daily_basic 不传 limit 得 5000 行（恰好命中上限），传 6000 得 5329 行。
# 所以业务代码**必须显式传 6000**，不能依赖默认值。
#
# 超限（如 9000）有时报 400「exceeds official maximum」、有时放行 ——
# 中转的入参校验不稳定，**不能靠"超限被拒"兜底**，只能自己写死。
TUSHARE_MAX_LIMIT = 6000
TUSHARE_DEFAULT_LIMIT = 5_000     # 仅用于说明"默认值会截断"，禁止直接使用

# 全市场股票数下限（2024 年后约 5300–5400）。低于此值说明被截断了。
MIN_FULL_MARKET_ROWS = 5_000

# ⛔ 429 有**两种形态**，2026-11-17 实测分开处理（血泪教训）：
#
#   A 形态 [edge_conn_limit] + retry_after=1  → 并发过高，等 1 秒即可
#   B 形态 "您请求速度过快" 且**无 retry_after** → 滑动窗口配额，需指数退避
#
# B 形态才是主要障碍。实测固定 1 秒等待 ×3 次完全不够：
#   种子期 40 天里失败 11 天，全是这个原因。
#   打爆后静默 90 秒，再以 3 秒间隔试，**前 7 次仍 429**，约 2 分钟惩罚窗口。
#
# 另：限流按**接口独立**。同一次测试里 daily_basic 通、
# daily/stk_limit/trade_cal 全 429 —— 配额不共享，不能指望"少打一个就腾额度"。
TUSHARE_RETRY_MAX = 6             # 指数退避下 6 次累计等待约 5+10+20+40+60=135 秒
TUSHARE_RETRY_DEFAULT_WAIT = 5    # 无 retry_after 时的首次退避（秒），指数增长
TUSHARE_RATE_EST_SLOW = 8         # 次/分钟，daily 这类重接口实测约 10 次/分，压到 8 更诚实
TUSHARE_RATE_EST_FAST = 15        # 次/分钟，轻接口（trade_cal）可到 15–20
TUSHARE_DEFAULT_THROTTLE = 2.0    # 默认每次请求后等待（秒），约 30 次/分上限

AMOUNT_DB_UNIT = 1                # daily_bar.amount 入库为元（M01 已乘 1000）
MV_DB_UNIT = 1                    # total_mv / circ_mv 入库为元（M01 已乘 10000）
PRICE_DB_UNIT = 1                 # 价格入库为元
# 库内 vol 每 1 单位代表多少股。= 100 表示单位是「手」（与 Tushare 一致，
# 便于将来两源混用时不打架）。BaoStock 原始给「股」，M01 入库时除以 100。
VOL_DB_UNIT = LOT_SIZE

# --- 复权因子口径（2026-11-17 新增）---
#
# 不调用 adj_factor 接口，从 daily 的 close/pre_close 递推。原因见 03 §一之二：
#   按 trade_date 查 → 只返回当天除权股（40 行），不是全市场
#   按 ts_code 查   → 返回密度不一致（600000 有 239 行，600519 只有 16 行）
# 而 daily 每天全市场完整（600519 全年 242 行），且 pre_close 已做除权调整。
ADJ_SOURCE_DERIVED = "derived"    # 自算（唯一合法口径）
ADJ_SOURCE_VENDOR = "vendor"      # 数据源给的，仅校验用，不入主口径

# 复权价自洽容差：close × adj_factor 与 close_adj 的最大允许偏差
ADJ_ROUNDTRIP_TOLERANCE = 1e-6
# 复权涨跌幅与 pct_chg 的容差。**这条才是防递推写反的关键**：
# 自己算的因子与自己的复权价天生自洽，第一条永远能过；只有拿外部 pct_chg 对账才抓得住。
ADJ_RETURN_TOLERANCE = 1e-4
# 因子日环比下降超过此值即告警（配股可致合法下调，需人工核）
ADJ_FACTOR_DROP_WARN = -1e-9

# 单位校验用的容差：成交额 / (成交量×100股) 应落在当日最低价~最高价之间，
# 偏离超此比例说明单位错了（差 1000 倍会直接爆掉）。
UNIT_CHECK_PRICE_RATIO_MIN = 0.85
UNIT_CHECK_PRICE_RATIO_MAX = 1.15
UNIT_CHECK_PASS_RATE = 0.98       # 至少 98% 的记录通过才算单位正确


# ============================================================
# 十四、推导函数（不许在业务代码里重算这些）
# ============================================================

def round_trip_cost(per_position_amount: float) -> float:
    """给定单笔金额的真实往返成本。

    为什么必须有这个函数：ROUND_TRIP_COST 是常数 0.202%，但它隐含
    "单笔 ≥ MIN_TICKET_FOR_RATE" 的前提。小资金（辅账本）下该前提不成立，
    用常数会把成本低估一半以上，进而高估收益。

    回测（100 万，单笔 12.5 万）用常数没问题；辅账本必须用本函数。
    """
    if per_position_amount <= 0:
        raise ValueError(f"单笔金额必须为正，实际 {per_position_amount}")
    comm = max(per_position_amount * COMMISSION_RATE, COMMISSION_MIN)
    one_way = comm / per_position_amount
    return one_way * 2 + STAMP_TAX_RATE + TRANSFER_FEE_RATE * 2 + SLIPPAGE_RATE * 2


def annual_cost(per_position_amount: float) -> float:
    """年化成本。用于账户熔断判定（02 §2.8）。"""
    return round_trip_cost(per_position_amount) * (TRADING_DAYS_PER_YEAR / TARGET_HOLD_DAYS)


def min_capital_for_cost(target_cost: float, n_positions: int) -> float:
    """给定成本上限与持仓数，算出所需最小资金（02 §2.7）。

    用二分法，因为 round_trip_cost 里的 max() 使其分段、不可解析求解。
    注意：n_positions 由"单票 ≤ MAX_WEIGHT_PER_STOCK"决定，至少 7 只。
    """
    if not (0 < target_cost < 1):
        raise ValueError(f"目标成本应为 (0,1) 的比例，实际 {target_cost}")
    lo, hi = 100.0, 10_000_000.0
    for _ in range(80):
        mid = (lo + hi) / 2
        if round_trip_cost(mid) > target_cost:
            lo = mid
        else:
            hi = mid
    return hi * n_positions


def account_halt_level(capital: float, n_positions: int) -> str:
    """账户熔断级别：NORMAL / YELLOW / ORANGE / RED（02 §2.8）。

    注意这是**账户级**判定，与单票 −7% 止损、与放弃线（策略失效）都不是一回事。
    """
    if n_positions <= 0:
        raise ValueError("持仓数必须为正")
    ann = annual_cost(capital / n_positions)
    if ann >= ACCOUNT_HALT_ANNUAL_COST_RED:
        return "RED"
    if ann >= ACCOUNT_HALT_ANNUAL_COST_ORANGE:
        return "ORANGE"
    if ann >= ACCOUNT_HALT_ANNUAL_COST_YELLOW:
        return "YELLOW"
    return "NORMAL"


def should_halt_new_position(account_level: str, drawdown_level: str) -> dict:
    """「是否停止开新仓」的唯一入口（02 §2.8.1）。

    两个输入各自是独立机制的判定结果：
      account_level  : NORMAL / YELLOW / ORANGE / RED  （账户成本熔断，按初始资金）
      drawdown_level : OK / REDUCE / HALT / PAUSE      （组合回撤三段式，按峰值）

    返回 {"halt": bool, "reasons": [...], "severity": int}
    reasons 必须同时记录**两个**机制的状态，而不只记触发的那个——
    复盘时要能看出「另一个当时为什么没触发」。
    """
    order_acc = {"NORMAL": 0, "YELLOW": 1, "ORANGE": 2, "RED": 3}
    order_dd = {"OK": 0, "REDUCE": 1, "HALT": 2, "PAUSE": 3}
    if account_level not in order_acc:
        raise ValueError(f"未知的账户熔断级别：{account_level}")
    if drawdown_level not in order_dd:
        raise ValueError(f"未知的回撤级别：{drawdown_level}")

    # 取严：任一机制要求「停开新仓」即停。ORANGE 及以上 / HALT 及以上 都要求停。
    acc_halts = order_acc[account_level] >= order_acc["ORANGE"]
    dd_halts = order_dd[drawdown_level] >= order_dd["HALT"]

    if HALT_POLICY != "strict":
        raise NotImplementedError("当前只实现 strict 策略，其余策略未经论证，不许启用")

    reasons = []
    if acc_halts:
        reasons.append(f"账户熔断={account_level}")
    if dd_halts:
        reasons.append(f"组合回撤={drawdown_level}")
    return {
        "halt": acc_halts or dd_halts,
        "reasons": reasons,                    # 只列触发的
        "severity": max(order_acc[account_level], order_dd[drawdown_level]),
        "both": {"account": account_level, "drawdown": drawdown_level},   # 两个都记
    }


# ============================================================
# 十五、模块版本
# ============================================================

CONSTANTS_VERSION = "1.12"
CONSTANTS_SOURCE_DOC = "docs/02-全局常量与参数.md"
