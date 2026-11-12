"""架构约束的静态检查（不是宪法条目，是"防止绕过"的硬检查）。

为什么单独一个文件：
    宪法 21 条判的是"这一笔交易对不对"，本文件判的是"代码结构有没有留后门"。
    前者运行时判，后者静态扫——扫不到就等于没有。

当前只有一条：**「停止开新仓」只允许一个入口**（T17 决议，docs/02 §2.8.1）。

背景（本仓真实风险）：
    系统里有两套机制会喊"别开新仓"——账户成本熔断（按初始资金）与组合回撤
    三段式（按峰值）。如果 M06 或 M10 图省事，自己写一句
    `if ACCOUNT_HALT_ANNUAL_COST_ORANGE <= x: return`，就会出现第三个判定点：
      · 它不经过 should_halt_new_position()，不会取严
      · 它不会记录"另一个机制的状态"，复盘时看不出漏判
      · 两处阈值改动不同步时，行为不可预期，而且**没有任何报错**
    这类错误不崩、不抛异常，只会让风控在某些场景下静默失效——最贵的一种。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

# ---------------------------------------------------------------
# 规则定义：谁能碰熔断
# ---------------------------------------------------------------

# 唯一允许调用判定入口 / 引用熔断阈值的目录（相对扫描根目录，如 src/）
ALLOWED_HALT_CALLERS: tuple[str, ...] = (
    "m03_execution",           # 撮合层：所有成交的必经之路
)

# 出现这些 token 就说明在"自己判熔断"
HALT_TOKENS: tuple[str, ...] = (
    "should_halt_new_position(",
    "ACCOUNT_HALT_ANNUAL_COST_",
    "HALT_POLICY",
    "ACCOUNT_HALT_BASIS",
)

EXEMPT_FILES: tuple[str, ...] = (
    # 本文件自身必然包含上述 token（它们是规则的一部分）
    "m11_guard/arch_checks.py",
)


@dataclass(frozen=True)
class Violation:
    file: str
    line: int
    token: str
    snippet: str

    def __str__(self) -> str:  # pragma: no cover - 仅用于报错信息
        return f"{self.file}:{self.line} 出现 `{self.token}` → {self.snippet}"


def check_halt_single_entry(root: str | Path = "src") -> list[Violation]:
    """扫描 `root` 下所有 .py，返回绕过单一入口的位置。

    干净时返回空列表；不干净时返回全部违规点（不是遇到第一个就停——
    一次把所有后门列出来，比修一个跑一次快）。
    """
    root_path = Path(root)
    if not root_path.exists():
        return []

    violations: list[Violation] = []
    for py in sorted(root_path.rglob("*.py")):
        # 相对扫描根目录，避免传入绝对路径时前缀匹配失效（曾因此误判 m03 合法调用）
        rel = py.relative_to(root_path).as_posix()
        if any(rel.endswith(x) for x in EXEMPT_FILES):
            continue
        if any(rel.startswith(a) for a in ALLOWED_HALT_CALLERS):
            continue
        for lineno, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            for token in HALT_TOKENS:
                if token in line:
                    violations.append(
                        Violation(
                            file=rel,
                            line=lineno,
                            token=token,
                            snippet=stripped[:100],
                        )
                    )
                    break
    return violations


def assert_halt_single_entry(root: str | Path = "src") -> None:
    """检查不通过就抛 AssertionError，把全部违规点列出来。"""
    bad = check_halt_single_entry(root)
    if bad:
        detail = "\n".join(f"  - {v}" for v in bad)
        raise AssertionError(
            "「停止开新仓」存在绕过单一入口的判定点（docs/02 §2.8.1 / M03 §4.3）：\n"
            f"{detail}\n"
            "必须改为统一调用 config.constants.should_halt_new_position()，"
            "由它按 HALT_POLICY='strict' 取严并记录两个机制的状态。"
        )
