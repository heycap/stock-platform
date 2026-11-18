"""M01 · 市场宽度（`market_breadth`）的测试。

重点验证四处会静默出错的地方：

1. **涨停家数是「收盘涨停」不是「一字封死」** —— 两者差一个数量级
   （实测 20251231：63 vs 5），搞反了会让每天都像冰点
2. **MA20 必须满 20 日窗口** —— 新股前 19 天没有均线，放进分子分母都失真
3. **`amount_ma20` 前 19 天必须是 NULL** —— 不足 20 日不硬凑
4. **站上均线要用后复权价** —— 用原始价会在除权日产生批量假跌破
"""

from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.m01_ingest import breadth as B  # noqa: E402
from src.m01_ingest import schema  # noqa: E402


@pytest.fixture()
def mem_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    schema.create_all(conn, verbose=False)
    yield conn
    conn.close()


def day(n: int) -> str:
    """第 n 个交易日（从 20240101 起按日推）。"""
    return (datetime(2024, 1, 1) + timedelta(days=n)).strftime("%Y%m%d")


def bar(conn, code, d, *, close, pre, low=None, high=None, up=None, down=None,
        adj=None, amount=1e8, lu_flag=0, ld_flag=0):
    conn.execute(
        "INSERT OR REPLACE INTO daily_bar (ts_code, trade_date, open, high, low, close, "
        "pre_close, limit_up, limit_down, amount, close_adj, is_limit_up_close, "
        "is_limit_down_close, is_suspended, adj_source, limit_source) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (code, d, close, high if high is not None else close,
         low if low is not None else close, close, pre, up, down, amount,
         adj if adj is not None else close, lu_flag, ld_flag, 0, "derived", "derived"))
    conn.commit()


# ----------------------------------------------------------------------
# 1. 涨跌家数与涨停口径
# ----------------------------------------------------------------------


def test_up_down_counts(mem_conn):
    bar(mem_conn, "600000.SH", day(0), close=11.0, pre=10.0)   # 涨
    bar(mem_conn, "600001.SH", day(0), close=9.0, pre=10.0)    # 跌
    bar(mem_conn, "600002.SH", day(0), close=10.0, pre=10.0)   # 平
    B.build(mem_conn, verbose=False)
    r = mem_conn.execute(
        "SELECT up_count, down_count FROM market_breadth WHERE trade_date=?",
        (day(0),)).fetchone()
    assert (r[0], r[1]) == (1, 1), "平盘两边都不计"


def test_limit_up_count_is_close_at_limit_not_sealed(mem_conn):
    """**核心回归**：涨停家数算「收盘涨停」，不是「一字封死」。

    两只票都是收盘涨停，但一只盘中打开过（low < limit_up）。
    市场情绪要的是 2，不是 1。搞反了会让每天都像冰点（实测差 10 倍以上）。
    """
    # 一字封死：low == limit_up
    bar(mem_conn, "600000.SH", day(0), close=11.0, pre=10.0, low=11.0, up=11.0,
        lu_flag=1)
    # 盘中打开过又封回去：low < limit_up，close 仍在涨停价
    bar(mem_conn, "600001.SH", day(0), close=11.0, pre=10.0, low=10.2, up=11.0,
        lu_flag=0)
    B.build(mem_conn, verbose=False)
    n = mem_conn.execute(
        "SELECT limit_up_count FROM market_breadth WHERE trade_date=?",
        (day(0),)).fetchone()[0]
    assert n == 2, f"收盘涨停应为 2 只（含打开过的），实际 {n}"


def test_limit_down_count_symmetric(mem_conn):
    bar(mem_conn, "600000.SH", day(0), close=9.0, pre=10.0, down=9.0, ld_flag=1)
    B.build(mem_conn, verbose=False)
    n = mem_conn.execute(
        "SELECT limit_down_count FROM market_breadth WHERE trade_date=?",
        (day(0),)).fetchone()[0]
    assert n == 1


def test_amount_total_sums_the_day(mem_conn):
    bar(mem_conn, "600000.SH", day(0), close=10.0, pre=10.0, amount=2e8)
    bar(mem_conn, "600001.SH", day(0), close=10.0, pre=10.0, amount=3e8)
    B.build(mem_conn, verbose=False)
    v = mem_conn.execute(
        "SELECT amount_total FROM market_breadth WHERE trade_date=?",
        (day(0),)).fetchone()[0]
    assert v == pytest.approx(5e8)


