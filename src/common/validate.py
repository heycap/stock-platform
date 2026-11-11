"""启动自检：所有常量一致性断言集中在这里。

设计原则：任何一条不过 → 抛异常，进程退出。**不许降级为警告**（M00 §5 坑表）。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

from config import constants as C
from config.settings import PROJECT_ROOT


class ConstantError(RuntimeError):
    """常量自检失败。"""


def _check(cond: bool, msg: str) -> None:
    if not cond:
        raise ConstantError(msg)


def validate_weights_sum(tol: float = 1e-9) -> None:
    total = sum(C.DIM_WEIGHTS.values())
    _check(
        abs(total - 1.0) < tol,
        f"六维权重之和应为 1.0，实际 {total!r}。请检查 DIM_WEIGHTS。",
    )
    _check(
        C.W_MARKET == 0.0,
        f"W_MARKET 必须为 0（大盘环境移出打分，战略 §6 架构红线），实际 {C.W_MARKET}",
    )


def validate_round_trip_cost() -> None:
    _check(
        C.ROUND_TRIP_COST <= C.ROUND_TRIP_COST_REDLINE + C.ROUND_TRIP_COST_EPS,
        f"单笔往返成本 {C.ROUND_TRIP_COST:.5f} 超出红线 "
        f"{C.ROUND_TRIP_COST_REDLINE + C.ROUND_TRIP_COST_EPS:.5f}（战略 §0.3）",
    )


def validate_stop_loss_by_board() -> None:
    for board in (C.BOARD_MAIN, C.BOARD_GEM, C.BOARD_STAR):
        _check(
            board in C.STOP_LOSS_BY_BOARD,
            f"缺少板块 {board} 的止损档位（STOP_LOSS_BY_BOARD）",
        )
    _check(
        C.STOP_LOSS_MAIN == C.STOP_LOSS_BY_BOARD[C.BOARD_MAIN],
        "主板止损与 STOP_LOSS_BY_BOARD 不一致",
    )
    _check(
        C.STOP_LOSS_GEM == C.STOP_LOSS_BY_BOARD[C.BOARD_GEM],
        "创业板止损与 STOP_LOSS_BY_BOARD 不一致",
    )
    for board, pct in C.STOP_LOSS_BY_BOARD.items():
        _check(pct < 0, f"板块 {board} 止损必须为负数，实际 {pct}")


def validate_limit_pct_by_board() -> None:
    required = (C.BOARD_MAIN, C.BOARD_GEM, C.BOARD_STAR, C.BOARD_ST, C.BOARD_BSE)
    for board in required:
        _check(board in C.LIMIT_PCT_BY_BOARD, f"缺少板块 {board} 的涨跌幅档位")
    _check(
        C.LIMIT_PCT_BY_BOARD[C.BOARD_MAIN] < C.LIMIT_PCT_BY_BOARD[C.BOARD_GEM],
        "主板涨跌幅应小于双创（§4.5 分板块要求）",
    )
    _check(
        C.LIMIT_PCT_BY_BOARD[C.BOARD_GEM] < C.LIMIT_PCT_BY_BOARD[C.BOARD_BSE],
        "创业板涨跌幅应小于北交所",
    )


def validate_cap_ordering() -> None:
    caps = [
        ("ATTACK", C.CAP_ATTACK),
        ("NEUTRAL", C.CAP_NEUTRAL),
        ("DEFEND", C.CAP_DEFEND),
        ("TOP_OUT", C.CAP_TOP_OUT),
    ]
    for (n1, v1), (n2, v2) in zip(caps, caps[1:]):
        _check(v1 > v2, f"仓位上限必须递减：{n1}={v1} 应 > {n2}={v2}")
    for name, v in caps:
        _check(0.0 <= v <= 1.0, f"{name} 的仓位上限必须在 [0,1]，实际 {v}")


def validate_rating_ordering() -> None:
    _check(
        C.RATING_A_MIN > C.RATING_B_MIN > C.RATING_C_MIN,
        "评级阈值必须递减：A > B > C（§10.2）",
    )


def validate_drawdown_thresholds() -> None:
    _check(
        C.DD_CUT_HALF > C.DD_NO_NEW > C.DD_HALT,
        "回撤三段阈值必须依次加深：−8% > −12% > −15%（宪法 5）",
    )
    _check(C.DD_SOFT > 0, "DD_SOFT 应为正数（表示 12% 的量级）")
    _check(
        0 < C.DD_REDUCE_RATIO <= 1,
        f"DD_REDUCE_RATIO 应在 (0,1]，实际 {C.DD_REDUCE_RATIO}",
    )


def validate_hold_and_turnover() -> None:
    _check(
        C.HOLD_DAYS_MIN <= C.FORCE_REVIEW_DAYS <= C.HOLD_DAYS_MAX,
        "持有期应满足 MIN ≤ FORCE_REVIEW ≤ MAX",
    )
    _check(
        C.TURNOVER_MAX_ANNUAL <= C.TURNOVER_ACTUAL_BUDGET,
        "主动调仓红线不应大于实际周转预算（B1 双口径）",
    )


def validate_position_constraints() -> None:
    _check(
        C.POSITION_COUNT_MIN <= C.POSITION_COUNT_MAX,
        "持仓数下限不应大于上限",
    )
    _check(
        abs(C.ENTRY_BATCH_1 + C.ENTRY_BATCH_2 - 1.0) < 1e-9,
        "两批建仓比例之和应为 1.0（§4.2）",
    )
    # 上限组合必须能满仓：12 × 15% = 180% ≥ 100%
    _check(
        C.POSITION_COUNT_MAX * C.MAX_WEIGHT_PER_STOCK >= 1.0,
        "持仓上限 × 单票上限 必须能覆盖满仓，否则组合永远到不了目标仓位",
    )
    # 注意：下限组合（5 × 15% = 75%）**不能**满仓，这是刻意的。
    # 战略 §3.4 / A4 决议：持仓不足时缺口以现金替代，不凑数。
    # 推论：若实际平均持仓只有 5–6 只，cap 有效上限约 75%–90%，
    # 会顶住 avg_cap ≥ 0.70 的门槛——M07 标定时需一并留意。这一条不设断言。
    _check(
        C.POSITION_COUNT_MIN * C.MAX_WEIGHT_PER_STOCK < 1.0
        or C.POSITION_COUNT_MIN >= 7,
        "若下限持仓数已能满仓，请复核『现金替代』语义是否仍成立",
    )


def validate_abstain_rules() -> None:
    _check(
        C.ABSTAIN_EMPTY_THRESHOLD < C.ABSTAIN_CAP_THRESHOLD,
        "空仓阈值应低于降仓阈值",
    )
    _check(
        C.ABSTAIN_CAP_REDUCED <= C.CAP_DEFEND,
        "弃权降仓后的上限不应高于防守态上限",
    )


def validate_event_windows() -> None:
    for etype, cfg in C.EVENT_WINDOWS.items():
        _check("no_buy" in cfg, f"事件 {etype} 缺少 no_buy 窗口")
        lo, hi = cfg["no_buy"]
        _check(lo <= 0 <= hi, f"事件 {etype} 的禁买窗口应覆盖 T 日")
        _check("hold_action" in cfg, f"事件 {etype} 缺少 hold_action")


def validate_kpi() -> None:
    _check(C.P2_SHARPE_MIN < C.KPI_SHARPE, "P2 门槛应低于最终夏普目标")
    _check(
        C.GIVEUP_RETURN_FALLBACK[0] < C.GIVEUP_RETURN_FALLBACK[1],
        "放弃线回落区间应为 (低, 高)",
    )
    _check(
        C.GIVEUP_RETURN_FALLBACK[0] < C.KPI_ANNUAL_RETURN,
        "回落目标的下限应低于原年化目标",
    )


def validate_derived_costs() -> None:
    expected_round_trip = (
        C.COMMISSION_RATE * 2
        + C.STAMP_TAX_RATE
        + C.TRANSFER_FEE_RATE * 2
        + C.SLIPPAGE_RATE * 2
    )
    _check(
        abs(C.ROUND_TRIP_COST - expected_round_trip) < 1e-12,
        "ROUND_TRIP_COST 必须由分项算出来，不许手写",
    )
    _check(
        abs(C.EFFECTIVE_HOLD_WITH_STOP - 9.9) < 1e-9,
        f"含止损的有效持有期应为 9.9 天，实际 {C.EFFECTIVE_HOLD_WITH_STOP}",
    )
    _check(
        abs(C.ANNUAL_COST_AT_12D - C.ROUND_TRIP_COST * 250 / 12) < 1e-12,
        "ANNUAL_COST_AT_12D 推导错误",
    )


def validate_guard_functions() -> None:
    from src.m11_guard.checks import RULE_REGISTRY, TOTAL_RULES

    _check(TOTAL_RULES == 21, f"宪法应有 21 条，实际 {TOTAL_RULES}")
    missing = [n for n in range(1, 22) if n not in RULE_REGISTRY]
    _check(not missing, f"缺少宪法校验函数：{missing}")
    for no, fn in RULE_REGISTRY.items():
        _check(callable(fn), f"宪法第 {no} 条对应的校验器不可调用")


def validate_hypotheses() -> None:
    _check(len(C.HYPOTHESES) == 4, "假设应恰好 4 条（H1–H4）")
    _check(
        C.HYPOTHESES == ("H1", "H2", "H3", "H4"),
        "假设编号必须为 H1–H4",
    )


def validate_all() -> None:
    """启动自检入口。任何一条不过就抛 ConstantError。"""
    validate_weights_sum()
    validate_round_trip_cost()
    validate_derived_costs()
    validate_stop_loss_by_board()
    validate_limit_pct_by_board()
    validate_cap_ordering()
    validate_rating_ordering()
    validate_drawdown_thresholds()
    validate_hold_and_turnover()
    validate_position_constraints()
    validate_abstain_rules()
    validate_event_windows()
    validate_kpi()
    validate_guard_functions()
    validate_hypotheses()


# ------------------------------------------------------------
# 裸数字扫描（供 tests/test_constants.py 使用）
# ------------------------------------------------------------

_NUM_PATTERN = re.compile(r"(?<![\w.])-?\d+\.\d+(?![\w.])")


def scan_magic_numbers(
    root: Path | None = None,
    forbidden: Iterable[str] | None = None,
    exclude_files: Iterable[str] = (),
) -> list[tuple[Path, str, int]]:
    """扫描 root 下所有 .py，找出出现 forbidden 数字的位置。

    返回 [(文件, 数字, 行号)]。空列表代表合规。
    forbidden 由调用方提供——本模块自身不持有任何魔法数清单，
    以免扫描器自己被扫描到。
    """
    root = Path(root) if root else (PROJECT_ROOT / "src")
    banned = {str(x) for x in (forbidden or ())}
    if not banned:
        return []
    skip = set(exclude_files)
    hits: list[tuple[Path, str, int]] = []
    for py in sorted(root.rglob("*.py")):
        if py.name in skip:
            continue
        text = py.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            for m in _NUM_PATTERN.finditer(line):
                token = m.group(0)
                norm = token.lstrip("-")
                if norm in banned:
                    hits.append((py, token, lineno))
    return hits
