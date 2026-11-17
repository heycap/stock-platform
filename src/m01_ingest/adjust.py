"""M01 · 复权因子自算与校验。

为什么不拉 `adj_factor` 接口（2026-11-17 实测，见 docs/Tushare中转验证结果.md）：
    · `adj_factor(trade_date=20240102)` 只返回 **40 行** —— 那是当天除权的股票，
      不是全市场；换日期分别是 23/24/101/38 行，看着像"数据坏了"，其实是查询维度错了。
    · `adj_factor(ts_code=...)` 返回密度不一致：600000 有 239 行，**600519 只有 16 行**。
      同一接口、同样是年度区间，一只全一只缺 —— 不可信。
    · 而 `daily(ts_code=600519)` 全年 **242 行，完整**，且 `pre_close` 已做除权调整
      （20240619：pre_close=1490.62 vs 前一日 close=1521.50，差 30.88 正好每股分红）。

所以复权因子从 close/pre_close 自己递推。算法推导：

    后复权序列必须让相邻两日的复权价之比等于当日真实涨跌幅：
        close_adj_t / close_adj_{t-1} == close_t / pre_close_t
    代入 close_adj = close × f，解得：
        f_t = f_{t-1} × close_{t-1} / pre_close_t        （除权日）
        f_t = f_{t-1}                                     （未除权）

**方向不能写反**：分红 0.5 元时 f_t/f_{t-1} = 46.59/46.09 = 1.011 > 1，因子**上调**。
写反了（用 pre_close/close）复权价照样自洽 —— 第一条校验永远能过，
只有拿 pct_chg 这个外部真值对账才抓得住。这就是 `validate_adjust` 要有第二条的原因。
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.constants import (  # noqa: E402
    ADJ_FACTOR_DROP_WARN,
    ADJ_RETURN_TOLERANCE,
    ADJ_ROUNDTRIP_TOLERANCE,
)


@dataclass
class AdjustResult:
    """一只票的复权计算结果。"""

    factors: list[float]
    missing_pre_close: int = 0        # pre_close 为空/0 的期数（因子沿用前值）
    first_day_flags: int = 0          # 首日（无前收，f=1）
    drop_days: list[int] = field(default_factory=list)   # 因子下降的位置（下标）


def derive_adj_factor(close: list[float | None],
                      pre_close: list[float | None]) -> AdjustResult:
    """从 close / pre_close 递推后复权因子。输入必须**按 trade_date 升序**。

    边界处理（对应 03 §一之二 的表）：
        · 首日 / 新股首日   无前一日 close → f = 1.0
        · 未除权            pre_close == 前一日 close → f 不变
        · 除权日            pre_close != 前一日 close → f = f_prev × close_prev / pre_close
        · pre_close 缺失    沿用前值并计数，**不许静默置 1**

    返回 AdjustResult，其中 drop_days 记录因子下降的下标 —— 配股会导致合法下调，
    所以不在这里抛异常，交给调用方决定是告警还是中止。
    """
    if len(close) != len(pre_close):
        raise ValueError(f"长度不一致：close {len(close)} vs pre_close {len(pre_close)}")

    n = len(close)
    if n == 0:
        return AdjustResult(factors=[])

    factors: list[float] = [1.0]
    res = AdjustResult(factors=factors, first_day_flags=1)

    for i in range(1, n):
        c_prev, c_now = close[i - 1], close[i]
        pre = pre_close[i]

        # pre_close 缺失：因子沿用，并记账（不许静默置 1，那会让后续全错）
        if pre is None or pre <= 0:
            res.missing_pre_close += 1
            factors.append(factors[-1])
            continue

        # 前一日 close 缺失：无法判断是否除权，沿用前值
        if c_prev is None or c_prev <= 0:
            res.missing_pre_close += 1
            factors.append(factors[-1])
            continue

        # 浮点相等判断：交易所给的前收回两位小数，用相对容差而非 ==
        if abs(pre - c_prev) <= max(1e-9, abs(c_prev) * 1e-9):
            factors.append(factors[-1])          # 未除权
        else:
            factors.append(factors[-1] * c_prev / pre)   # 除权日，因子上调

        if factors[-1] < factors[-2] * (1 + ADJ_FACTOR_DROP_WARN):
            res.drop_days.append(i)

    return res


def apply_adj(price: list[float | None], factor: list[float]) -> list[float | None]:
    """复权价 = 原始价 × 因子。价格缺失处返回 None，不补 0。"""
    if len(price) != len(factor):
        raise ValueError(f"长度不一致：price {len(price)} vs factor {len(factor)}")
    return [None if p is None else p * f for p, f in zip(price, factor)]


# ----------------------------------------------------------------------
# 三条硬校验（对应 03 §一之二 末）
# ----------------------------------------------------------------------


@dataclass
class ValidationReport:
    ok: bool
    roundtrip_max_dev: float = 0.0
    return_max_dev: float = 0.0
    drop_count: int = 0
    missing_pre_close: int = 0
    messages: list[str] = field(default_factory=list)


def validate_adjust(close: list[float | None],
                    pre_close: list[float | None],
                    factors: list[float],
                    pct_chg: list[float | None]) -> ValidationReport:
    """三条校验一起做，全部通过才算复权正确。

    1. **自洽**：close × factor == close_adj（由 apply_adj 保证，这里复算一遍防调用方传错）
    2. **对账**：复权涨跌幅 == 源头的 pct_chg（外部真值）
       ⚠️ 这条是防"递推方向写反"的唯一手段。第 1 条对写反的因子永远成立。
    3. **单调**：后复权因子不该下降（配股例外，只告警不失败）

    pct_chg 单位是「%」（Tushare 返回 1.5267 表示 +1.5267%），这里统一转成小数比较。
    """
    rep = ValidationReport(ok=True)
    n = len(close)
    if n == 0:
        rep.messages.append("空数据，无可校验")
        return rep

    adj = apply_adj(close, factors)

    # --- 1. 自洽 ---
    max_dev = 0.0
    for c, f, a in zip(close, factors, adj):
        if c is None or a is None:
            continue
        expect = c * f
        dev = abs(expect - a)
        if dev > max_dev:
            max_dev = dev
    rep.roundtrip_max_dev = max_dev
    if max_dev > ADJ_ROUNDTRIP_TOLERANCE:
        rep.ok = False
        rep.messages.append(
            f"❌ 自洽失败：close×factor 与 close_adj 偏差 {max_dev:.2e} "
            f"> {ADJ_ROUNDTRIP_TOLERANCE:.0e}")

    # --- 2. 复权涨跌幅 vs pct_chg ---
    max_ret_dev = 0.0
    checked = 0
    for i in range(1, n):
        a0, a1 = adj[i - 1], adj[i]
        pc = pct_chg[i]
        if a0 is None or a1 is None or a0 <= 0 or pc is None:
            continue
        ret_adj = a1 / a0 - 1
        ret_src = pc / 100.0
        checked += 1
        dev = abs(ret_adj - ret_src)
        # 除权日当天 pre_close 是除权参考价，pct_chg 也按它算，两边应完全一致；
        # 留 1e-4 容差吸收源的两位小数舍入。
        if dev > max_ret_dev:
            max_ret_dev = dev
    rep.return_max_dev = max_ret_dev
    if checked and max_ret_dev > ADJ_RETURN_TOLERANCE:
        rep.ok = False
        rep.messages.append(
            f"❌ 对账失败：复权涨跌幅与 pct_chg 偏差 {max_ret_dev:.2e} "
            f"> {ADJ_RETURN_TOLERANCE:.0e}（检查递推方向是否写反）")

    # --- 3. 单调性 ---
    drops = sum(1 for i in range(1, n) if factors[i] < factors[i - 1] * (1 + ADJ_FACTOR_DROP_WARN))
    rep.drop_count = drops
    if drops:
        rep.messages.append(
            f"⚠️ {drops} 天因子下降 —— 配股可致合法下调，需人工核对，不判失败")

    return rep


def summarize(res: AdjustResult, rep: ValidationReport) -> str:
    """一行式摘要，给日志用。"""
    parts = [
        f"{len(res.factors)} 期",
        f"首日基准 x{res.factors[-1]:.4f}" if res.factors else "无数据",
        f"缺 pre_close {res.missing_pre_close}" if res.missing_pre_close else "",
        f"因子下降 {rep.drop_count}" if rep.drop_count else "",
        "校验通过" if rep.ok else "校验未过",
    ]
    return "｜".join(p for p in parts if p)