# ----------------------------------------------------------------------
# 2. MA20 窗口
# ----------------------------------------------------------------------


def test_above_ma20_requires_full_window(mem_conn):
    """只有 5 天数据时，比例必须是 NULL —— 不能拿 5 日均线冒充 20 日。"""
    for i in range(5):
        bar(mem_conn, "600000.SH", day(i), close=10.0 + i, pre=10.0)
    B.build(mem_conn, verbose=False)
    v = mem_conn.execute(
        "SELECT above_ma20_ratio FROM market_breadth WHERE trade_date=?",
        (day(4),)).fetchone()[0]
    assert v is None, "窗口不足 20 日应为 NULL，而不是算出一个 5 日比例"


def test_above_ma20_ratio_computed_when_window_full(mem_conn):
    """满 20 日后，一路上涨的票必然站上均线 → 比例 1.0。"""
    for i in range(20):
        bar(mem_conn, "600000.SH", day(i), close=10.0 + i * 0.1, pre=10.0)
    B.build(mem_conn, verbose=False)
    v = mem_conn.execute(
        "SELECT above_ma20_ratio FROM market_breadth WHERE trade_date=?",
        (day(19),)).fetchone()[0]
    assert v == pytest.approx(1.0)


def test_above_ma20_uses_adjusted_price(mem_conn):
    """**除权日**：原始价跳水但后复权价不变 → 不该算成跌破均线。

    若用原始价，10 送 10 会让价格从 20 变 10，MA20 还在 19 附近，
    于是被算成「跌破」—— 一天几十只票假跌破，指标就废了。
    """
    # 前 19 天：原始价 20，后复权价 19（给均线留出下沿，避免「等于均线」不算站上）
    for i in range(19):
        bar(mem_conn, "600000.SH", day(i), close=20.0, pre=20.0, adj=19.0)
    # 第 20 天：10 送 10，原始价变 10，但后复权价仍是 20（因子翻倍）
    bar(mem_conn, "600000.SH", day(19), close=10.0, pre=10.0, adj=20.0)
    B.build(mem_conn, verbose=False)
    v = mem_conn.execute(
        "SELECT above_ma20_ratio FROM market_breadth WHERE trade_date=?",
        (day(19),)).fetchone()[0]
    assert v == pytest.approx(1.0), "后复权价未变，不应判为跌破均线"


# ----------------------------------------------------------------------
# 3. amount_ma20
# ----------------------------------------------------------------------


def test_amount_ma20_null_before_20_days(mem_conn):
    for i in range(5):
        bar(mem_conn, "600000.SH", day(i), close=10.0, pre=10.0, amount=1e8)
    B.build(mem_conn, verbose=False)
    vals = [r[0] for r in mem_conn.execute(
        "SELECT amount_ma20 FROM market_breadth ORDER BY trade_date")]
    assert all(v is None for v in vals), "不足 20 日不能硬凑均值"


def test_amount_ma20_filled_at_20th_day(mem_conn):
    for i in range(20):
        bar(mem_conn, "600000.SH", day(i), close=10.0, pre=10.0, amount=1e8)
    B.build(mem_conn, verbose=False)
    v = mem_conn.execute(
        "SELECT amount_ma20 FROM market_breadth WHERE trade_date=?",
        (day(19),)).fetchone()[0]
    assert v == pytest.approx(1e8)


# ----------------------------------------------------------------------
# 4. 校验函数
# ----------------------------------------------------------------------


def test_verify_passes_on_clean_data(mem_conn):
    for i in range(20):
        bar(mem_conn, "600000.SH", day(i), close=10.0 + i * 0.01, pre=10.0,
            amount=1e8)
    B.build(mem_conn, verbose=False)
    assert B.verify(mem_conn) is True


def test_verify_fails_when_empty(mem_conn):
    assert B.verify(mem_conn) is False


def test_verify_detects_missing_day(mem_conn):
    """有交易日没聚合 → 必须报错。"""
    for i in range(3):
        bar(mem_conn, "600000.SH", day(i), close=10.0, pre=10.0, amount=1e8)
    B.build(mem_conn, verbose=False)
    mem_conn.execute("DELETE FROM market_breadth WHERE trade_date=?", (day(1),))
    mem_conn.commit()
    assert B.verify(mem_conn) is False
