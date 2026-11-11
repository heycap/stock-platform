"""宪法 21 条的校验函数。

M00 阶段只锁接口（全部 raise NotImplementedError），由 M11 填充实现。

为什么 M00 就要建这个文件：
    02 文档 §十四 要求 21 条规则各有对应函数，且能被导入检查。
    提前定死签名，可以避免 M11 开发时随手改接口、进而牵动所有调用方。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

SEVERITY_BLOCK = "BLOCK"
SEVERITY_WARN = "WARN"
SEVERITY_INFO = "INFO"


@dataclass
class GuardResult:
    """单条宪法的校验结果。纯数据，不带副作用。"""

    rule_no: int
    rule_name: str
    passed: bool
    severity: str = SEVERITY_BLOCK
    reason: str | None = None
    context: dict[str, Any] = field(default_factory=dict)


def _todo(rule_no: int, rule_name: str) -> Callable[..., GuardResult]:
    def _fn(*args: Any, **kwargs: Any) -> GuardResult:
        raise NotImplementedError(
            f"宪法第 {rule_no} 条 `{rule_name}` 尚未实现（由 M11 完成）"
        )

    _fn.__name__ = rule_name
    _fn.__qualname__ = rule_name
    return _fn


# ---- 宪法 1–21（签名与 02 §十四 一一对应） ----

check_factor_has_hypothesis = _todo(1, "check_factor_has_hypothesis")
check_stock_weight = _todo(2, "check_stock_weight")
check_industry_weight = _todo(3, "check_industry_weight")
check_position_count = _todo(4, "check_position_count")
check_drawdown = _todo(5, "check_drawdown")
check_state_lock = _todo(6, "check_state_lock")
check_stop_loss = _todo(7, "check_stop_loss")
check_gap = _todo(8, "check_gap")
check_min_hold = _todo(9, "check_min_hold")
check_turnover = _todo(10, "check_turnover")
check_live_gate = _todo(11, "check_live_gate")
check_experiment_log = _todo(12, "check_experiment_log")
check_sensitivity = _todo(13, "check_sensitivity")
check_benchmark = _todo(14, "check_benchmark")
audit_log = _todo(15, "audit_log")
check_abstain = _todo(16, "check_abstain")
check_event_window = _todo(17, "check_event_window")
check_capacity = _todo(18, "check_capacity")
check_thesis_exists = _todo(19, "check_thesis_exists")
apply_valuation_penalty = _todo(20, "apply_valuation_penalty")
check_giveup_line = _todo(21, "check_giveup_line")


RULE_REGISTRY: dict[int, Callable[..., GuardResult]] = {
    1: check_factor_has_hypothesis,
    2: check_stock_weight,
    3: check_industry_weight,
    4: check_position_count,
    5: check_drawdown,
    6: check_state_lock,
    7: check_stop_loss,
    8: check_gap,
    9: check_min_hold,
    10: check_turnover,
    11: check_live_gate,
    12: check_experiment_log,
    13: check_sensitivity,
    14: check_benchmark,
    15: audit_log,
    16: check_abstain,
    17: check_event_window,
    18: check_capacity,
    19: check_thesis_exists,
    20: apply_valuation_penalty,
    21: check_giveup_line,
}

TOTAL_RULES = len(RULE_REGISTRY)


def implemented_rules() -> list[int]:
    """返回已实现的规则编号。M00 阶段应为空列表。"""
    done: list[int] = []
    for no, fn in RULE_REGISTRY.items():
        try:
            fn()
        except NotImplementedError:
            continue
        except TypeError:
            # 签名已实现但参数不匹配，说明仍在开发中，不计入
            continue
        done.append(no)
    return done
