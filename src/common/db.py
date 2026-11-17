"""SQLite 连接管理。

要点：
    - 必须开 WAL：否则回测跑到一半读报告会锁库（M00 §5 坑表）
    - row_factory 用 sqlite3.Row，取值可按列名
    - transaction() 用 contextmanager，异常自动回滚

## ⚠️ TODO(M03)：连接生命周期需在回测器接入时重新审视

**现状**：`get_conn()` 是**进程级单例**，且约定「不主动 close，靠进程退出回收」。

为什么这样定（2026-11-17 踩坑，见 CHANGELOG-code-v0.2.0）：
    M01 拉数的 `finally: conn.close()` 把单例关掉了，随后 `main` 里再
    `get_conn()` 取到的还是那个已关闭的 handle，报
    `sqlite3.ProgrammingError: Cannot operate on a closed database`。
    当时的修法是**不 close** —— 在单进程短命脚本场景（拉完数就退出）没问题，
    commit 已落盘，WAL 下不 close 也不丢数据。

**为什么现在够用**：M01 是「跑一次、算完、退出」的批处理，
进程退出时 OS 回收 fd，没有副作用。

**为什么将来可能不够**（M03 回测器接入时要复查的三点）：

1. **长驻进程 + 反复开关库**
   回测器若在同一进程里跑多轮回测、或与 M01 拉数共处一个进程，
   单例会一直持有一个连接。SQLite 的 `sqlite3.Connection` 不是线程安全的
   （默认 `check_same_thread=True`），若 M03 用线程池并发回测，会直接抛异常。

2. **写入锁竞争**
   WAL 允许「多读一写」，但**同时只能有一个写事务**。
   若 M01 在拉数、M03 同时写 `trade_log` / `nav_daily`，后写的一方会拿到
   `database is locked` —— 当前 `_connect()` **没有设 `busy_timeout`**，
   会立刻失败而不是等待。届时应加 `PRAGMA busy_timeout=5000`。

3. **事务边界不可见**
   `transaction()` 复用了同一个单例连接，嵌套调用时内层的
   `conn.commit()` 会提交外层的未完成事务。M03 若在回测循环里嵌套用
   `transaction()`，事务语义会静默错乱。

**复查清单（M03 开工前逐条确认）**：
    - [ ] M03 与 M01 是否同进程？同进程则必须改连接所有权（传入 conn 而非全局取）
    - [ ] M03 是否多线程？是则每线程独立连接，或改 `check_same_thread=False` + 串行化写
    - [ ] 是否两个模块同时写？是则加 `busy_timeout` 并考虑写队列
    - [ ] `transaction()` 是否有嵌套调用？有则改成 savepoint 或禁止嵌套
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
