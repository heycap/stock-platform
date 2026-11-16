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


# ---------------------------------------------------------------
# 第二类检查：战略方针只能有一份
# ---------------------------------------------------------------
#
# 背景（本仓真实事故，2026-11-16 一天内发生两次）：
#   第一次：战略方针在工作区根目录，云端还有一份「权威副本」，规则写成
#           "战略改云端、工程改 git"——两份权威。历史上因此丢过整节 §8。
#   第二次：迁入 docs/ 后，老板又从回收站把原文件恢复到仓库根目录，
#           于是 docs/战略方针.md（v1.11）与 A股选股交易平台_战略方针_v1.0.md
#           （v1.10）同时存在，正文 807 行一模一样，只有头尾不同。
#
#   这类问题不报错、不影响构建，只会让人改错文件——而且**改完发现没生效**，
#   然后重复改一遍。跟熔断那个坑是同一类：结构上允许，就会被用错。
#
# 判据不看文件名（文件名里带 v1.0 而内容是 v1.10，本来就是漂移），
# 而是看**首行标题**：所有 Markdown 里以「战略方针」为标题的都算。

STRATEGY_DOC_TITLE_MARK = "· 战略方针"
STRATEGY_DOC_CANONICAL = "docs/战略方针.md"


def check_single_strategy_doc(project_root: str | Path = ".") -> list[Violation]:
    """扫描整个仓库，找标题为「战略方针」的 Markdown。多于一份即违规。

    只读每个 .md 的第一行（标题），不读全文——仓库里有几十份大文档，
    全读一遍纯浪费，而标题重复足以判定。
    """
    root = Path(project_root)
    if not root.exists():
        return []

    skip_dirs = {".git", "__pycache__", "node_modules", ".workbuddy", "venv", ".venv"}
    found: list[Violation] = []

    for md in sorted(root.rglob("*.md")):
        if any(part in skip_dirs for part in md.parts):
            continue
        try:
            with md.open(encoding="utf-8") as fh:
                first = fh.readline().strip()
        except (OSError, UnicodeDecodeError):
            continue
        if STRATEGY_DOC_TITLE_MARK in first:
            rel = md.relative_to(root).as_posix()
            found.append(Violation(file=rel, line=1, token=STRATEGY_DOC_TITLE_MARK, snippet=first[:100]))
    return found


def assert_single_strategy_doc(project_root: str | Path = ".") -> None:
    """不通过就抛 AssertionError。

    比 check_single_strategy_doc 多判一条：即使全仓只有一份，也必须正好是
    规范路径，否则文档里的引用（README / SOP / 工程索引）全部指向空。
    """
    found = check_single_strategy_doc(project_root)
    files = [v.file for v in found]

    if not found:
        raise AssertionError(
            f"找不到战略方针（标题应含「{STRATEGY_DOC_TITLE_MARK}」）。"
            f"规范位置：{STRATEGY_DOC_CANONICAL}"
        )
    if len(found) > 1:
        detail = "\n".join(f"  - {f}" for f in files)
        raise AssertionError(
            "仓库里有不止一份战略方针，改错文件不会有任何报错：\n"
            f"{detail}\n"
            f"只保留 {STRATEGY_DOC_CANONICAL}，其余删除。"
            "（2026-11-16 一天内已因这个坑丢过一次改动，所以做成硬检查）"
        )
    if files[0] != STRATEGY_DOC_CANONICAL:
        raise AssertionError(
            f"战略方针位置不对：实际 {files[0]}，规范 {STRATEGY_DOC_CANONICAL}。"
            "README / SOP / 工程索引三处引用都指向 docs/战略方针.md。"
        )
