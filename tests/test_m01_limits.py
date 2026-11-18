"""M01 · 涨跌停价自算的测试。

重点验证四处会静默出错的地方：

1. **取整方向**：北交所涨停向下、跌停向上；沪深四舍五入。
   用 Python 内置 `round()` 会踩银行家舍入（x.xx5 舍到偶数），与交易所差 1 分钱。
2. **ST 只影响主板**：创业板/科创板 ST 仍是 20%，不能切到 BOARD_ST
3. **退市整理期不是 ST**：它按 10% 走，按 5% 算会把跌停价算低
4. **日期分档**：主板 ST 在 2026-07-06 由 5% 放宽到 10%
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from config import constants as C  # noqa: E402
from src.m01_ingest import limits as L  # noqa: E402
from src.m01_ingest import schema  # noqa: E402


@pytest.fixture()
def mem_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    schema.create_all(conn, verbose=False)
    yield conn
    conn.close()


# ----------------------------------------------------------------------
# 1. 取整与涨跌幅
# ----------------------------------------------------------------------


def test_main_board_10pct():
    up, down = L.calc_limit(10.00, C.BOARD_MAIN, "20240102")
    assert (up, down) == (11.00, 9.00)


def test_st_5pct_before_switch():
    up, down = L.calc_limit(10.00, C.BOARD_ST, "20240102")
    assert (up, down) == (10.50, 9.50)


def test_st_10pct_after_20260706():
    """主板 ST 2026-07-06 起放宽到 10%，同一只票两个日期必须算出不同结果。"""
    up_old, _ = L.calc_limit(10.00, C.BOARD_ST, "20260703")
    up_new, _ = L.calc_limit(10.00, C.BOARD_ST, "20260706")
    assert up_old == 10.50
    assert up_new == 11.00


def test_bse_up_floor_down_ceiling():
    """**核心回归**：北交所涨停向下取整、跌停向上取整。

    实测来源：`stk_limit` 里 pre=17.93 → 涨停 23.30（floor，非 23.31）、
    跌停 12.56（ceiling，非 12.55）。修之前北交所整体一致率只有 16.7%。
    """
    up, down = L.calc_limit(17.93, C.BOARD_BSE, "20240102")
    assert up == 23.30, "涨停应向下取整"
    assert down == 12.56, "跌停应向上取整"


def test_half_up_not_bankers_rounding():
    """1.15 × 1.1 = 1.265，四舍五入应得 1.27。

    Python 内置 round(1.265, 2) 因二进制表示会得到 1.26 —— 差 1 分钱。
    涨停价差 1 分钱，就会把「一字板」判成「可成交」。
    """
    up, _ = L.calc_limit(1.15, C.BOARD_MAIN, "20240102")
    assert up == 1.27
    assert up != round(1.15 * 1.1, 2), "如果相等说明用了内置 round"


def test_low_price_still_positive_down_limit():
    """极低价股算跌停可能落到 0 或负，不能给负数。"""
    _, down = L.calc_limit(0.01, C.BOARD_MAIN, "20240102")
    assert down >= 0


def test_invalid_pre_close_returns_none():
    assert L.calc_limit(0, C.BOARD_MAIN, "20240102") == (None, None)
    assert L.calc_limit(-1, C.BOARD_MAIN, "20240102") == (None, None)


# ----------------------------------------------------------------------
# 2. 板块解析
# ----------------------------------------------------------------------


def test_st_only_changes_main_board():
    """ST 只把主板切到 BOARD_ST；创业板 ST 仍是 20%，不能切。"""
    assert L.resolve_board(C.BOARD_MAIN, True) == C.BOARD_ST
    assert L.resolve_board(C.BOARD_GEM, True) == C.BOARD_GEM
    assert L.resolve_board(C.BOARD_STAR, True) == C.BOARD_STAR
    assert L.resolve_board(C.BOARD_BSE, True) == C.BOARD_BSE
    assert L.resolve_board(C.BOARD_MAIN, False) == C.BOARD_MAIN


def test_gem_st_keeps_20pct():
    """创业板 ST 的涨跌幅是 20%（不是 5%）。"""
    up, _ = L.calc_limit(10.00, L.resolve_board(C.BOARD_GEM, True), "20240102")
    assert up == 12.00


# ----------------------------------------------------------------------
# 3. 退市整理期不能按 ST 算
# ----------------------------------------------------------------------


def test_delisting_type_excluded_from_st_set(mem_conn):
    """退市整理期涨跌幅 10%，若混进 ST 集合会被按 5% 算。

    实测：002089.SZ 20240327 pre=0.24，源涨停 0.26（=10%），
    按 ST 5% 会算成 0.25。
    """
    mem_conn.execute(
        "INSERT INTO st_period (ts_code, start_date, end_date, st_type, reason, source) "
        "VALUES (?,?,?,?,?,?)",
        ("002089.SZ", "20240326", "20240418", "退市整理", "退市整理期", "namechange"))
    mem_conn.commit()

    all_types = L.st_set_from_table(mem_conn, "20240327")
    only_st = L.st_set_from_table(mem_conn, "20240327", st_types=L.ST_TYPES_FOR_LIMIT)
    assert all_types == {"002089.SZ"}, "池子排除要含退市整理"
    assert only_st == set(), "算涨跌停时不能把它当 ST"

    up, _ = L.calc_limit(0.24, C.BOARD_MAIN, "20240327")
    assert up == 0.26


def test_st_types_constant_covers_both_st_kinds():
    """ST 与 *ST 都按 ST 涨跌幅处理，漏一个就算错。"""
    assert set(L.ST_TYPES_FOR_LIMIT) == {"ST", "*ST"}


# ----------------------------------------------------------------------
# 4. 写入只碰非直供行
# ----------------------------------------------------------------------


def _bar(conn, code, date, pre, up=None, src="stk_limit", susp=0):
    conn.execute(
        "INSERT INTO daily_bar (ts_code, trade_date, close, pre_close, limit_up, "
        "limit_down, is_suspended, adj_source, limit_source) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (code, date, pre, pre, up, up, susp, "derived", src))
    conn.commit()


def test_compute_skips_source_rows(mem_conn):
    """limit_source='stk_limit' 的行是外部真值，绝不能被自算覆盖。"""
    mem_conn.execute(
        "INSERT INTO stock_basic (ts_code, name, market, board, list_date, is_st, "
        "st_update_date, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        ("600000.SH", "浦发银行", "主板", "MAIN", "19991110", 0, None, "2026-11-18"))
    mem_conn.commit()
    _bar(mem_conn, "600000.SH", "20240102", 10.00, up=99.99, src="stk_limit")

    rows = L.compute_rows(mem_conn, only_missing=True)
    assert rows == [], "已有数据源值的行不应被重算"


def test_compute_fills_null_and_derived_rows(mem_conn):
    """NULL 行（种子期）与 derived 行（自己算过的）都要重算。"""
    mem_conn.execute(
        "INSERT INTO stock_basic (ts_code, name, market, board, list_date, is_st, "
        "st_update_date, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        ("600000.SH", "浦发银行", "主板", "MAIN", "19991110", 0, None, "2026-11-18"))
    mem_conn.commit()
    _bar(mem_conn, "600000.SH", "20240102", 10.00, up=None, src="derived")

    rows = L.compute_rows(mem_conn, only_missing=True)
    assert len(rows) == 1
    assert rows[0][0] == 11.00 and rows[0][1] == 9.00


def test_compute_skips_suspended(mem_conn):
    """停牌日交易所不发布涨跌停价，保持 NULL。"""
    mem_conn.execute(
        "INSERT INTO stock_basic (ts_code, name, market, board, list_date, is_st, "
        "st_update_date, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        ("600000.SH", "浦发银行", "主板", "MAIN", "19991110", 0, None, "2026-11-18"))
    mem_conn.commit()
    _bar(mem_conn, "600000.SH", "20240102", 10.00, up=None, src="derived", susp=1)
    assert L.compute_rows(mem_conn, only_missing=True) == []


# ----------------------------------------------------------------------
# 5. 封板标记必须跟涨跌停价同步
# ----------------------------------------------------------------------


def test_recompute_flags_marks_one_word_limit_up(mem_conn):
    """一字涨停：close == limit_up 且 low == limit_up（全天没打开）。"""
    mem_conn.execute(
        "INSERT INTO daily_bar (ts_code, trade_date, open, high, low, close, pre_close, "
        "limit_up, limit_down, is_suspended, adj_source, limit_source) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("600000.SH", "20240102", 11.0, 11.0, 11.0, 11.0, 10.0,
         11.0, 9.0, 0, "derived", "derived"))
    mem_conn.commit()
    L.recompute_flags(mem_conn)
    row = mem_conn.execute(
        "SELECT is_limit_up_close FROM daily_bar WHERE ts_code='600000.SH'").fetchone()
    assert row[0] == 1


def test_recompute_flags_leaves_opened_limit_up_unmarked(mem_conn):
    """盘中打开过（low < limit_up）→ 视为可成交，不标记封死。

    这是 M03 能不能买到的判据：标错了就会「在涨停板上买到」。
    """
    mem_conn.execute(
        "INSERT INTO daily_bar (ts_code, trade_date, open, high, low, close, pre_close, "
        "limit_up, limit_down, is_suspended, adj_source, limit_source) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("600001.SH", "20240102", 10.5, 11.0, 10.2, 11.0, 10.0,
         11.0, 9.0, 0, "derived", "derived"))
    mem_conn.commit()
    L.recompute_flags(mem_conn)
    row = mem_conn.execute(
        "SELECT is_limit_up_close FROM daily_bar WHERE ts_code='600001.SH'").fetchone()
    assert row[0] == 0


def test_recompute_flags_clears_stale_marks(mem_conn):
    """**回归**：价格补算后必须回头改标记，否则留下「有价但没标记」的静默错误。

    实测：种子期 212,437 行里 241 个真涨停、130 个真跌停曾被标成 0。
    """
    mem_conn.execute(
        "INSERT INTO daily_bar (ts_code, trade_date, open, high, low, close, pre_close, "
        "limit_up, limit_down, is_suspended, adj_source, limit_source, "
        "is_limit_up_close) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("600002.SH", "20240102", 11.0, 11.0, 11.0, 11.0, 10.0,
         11.0, 9.0, 0, "derived", "derived", 0))     # 标记是错的（0）
    mem_conn.commit()
    L.recompute_flags(mem_conn)
    row = mem_conn.execute(
        "SELECT is_limit_up_close FROM daily_bar WHERE ts_code='600002.SH'").fetchone()
    assert row[0] == 1, "补算价格后标记必须同步"


def test_recompute_flags_skips_suspended(mem_conn):
    """停牌日无涨跌停价，标记必须为 0。"""
    mem_conn.execute(
        "INSERT INTO daily_bar (ts_code, trade_date, open, high, low, close, pre_close, "
        "is_suspended, adj_source, limit_source, is_limit_up_close) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("600003.SH", "20240102", 10.0, 10.0, 10.0, 10.0, 10.0,
         1, "derived", "derived", 1))
    mem_conn.commit()
    L.recompute_flags(mem_conn)
    row = mem_conn.execute(
        "SELECT is_limit_up_close FROM daily_bar WHERE ts_code='600003.SH'").fetchone()
    assert row[0] == 0
