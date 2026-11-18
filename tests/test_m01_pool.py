"""M01 · 股票池月末快照的测试。

重点验证四处会静默出错的地方：

1. **ST 必须按时点判**，不能读 `stock_basic.is_st`（那是今天的快照）
2. **快照缺失必须抛异常**，不许回退到实时计算（回退 = 把前视偏差装回来，且静默）
3. **跨月不能顶替**：上月的名单不能当本月用，否则「上月可买」在当月也成立
4. **20 日 ADV 不足 20 天要报错**，不能拿更短的窗口悄悄算
"""

from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from config import constants as C  # noqa: E402
from src.m01_ingest import pool as P  # noqa: E402
from src.m01_ingest import schema  # noqa: E402


@pytest.fixture()
def mem_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    schema.create_all(conn, verbose=False)
    yield conn
    conn.close()


def cal_upto(end: str, n: int = 25) -> list[str]:
    """造 n 个连续「交易日」直到 end —— 20 日 ADV 需要足够前置窗口。"""
    d = datetime.strptime(end, "%Y%m%d")
    return [(d - timedelta(days=i)).strftime("%Y%m%d") for i in range(n)][::-1]


def seed_calendar(conn, days: list[str]):
    conn.executemany(
        "INSERT OR REPLACE INTO trade_cal (cal_date, is_open, pretrade_date) VALUES (?,?,?)",
        [(d, 1, None) for d in days])
    conn.commit()


