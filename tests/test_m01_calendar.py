"""M01 交易日历的测试。

重点验证两处：
    · 按年拉（避免 limit 截断）—— 2010–2026 全量 6,209 天，一次拉会超 6000
    · 校验用**外部基准**（年交易日数 235–255），不是"有数据就算过"
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.m01_ingest import calendar as CAL  # noqa: E402
from src.m01_ingest import schema  # noqa: E402


def resp(items, fields):
    return {"code": 0, "data": {"items": items, "fields": fields}}


CAL_FIELDS = ["exchange", "cal_date", "is_open", "pretrade_date"]


class FakeClient:
    def __init__(self, by_year: dict[int, list]):
        self.by_year = by_year
        self.calls = 0
        self.rate_limits = 0
        self.upstream_retries = 0

    def call(self, api_name, params=None, fields="", retries=3, auto_limit=True):
        self.calls += 1
        p = params or {}
        year = int(str(p.get("start_date", "20200101"))[:4])
        q = self.by_year.get(year)
        if q is None:
            return resp([], CAL_FIELDS)
        return resp(q, CAL_FIELDS)

    @staticmethod
    def rows(r):
        return (r.get("data") or {}).get("items") or []

    @staticmethod
    def fields(r):
        return (r.get("data") or {}).get("fields") or []

    @classmethod
    def to_records(cls, r):
        f = cls.fields(r)
        return [dict(zip(f, row)) for row in cls.rows(r)]


@pytest.fixture()
def mem_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    schema.create_all(conn, verbose=False)
    yield conn
    conn.close()


def year_rows(year: int, n_open: int = 242) -> list[list]:
    """构造一年的日历：n_open 个交易日 + 若干休市日。"""
    rows: list[list] = []
    prev_open = ""
    for i in range(n_open):
        d = f"{year}{i // 28 + 1:02d}{i % 28 + 1:02d}"
        rows.append(["SSE", d, 1, prev_open])
        prev_open = d
    for i in range(10):
        d = f"{year}123{i}"
        rows.append(["SSE", d, 0, prev_open])
    return rows


# ----------------------------------------------------------------------
# 按年拉
# ----------------------------------------------------------------------


def test_pulls_year_by_year(mem_conn):
    """按年分批拉，每年一次请求 —— 避免全量超 limit 6000 被截断。"""
    client = FakeClient({2023: year_rows(2023), 2024: year_rows(2024)})
    stats = CAL.run_calendar(client, mem_conn, 2023, 2024)
    assert set(stats) == {2023, 2024}
    assert client.calls == 2, "两年应只发两次请求"
    n = mem_conn.execute("SELECT COUNT(*) FROM trade_cal").fetchone()[0]
    assert n == len(year_rows(2023)) + len(year_rows(2024))


def test_single_range_would_exceed_limit():
    """反证：17 年一次拉会超 6000 —— 这解释了为什么要按年。

    2010–2026 共 17 年，每年约 365 天 = 6,205 行 > TUSHARE_MAX_LIMIT (6000)。
    这类截断**不报错**，只会静默丢最后半年。
    """
    from config.constants import TUSHARE_MAX_LIMIT
    total_days = 17 * 365
    assert total_days > TUSHARE_MAX_LIMIT, "若这行失败，说明常量改了，需要重新评估分年策略"


def test_idempotent_rerun(mem_conn):
    """重复跑不产生重复行（cal_date 是主键，INSERT OR REPLACE）。"""
    client = FakeClient({2024: year_rows(2024)})
    CAL.run_calendar(client, mem_conn, 2024, 2024)
    n1 = mem_conn.execute("SELECT COUNT(*) FROM trade_cal").fetchone()[0]
    CAL.run_calendar(client, mem_conn, 2024, 2024)
    n2 = mem_conn.execute("SELECT COUNT(*) FROM trade_cal").fetchone()[0]
    assert n1 == n2


def test_empty_year_skipped(mem_conn):
    """某年返回 0 行不写 checkpoint（可重试）。"""
    client = FakeClient({2024: []})
    CAL.run_calendar(client, mem_conn, 2024, 2024)
    n = mem_conn.execute(
        "SELECT COUNT(*) FROM checkpoint WHERE task='cal:2024'").fetchone()[0]
    assert n == 0


# ----------------------------------------------------------------------
# 校验
# ----------------------------------------------------------------------


def test_verify_fails_on_abnormal_year_days(mem_conn):
    """某年交易日只有 100 天 → 必须失败（外部常识基准 235–255）。"""
    for y, n in ((2023, 242), (2024, 100)):
        mem_conn.executemany(
            "INSERT OR REPLACE INTO trade_cal VALUES (?,?,?)",
            [(r[1], r[2], r[3]) for r in year_rows(y, n)])
    mem_conn.commit()
    assert CAL.verify(mem_conn) is False


def test_verify_passes_on_normal_years(mem_conn):
    """正常年份通过。"""
    for y in (2023, 2024):
        mem_conn.executemany(
            "INSERT OR REPLACE INTO trade_cal VALUES (?,?,?)",
            [(r[1], r[2], r[3]) for r in year_rows(y, 242)])
    mem_conn.commit()
    assert CAL.verify(mem_conn) is True


def test_verify_empty_fails(mem_conn):
    assert CAL.verify(mem_conn) is False


def test_verify_catches_daily_bar_date_not_trading_day(mem_conn):
    """**双源互证**：daily_bar 里出现非交易日 → 必须失败。

    这条是外部对账，不是自己跟自己比。
    若 daily_bar 有 20240106（周六）的数据，说明要么日历错、要么行情错。
    """
    mem_conn.executemany(
        "INSERT OR REPLACE INTO trade_cal VALUES (?,?,?)",
        [(r[1], r[2], r[3]) for r in year_rows(2024, 242)])
    # 插一条不在日历里的 daily_bar
    mem_conn.execute(
        "INSERT INTO daily_bar (ts_code, trade_date, close, adj_source) VALUES (?,?,?,?)",
        ("600000.SH", "20241231", 10.0, "derived"))   # year_rows 只造到 12xx 前几位
    mem_conn.commit()
    # 该日期在日历里不存在 → 应失败
    assert CAL.verify(mem_conn) is False


def test_verify_detects_missing_coverage_of_daily_bar(mem_conn):
    """日历未覆盖 daily_bar 区间 → 失败。"""
    # 日历只有 2024 上半年，daily_bar 有 2025 的数据
    mem_conn.executemany(
        "INSERT OR REPLACE INTO trade_cal VALUES (?,?,?)",
        [("20240102", 1, None), ("20240103", 1, "20240102")])
    mem_conn.execute(
        "INSERT INTO daily_bar (ts_code, trade_date, close, adj_source) VALUES (?,?,?,?)",
        ("600000.SH", "20240102", 10.0, "derived"))
    mem_conn.commit()
    # 年交易日数不足 → 已经会失败；这里主要确认不会误判为通过
    assert CAL.verify(mem_conn, ("20240101", "20251231")) is False
