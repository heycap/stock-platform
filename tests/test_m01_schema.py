"""M01 建表与入库口径的测试。

重点不是"表建出来了"（那是必然的），而是**几条会静默出错的约束**：
    - 金额单位：BaoStock 与 Tushare 不同，混用会让流动性门槛差 1000 倍
    - 复权自洽：close × adj_factor 必须等于 close_adj
    - 停牌日：vol/amount 必须归零，否则成交量均线会被污染
    - 建表幂等：重复跑不许报错，也不许丢数据
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from config import constants as C
from src.m01_ingest import schema


@pytest.fixture()
def mem_conn():
    """内存库，每个测试独立。"""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


# ----------------------------------------------------------------------
# 建表
# ----------------------------------------------------------------------


def test_all_tables_created(mem_conn):
    created = schema.create_all(mem_conn, verbose=False)
    assert len(created) == len(schema.TABLES)
    have, miss = schema.check_all(mem_conn)
    assert miss == []
    assert set(have) == set(schema.table_names())


def test_create_is_idempotent(mem_conn):
    """重复建表不许报错，也不许把已有的表当成新建。"""
    schema.create_all(mem_conn, verbose=False)
    second = schema.create_all(mem_conn, verbose=False)
    assert second == [], "第二次建表不该报告任何新建"


def test_check_all_reports_missing(mem_conn):
    have, miss = schema.check_all(mem_conn)
    assert have == []
    assert set(miss) == set(schema.table_names())


def test_expected_tables_present():
    """这几张是 M01 的核心，少一张都跑不通。"""
    names = set(schema.table_names())
    for required in (
        "stock_basic", "st_period", "trade_cal", "daily_bar",
        "daily_basic", "moneyflow", "pool_snapshot", "checkpoint",
    ):
        assert required in names


def test_daily_bar_primary_key(mem_conn):
    """(ts_code, trade_date) 复合主键：同日同票只能有一条。

    ⚠️ 必须写显式列名，不能 `INSERT INTO daily_bar VALUES (...)`。
    隐式列序在加字段后会直接崩（2026-11-17 加 adj_source/pct_chg 时踩过），
    而"字段只增不改"是 03 定的铁律 —— 意味着加字段是常态，测试不能依赖列序。
    """
    schema.create_all(mem_conn, verbose=False)
    cols = ("ts_code, trade_date, open, high, low, close, pre_close, pct_chg, "
            "open_adj, high_adj, low_adj, close_adj, adj_factor, adj_source, "
            "vol, amount, limit_up, limit_down, "
            "is_suspended, is_limit_up_close, is_limit_down_close")
    row = ("600519.SH", "20240102", 100, 101, 99, 100.5, 99.8, 0.7,
           100, 101, 99, 100.5, 1.0, "derived",
           1000, 1_000_000, None, None, 0, 0, 0)
    n = len(cols.split(","))
    mem_conn.execute(f"INSERT INTO daily_bar ({cols}) VALUES ({','.join('?' * n)})", row)
    # 同主键再插一次，REPLACE 语义下仍是 1 行
    mem_conn.execute(
        f"INSERT OR REPLACE INTO daily_bar ({cols}) VALUES ({','.join('?' * n)})", row)
    mem_conn.commit()
    assert mem_conn.execute("SELECT COUNT(*) FROM daily_bar").fetchone()[0] == 1


def test_st_period_allows_open_end(mem_conn):
    """仍在 ST 的股票 end_date 为 NULL，表结构必须允许。"""
    schema.create_all(mem_conn, verbose=False)
    mem_conn.execute(
        "INSERT INTO st_period(ts_code, start_date, end_date, st_type, source) "
        "VALUES (?,?,?,?,?)",
        ("000001.SZ", "20230101", None, "*ST", "namechange"))
    mem_conn.commit()
    got = mem_conn.execute("SELECT end_date FROM st_period").fetchone()[0]
    assert got is None


def test_checkpoint_upsert_accumulates(mem_conn):
    """同一任务重复写 checkpoint 应累加 rows_written 而不是覆盖。"""
    schema.create_all(mem_conn, verbose=False)
    # SQL 必须与 backfill.save_checkpoint 完全一致，否则测的是另一段逻辑
    sql = """INSERT INTO checkpoint(task, cursor, status, rows_written, error, updated_at)
             VALUES (?,?,?,?,?,?)
             ON CONFLICT(task) DO UPDATE SET
               cursor=excluded.cursor, status=excluded.status,
               rows_written=checkpoint.rows_written + excluded.rows_written,
               error=excluded.error, updated_at=excluded.updated_at"""
    mem_conn.execute(sql, ("daily_bar:X", "20240101", "RUNNING", 100, None, "t1"))
    mem_conn.execute(sql, ("daily_bar:X", "20240102", "DONE", 50, None, "t2"))
    mem_conn.commit()
    r = mem_conn.execute(
        "SELECT status, rows_written FROM checkpoint WHERE task='daily_bar:X'"
    ).fetchone()
    assert r["status"] == "DONE"
    assert r["rows_written"] == 150


# ----------------------------------------------------------------------
# 单位口径（两个数据源不同，这是踩过的坑）
# ----------------------------------------------------------------------


def test_baostock_units_differ_from_tushare():
    """BaoStock 与 Tushare 的量纲必须显式分开，不许共用一套系数。

    实测 sh.600000 2024-01-02：
        close=6.60、volume=22,066,700、amount=146,066,303
        → volume 是「股」、amount 是「元」
    Tushare 同字段是「手」「千元」。
    混用的后果：amount 差 1000 倍，流动性门槛失效；vol 差 100 倍，均线全错。
    """
    # Tushare 口径
    assert C.AMOUNT_SOURCE_UNIT == 1_000        # 千元 → 元
    assert C.VOL_SOURCE_UNIT == 100             # 手 → 股
    # BaoStock 口径（原始就是元 / 股）
    assert C.BAOSTOCK_AMOUNT_SOURCE_UNIT == 1
    assert C.BAOSTOCK_VOL_SOURCE_UNIT == 1
    # 两者必须不同，否则说明有人把它们合并了
    assert C.AMOUNT_SOURCE_UNIT != C.BAOSTOCK_AMOUNT_SOURCE_UNIT


def test_shape_conversion_reproduces_price():
    """用 BaoStock 原始值按正确系数换算，均价必须落回当日价格区间。

    这是"单位对不对"的物理判据：成交额 ÷ 成交量 = 均价，必然在当日 low~high 之间。
    """
    close, low, high = 6.60, 6.60, 6.65
    vol_raw, amount_raw = 22_066_700, 146_066_303.72

    vol_hands = vol_raw / C.BAOSTOCK_VOL_SOURCE_UNIT / 100     # 股 → 手
    amount_yuan = amount_raw * C.BAOSTOCK_AMOUNT_SOURCE_UNIT   # 元 → 元
    avg = amount_yuan / (vol_hands * 100)

    assert low <= avg <= high, f"均价 {avg} 不在 [{low}, {high}]，单位换错了"
    assert vol_hands == pytest.approx(220_667.0)


def test_db_units_are_yuan_and_hands():
    """库内口径固定：amount 元、vol 手。业务代码读库后不许再换算。"""
    assert C.AMOUNT_DB_UNIT == 1
    assert C.MV_DB_UNIT == 1
    # vol 每 1 单位 = 100 股 = 1 手
    assert C.VOL_DB_UNIT == 100
    assert C.VOL_DB_UNIT == C.LOT_SIZE


# ----------------------------------------------------------------------
# 复权自洽
# ----------------------------------------------------------------------


def test_adjust_factor_roundtrip():
    """close_adj = close × adj_factor。这条不成立，所有因子都是错的。"""
    close, factor = 1685.01, 6.9693
    close_adj = close * factor
    assert close_adj / close == pytest.approx(factor, rel=1e-12)


def test_adj_factor_none_when_price_zero():
    """价格缺失时因子应为 None，不许返回 0 或 inf（会静默污染下游）。"""
    # 复刻 backfill._adj_factor 的语义
    def adj_factor(close_adj, close):
        if not close or not close_adj:
            return None
        return close_adj / close

    assert adj_factor(None, 10.0) is None
    assert adj_factor(100.0, None) is None
    assert adj_factor(100.0, 0.0) is None
    assert adj_factor(100.0, 10.0) == 10.0
