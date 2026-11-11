"""M00 基础件测试：数据库连接、日志、配置加载、CLI 骨架。

对应 docs/modules/M00 §2 的接口契约与 §5 的坑表。
"""

from __future__ import annotations

import logging
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from config.settings import (
    ENV_TUSHARE_TOKEN,
    PROJECT_ROOT,
    has_tushare_token,
    load_settings,
    require_tushare_token,
)
from src.common import db as dbmod
from src.common.logging import get_logger


# ---------------- 配置 ----------------


def test_load_settings_returns_absolute_paths():
    s = load_settings()
    assert s.db_path.is_absolute()
    assert s.report_dir.is_absolute()
    assert s.log_dir.is_absolute()
    assert s.db_path.name == "stock.db"


def test_settings_without_token_does_not_raise(monkeypatch):
    """骨架阶段没有 token 不应阻断（否则全新环境 pytest 跑不了）。"""
    monkeypatch.delenv(ENV_TUSHARE_TOKEN, raising=False)
    s = load_settings()
    assert s.tushare_token is None
    assert has_tushare_token() is False


def test_require_token_raises_with_actionable_message(monkeypatch):
    """真正取数时才报错，且提示必须可执行。"""
    monkeypatch.delenv(ENV_TUSHARE_TOKEN, raising=False)
    with pytest.raises(RuntimeError) as ei:
        require_tushare_token()
    msg = str(ei.value)
    assert "TUSHARE_TOKEN" in msg
    assert "export" in msg or "set" in msg


def test_require_token_returns_value(monkeypatch):
    monkeypatch.setenv(ENV_TUSHARE_TOKEN, "dummy-token-for-test")
    assert require_tushare_token() == "dummy-token-for-test"


def test_settings_ensure_dirs(tmp_path):
    s = load_settings()
    s.ensure_dirs()
    assert s.log_dir.exists()
    assert s.report_dir.exists()
    assert s.data_dir.exists()


# ---------------- 数据库 ----------------


def test_connection_uses_wal(tmp_path):
    """必须开 WAL，否则回测读写会锁库（M00 §5 坑表）。"""
    conn = dbmod.get_conn(tmp_path / "t.db")
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"
    conn.close()


def test_connection_row_factory_is_row(tmp_path):
    conn = dbmod.get_conn(tmp_path / "t.db")
    conn.execute("CREATE TABLE tb (a TEXT, b INTEGER)")
    conn.execute("INSERT INTO tb VALUES ('x', 1)")
    row = conn.execute("SELECT * FROM tb").fetchone()
    assert row["a"] == "x"
    assert row["b"] == 1
    conn.close()


def test_transaction_commits(tmp_path):
    db_file = tmp_path / "t.db"
    with dbmod.transaction(db_file) as conn:
        conn.execute("CREATE TABLE tb (a INTEGER)")
        conn.execute("INSERT INTO tb VALUES (1)")
    conn = dbmod.get_conn(db_file)
    assert conn.execute("SELECT COUNT(*) FROM tb").fetchone()[0] == 1
    conn.close()


def test_transaction_rolls_back_on_error(tmp_path):
    db_file = tmp_path / "t.db"
    with dbmod.transaction(db_file) as conn:
        conn.execute("CREATE TABLE tb (a INTEGER)")
        conn.execute("INSERT INTO tb VALUES (1)")

    with pytest.raises(ValueError):
        with dbmod.transaction(db_file) as conn:
            conn.execute("INSERT INTO tb VALUES (2)")
            raise ValueError("boom")

    conn = dbmod.get_conn(db_file)
    assert conn.execute("SELECT COUNT(*) FROM tb").fetchone()[0] == 1
    conn.close()


def test_table_exists(tmp_path):
    db_file = tmp_path / "t.db"
    assert dbmod.table_exists("tb", db_file) is False
    with dbmod.transaction(db_file) as conn:
        conn.execute("CREATE TABLE tb (a INTEGER)")
    assert dbmod.table_exists("tb", db_file) is True


# ---------------- 日志 ----------------


def test_logger_no_duplicate_handlers():
    """同名 logger 重复获取不应重复挂 handler（否则同一条日志打印多遍）。"""
    a = get_logger("dup_test")
    b = get_logger("dup_test")
    assert a is b
    assert len(a.handlers) == len(b.handlers)
    assert len(a.handlers) <= 2


def test_logger_writes_file(tmp_path, monkeypatch):
    monkeypatch.setenv("STOCK_LOG_DIR", str(tmp_path))
    for name in list(logging.Logger.manager.loggerDict):
        if name.startswith("file_test"):
            lg = logging.getLogger(name)
            for h in list(lg.handlers):
                lg.removeHandler(h)
    import src.common.logging as lgmod

    lgmod._CONFIGURED.discard("file_test_xyz")

    logger = get_logger("file_test_xyz")
    logger.info("hello-log")
    files = list(tmp_path.glob("*.log"))
    assert files, "未生成日志文件"
    assert "hello-log" in files[0].read_text(encoding="utf-8")


# ---------------- CLI ----------------


def _run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "main.py", *args],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def test_cli_help_lists_three_commands():
    cp = _run_cli("--help")
    assert cp.returncode == 0, cp.stderr
    out = cp.stdout
    for cmd in ("daily", "backtest", "report"):
        assert cmd in out, f"--help 未列出 {cmd}"


def test_cli_no_args_prints_help():
    cp = _run_cli()
    assert cp.returncode == 1
    assert "daily" in cp.stdout


def test_cli_daily_is_stub():
    """M00 阶段 daily 应为 NotImplementedError（M10 才实现）。"""
    cp = _run_cli("daily")
    assert cp.returncode != 0
    assert "NotImplementedError" in cp.stderr or "M10" in cp.stderr


def test_cli_backtest_requires_dates():
    cp = _run_cli("backtest")
    assert cp.returncode != 0
    assert "start" in cp.stderr or "required" in cp.stderr


def test_cli_backtest_args_accepted():
    cp = _run_cli("backtest", "--start", "20240101", "--end", "20240131")
    assert cp.returncode != 0
    assert "NotImplementedError" in cp.stderr or "M08" in cp.stderr


def test_cli_preflight_runs_before_stub():
    """子命令执行前必须跑自检；自检失败要退出码 2。"""
    cp = _run_cli("daily")
    # 自检通过后才会撞到 NotImplementedError
    assert "NotImplementedError" in cp.stderr