def seed_basic(conn, code, board="MAIN", list_date="20100101", name="测试股"):
    conn.execute(
        "INSERT OR REPLACE INTO stock_basic (ts_code, name, market, board, list_date, "
        "is_st, st_update_date, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        (code, name, "主板", board, list_date, 0, None, "2026-11-18"))
    conn.commit()


def seed_bar(conn, code, date, amount=1e8, susp=0, pre=10.0):
    conn.execute(
        "INSERT OR REPLACE INTO daily_bar (ts_code, trade_date, close, pre_close, "
        "vol, amount, is_suspended, adj_source) VALUES (?,?,?,?,?,?,?,?)",
        (code, date, pre, pre, 1000.0, amount, susp, "derived"))
    conn.commit()


def seed_mv(conn, code, date, mv=1e10):
    conn.execute(
        "INSERT OR REPLACE INTO daily_basic (ts_code, trade_date, total_mv, circ_mv) "
        "VALUES (?,?,?,?)", (code, date, mv, mv))
    conn.commit()


def seed_st(conn, code, start, end, st_type="ST"):
    conn.execute(
        "INSERT OR REPLACE INTO st_period (ts_code, start_date, end_date, st_type, "
        "reason, source) VALUES (?,?,?,?,?,?)",
        (code, start, end, st_type, None, "namechange"))
    conn.commit()


# ----------------------------------------------------------------------
# 1. 基本过滤
# ----------------------------------------------------------------------


def test_pool_excludes_non_main_board(mem_conn):
    seed_calendar(mem_conn, cal_upto("20240229", 120))
    for code in ("600000.SH", "300001.SZ", "688001.SH", "920001.BJ"):
        seed_basic(mem_conn, code, board={
            "600000.SH": "MAIN", "300001.SZ": "GEM",
            "688001.SH": "STAR", "920001.BJ": "BSE"}[code])
        seed_bar(mem_conn, code, "20240102")
        seed_mv(mem_conn, code, "20240102")
    rows, stats = P.candidates(mem_conn, "20240102")
    assert [r[0] for r in rows] == ["600000.SH"]
    assert stats["非主板"] == 3


def test_pool_excludes_st_on_that_date(mem_conn):
    """**核心**：ST 按时点判。同一只票在 ST 期内排除，摘帽后放回。"""
    days = [d for d in cal_upto("20240229", 120) if d >= "20231201"]
    seed_calendar(mem_conn, days)
    seed_basic(mem_conn, "600001.SH")
    seed_st(mem_conn, "600001.SH", "20240101", "20240105")
    for d in days:
        seed_bar(mem_conn, "600001.SH", d)
        seed_mv(mem_conn, "600001.SH", d)

    rows, _ = P.candidates(mem_conn, "20240103")
    assert rows == [], "ST 期内必须排除"

    rows2, _ = P.candidates(mem_conn, "20240108")
    assert [r[0] for r in rows2] == ["600001.SH"], "摘帽后应放回池子"


def test_st_filter_ignores_stock_basic_is_st(mem_conn):
    """`stock_basic.is_st=0` 不能成为放行依据 —— 它是今天的快照，不是那天的。"""
    seed_calendar(mem_conn, cal_upto("20240229", 120))
    seed_basic(mem_conn, "600002.SH")          # is_st 显式写 0
    seed_st(mem_conn, "600002.SH", "20230101", None)   # 但时点表说它一直 ST
    seed_bar(mem_conn, "600002.SH", "20240102")
    seed_mv(mem_conn, "600002.SH", "20240102")
    rows, stats = P.candidates(mem_conn, "20240102")
    assert rows == []
    assert stats["ST/退市整理"] == 1


def test_pool_excludes_suspended(mem_conn):
    seed_calendar(mem_conn, cal_upto("20240229", 120))
    seed_basic(mem_conn, "600003.SH")
    seed_bar(mem_conn, "600003.SH", "20240102", susp=1)
    seed_mv(mem_conn, "600003.SH", "20240102")
    rows, _ = P.candidates(mem_conn, "20240102")
    assert rows == []


def test_pool_excludes_newly_listed(mem_conn):
    """上市 < MIN_LIST_DAYS 天要排除。"""
    seed_calendar(mem_conn, cal_upto("20240229", 120))
    seed_basic(mem_conn, "600004.SH", list_date="20231201")   # 才一个月
    seed_bar(mem_conn, "600004.SH", "20240102")
    seed_mv(mem_conn, "600004.SH", "20240102")
    rows, stats = P.candidates(mem_conn, "20240102")
    assert rows == []
    assert stats["上市不足"] == 1


def test_pool_excludes_low_amount_and_low_mv(mem_conn):
    seed_calendar(mem_conn, cal_upto("20240229", 120))
    seed_basic(mem_conn, "600005.SH")
    seed_basic(mem_conn, "600006.SH")
    seed_bar(mem_conn, "600005.SH", "20240102", amount=C.MIN_AVG_AMOUNT_20D / 2)
    seed_mv(mem_conn, "600005.SH", "20240102")
    seed_bar(mem_conn, "600006.SH", "20240102", amount=C.MIN_AVG_AMOUNT_20D * 2)
    seed_mv(mem_conn, "600006.SH", "20240102", mv=C.POOL_MIN_TOTAL_MV / 2)

    rows, stats = P.candidates(mem_conn, "20240102")
    assert rows == []
    assert stats["成交额不足"] == 1
    assert stats["市值不足"] == 1


def test_pool_keeps_qualified(mem_conn):
    seed_calendar(mem_conn, cal_upto("20240229", 120))
    seed_basic(mem_conn, "600007.SH")
    seed_bar(mem_conn, "600007.SH", "20240102", amount=C.MIN_AVG_AMOUNT_20D * 2)
    seed_mv(mem_conn, "600007.SH", "20240102", mv=C.POOL_MIN_TOTAL_MV * 2)
    rows, _ = P.candidates(mem_conn, "20240102")
    assert len(rows) == 1
    assert "adv=" in rows[0][1] and "mv=" in rows[0][1]


def test_no_mv_data_is_not_silently_kept(mem_conn):
    """缺市值数据必须算「剔除」，不能默认放行。

    20231229 那次就踩了：daily_basic 没拉种子期，2,133 只票查不到市值。
    若默认放行，池子会混进不符合市值门槛的票。
    """
    seed_calendar(mem_conn, cal_upto("20240229", 120))
    seed_basic(mem_conn, "600008.SH")
    seed_bar(mem_conn, "600008.SH", "20240102", amount=C.MIN_AVG_AMOUNT_20D * 2)
    # 不插 daily_basic
    rows, stats = P.candidates(mem_conn, "20240102")
    assert rows == []
    assert stats["无市值数据"] == 1


# ----------------------------------------------------------------------
# 2. ADV 窗口
# ----------------------------------------------------------------------


def test_adv_requires_full_window(mem_conn):
    """不足 20 个交易日必须报错，不能拿短窗口悄悄算。"""
    seed_calendar(mem_conn, ["20240102", "20240103", "20240104"])
    with pytest.raises(ValueError, match="不足"):
        P.adv_map(mem_conn, "20240104")


def test_adv_uses_trailing_window(mem_conn):
    """只用最近 20 个交易日，再早的数据不能进来。"""
    days = [f"202401{d:02d}" for d in range(1, 26)]     # 25 天
    seed_calendar(mem_conn, days)
    for d in days[:5]:
        seed_bar(mem_conn, "600009.SH", d, amount=1e12)   # 极早的高额，应被排除在窗口外
    for d in days[-20:]:
        seed_bar(mem_conn, "600009.SH", d, amount=1e8)
    amt = P.adv_map(mem_conn, days[-1])["600009.SH"]
    assert amt == pytest.approx(1e8), "窗口外的 1e12 不该被算进来"


# ----------------------------------------------------------------------
# 3. 快照读写语义
# ----------------------------------------------------------------------


def test_load_snapshot_raises_when_missing(mem_conn):
    with pytest.raises(LookupError, match="没有任何池子快照"):
        P.load_pool_snapshot(mem_conn, "20240115")


def test_load_snapshot_refuses_previous_month(mem_conn):
    """**核心**：本月的查询不能拿上月的快照顶替。

    顶替会让上月名单在当月继续生效，而名单是按上月成交额算的 ——
    等于允许买入「本月已不达标」的票，且不报错。
    """
    seed_calendar(mem_conn, cal_upto("20240229", 120))
    mem_conn.execute(
        "INSERT INTO pool_snapshot (snapshot_date, ts_code, reason) VALUES (?,?,?)",
        ("20231229", "600000.SH", "x"))
    mem_conn.commit()

    # 2024-01 用 2023-12 月末的快照 —— 正确
    assert P.load_pool_snapshot(mem_conn, "20240115") == ["600000.SH"]
    # 2024-02 需要 20240131 的快照，只有 20231229 → 必须报缺，不能顶替
    with pytest.raises(LookupError, match="不能拿更早的顶替"):
        P.load_pool_snapshot(mem_conn, "20240215")


def test_build_snapshot_is_idempotent(mem_conn):
    days = [d for d in cal_upto("20240229", 120) if d >= "20231201"]
    seed_calendar(mem_conn, days)
    seed_basic(mem_conn, "600010.SH")
    for d in days:
        seed_bar(mem_conn, "600010.SH", d, amount=3e8)
        seed_mv(mem_conn, "600010.SH", d)
    P.build_pool_snapshot(mem_conn, "20240102", verbose=False)
    P.build_pool_snapshot(mem_conn, "20240102", verbose=False)
    n = mem_conn.execute("SELECT COUNT(*) FROM pool_snapshot").fetchone()[0]
    assert n == 1


# ----------------------------------------------------------------------
# 4. 月末日期
# ----------------------------------------------------------------------


def test_month_end_days_picks_last_trading_day(mem_conn):
    seed_calendar(mem_conn, ["20240130", "20240131", "20240228", "20240229"])
    assert P.month_end_days(mem_conn, "20240101", "20240228") == ["20240131", "20240228"]
    assert P.month_end_days(mem_conn, "20240101", "20240229") == ["20240131", "20240229"]


def test_load_snapshot_on_month_end_uses_previous_month(mem_conn):
    """**核心**：trade_date 正好是月末时，要用**上月**快照，不能用当月自己的。

    当月快照是用月末收盘后的数据算的 —— 拿它决定「月末这天买什么」，
    等于收盘后拿到名单再回头买当天，是同日内的前视偏差。
    """
    seed_calendar(mem_conn, cal_upto("20240229", 120))
    for snap, code in (("20231229", "600000.SH"), ("20240131", "600001.SH")):
        mem_conn.execute(
            "INSERT INTO pool_snapshot (snapshot_date, ts_code, reason) VALUES (?,?,?)",
            (snap, code, "x"))
    mem_conn.commit()

    # 20240131 当天要看的是 2023-12 的名单，不是 2024-01 自己的
    assert P.load_pool_snapshot(mem_conn, "20240131") == ["600000.SH"]
