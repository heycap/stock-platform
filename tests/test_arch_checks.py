"""架构约束的静态检查测试。

核心不是"当前代码干净"（那是必然的，还没写业务代码），
而是"**注入一个后门，检查能不能抓到**"。抓不到的检查等于没写。
"""

from __future__ import annotations

import io
import shutil
from pathlib import Path

import pytest

from src.m11_guard.arch_checks import (
    assert_halt_single_entry,
    check_halt_single_entry,
)

SRC = Path("src")


def test_current_tree_has_no_bypass():
    """当前 src/ 下不该有任何绕过点。"""
    assert check_halt_single_entry(SRC) == []


def test_detects_direct_threshold_compare(tmp_path):
    """注入 M06 风格的"自己比阈值" —— 必须被抓到。"""
    fake = tmp_path / "src" / "m06_portfolio"
    fake.mkdir(parents=True)
    (fake / "build.py").write_text(
        "from config import constants as C\n"
        "\n"
        "def build(cap_yearly_cost):\n"
        "    if cap_yearly_cost >= C.ACCOUNT_HALT_ANNUAL_COST_ORANGE:/n"
        "        return None\n"
        "    return 'ok'\n",
        encoding="utf-8",
    )
    bad = check_halt_single_entry(tmp_path / "src")
    assert len(bad) == 1
    assert bad[0].file.endswith("m06_portfolio/build.py")
    assert bad[0].line == 4


def test_detects_reimplemented_policy(tmp_path):
    """注入 M10 风格的"自己按 HALT_POLICY 判" —— 同样必须被抓。"""
    fake = tmp_path / "src" / "m10_pipeline"
    fake.mkdir(parents=True)
    (fake / "report.py").write_text(
        "from config import constants as C\n"
        "\n"
        "def can_open(C_state):\n"
        "    return C.HALT_POLICY != 'strict' or C_state not in ('ORANGE', 'RED')\n",
        encoding="utf-8",
    )
    bad = check_halt_single_entry(tmp_path / "src")
    assert len(bad) == 1
    assert "HALT_POLICY" in bad[0].token


def test_allows_m03_caller(tmp_path):
    """撮合层是唯一合法调用方，不能被误判。"""
    ok = tmp_path / "src" / "m03_execution"
    ok.mkdir(parents=True)
    (ok / "engine.py").write_text(
        "from config.constants import should_halt_new_position\n"
        "\n"
        "def submit(acc, dd):\n"
        "    return should_halt_new_position(acc, dd)['halt']\n",
        encoding="utf-8",
    )
    assert check_halt_single_entry(tmp_path / "src") == []


def test_comments_are_ignored(tmp_path):
    """注释里提到阈值不算违规——否则文档型注释会制造假阳性。"""
    fake = tmp_path / "src" / "m06_portfolio"
    fake.mkdir(parents=True)
    (fake / "build.py").write_text(
        "# 这里不许自己判 ACCOUNT_HALT_ANNUAL_COST_ORANGE，必须走 M03 入口\n"
        "def build():\n"
        "    return 1\n",
        encoding="utf-8",
    )
    assert check_halt_single_entry(tmp_path / "src") == []


def test_lists_all_violations_not_just_first(tmp_path):
    """一次列出全部后门，而不是遇到第一个就停——修一个跑一次太慢。"""
    for mod in ("m06_portfolio", "m10_pipeline", "m08_backtest"):
        d = tmp_path / "src" / mod
        d.mkdir(parents=True)
        (d / "x.py").write_text(
            "from config import constants as C\n"
            "y = C.ACCOUNT_HALT_ANNUAL_COST_RED\n",
            encoding="utf-8",
        )
    assert len(check_halt_single_entry(tmp_path / "src")) == 3


def test_assert_raises_with_readable_message(tmp_path):
    fake = tmp_path / "src" / "m10_pipeline"
    fake.mkdir(parents=True)
    (fake / "report.py").write_text(
        "from config import constants as C\nz = C.HALT_POLICY\n", encoding="utf-8"
    )
    with pytest.raises(AssertionError) as ei:
        assert_halt_single_entry(tmp_path / "src")
    msg = str(ei.value)
    assert "单一入口" in msg
    assert "should_halt_new_position" in msg


def test_exempt_file_not_flagged():
    """arch_checks.py 自身含 token，必须被豁免（否则永远自报违规）。"""
    bad = check_halt_single_entry(SRC)
    assert not any("arch_checks" in v.file for v in bad)
