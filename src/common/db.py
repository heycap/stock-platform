"""SQLite 连接管理。

要点：
    - 必须开 WAL：否则回测跑到一半读报告会锁库（M00 §5 坑表）
    - row_factory 用 sqlite3.Row，取值可按列名
    - transaction() 用 contextmanager，异常自动回滚
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from config.settings import load_settings

_CONN: sqlite3.Connection | None = None


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), detect_types=sqlite3.PARSE_DECLTYPES)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def get_conn(db_path: Path | None = None) -> sqlite3.Connection:
    """获取共享连接。传入 db_path 时新建独立连接（测试用）。"""
    global _CONN
    if db_path is not None:
        return _connect(Path(db_path))
    if _CONN is None:
        settings = load_settings()
        settings.ensure_dirs()
        _CONN = _connect(settings.db_path)
    return _CONN


@contextmanager
def transaction(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    """事务上下文：正常退出提交，异常回滚。"""
    conn = get_conn(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def close_conn() -> None:
    """关闭共享连接（测试与进程退出时用）。"""
    global _CONN
    if _CONN is not None:
        _CONN.close()
        _CONN = None


def table_exists(name: str, db_path: Path | None = None) -> bool:
    conn = get_conn(db_path)
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None
