"""M01 · ST 时点表（`st_period`）的测试。

重点验证四处会静默出错的地方：

1. **名称判定**：`G*ST国农` / `SST天海` 这类股改前缀，直接 `startswith('ST')` 会漏判
2. **退市封口**：`end_date=None` 只表示「名称之后没再变」，不代表「至今仍 ST」。
   不封口的话，早已退市的票会永远被当成当前 ST（实测多出 155 只）
3. **区间边界**：`start_date <= d <= end_date`，两端都要含
4. **旁证口径**：未股改 S 股（S佳通）涨跌幅也是 5%，会被误判成 ST
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.m01_ingest import schema  # noqa: E402
from src.m01_ingest import st_period as sp  # noqa: E402


@pytest.fixture()
def mem_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    schema.create_all(conn, verbose=False)
    yield conn
    conn.close()


def rec(code, name, start, end=None, reason="其他"):
    return {"ts_code": code, "name": name, "start_date": start,
            "end_date": end, "ann_date": start, "change_reason": reason}


# ----------------------------------------------------------------------
# 1. 名称判定
# ----------------------------------------------------------------------


@pytest.mark.parametrize("name,expect", [
    ("ST得润", "ST"),
    ("*ST国农", "*ST"),
    ("st得润", "ST"),            # 小写也要认
    ("G*ST国农", "*ST"),         # 股改前缀
    ("S*ST天海", "*ST"),         # 未股改 + 退市风险
    ("SST天海", "ST"),           # 未股改 + 其他风险
    ("*ST 海投", "*ST"),         # 名称里带空格
    ("平安银行", None),
    ("国华退", None),            # 退市整理不带 ST，靠 reason 识别
    ("", None),
])
def test_classify_name(name, expect):
    assert sp.classify_name(name) == expect


def test_classify_name_does_not_crash_on_s_prefix_normal():
    """'S佳通' 是未股改股，不是 ST —— 不能因为以 S 开头就判 ST。"""
    assert sp.classify_name("S佳通") is None


# ----------------------------------------------------------------------
# 2. 区间构造
# ----------------------------------------------------------------------


def test_build_rows_skips_non_st_names():
    rows, stat = sp.build_rows([
        rec("000001.SZ", "平安银行", "19910403"),
        rec("002055.SZ", "得润电子", "20060725"),
    ])
    assert rows == []
    assert stat["skipped"] == 2


def test_build_rows_keeps_st_intervals():
    rows, stat = sp.build_rows([
        rec("000004.SZ", "ST深安达", "19990427", "20010305", "ST"),
        rec("000004.SZ", "深安达A", "20010306", "20010417", "撤销ST"),
        rec("000004.SZ", "*ST国农", "20060421", "20060817", "*ST"),
    ])
    assert len(rows) == 2
    assert stat["ST"] == 1 and stat["*ST"] == 1
    assert rows[0] == ("000004.SZ", "19990427", "20010305", "ST", "ST", "namechange")


def test_delisting_period_recognized_by_reason():
    """「国华退」名称不带 ST，但必须识别为退市整理并入库。"""
    rows, stat = sp.build_rows([
        rec("000004.SZ", "国华退", "20260623", None, "退市整理期"),
    ])
    assert len(rows) == 1
    assert rows[0][3] == "退市整理"
    assert stat["退市整理"] == 1


def test_null_end_capped_at_delist_date():
    """**核心回归**：退市股的 NULL 区间必须按退市日封口。

    不封口后果实测：470 条 NULL 区间里 272 条属于已退市股，
    做「2024-01-02 的 ST 集合」会多出 155 只早已退市的票。
    """
    rows, stat = sp.build_rows(
        [rec("002731.SZ", "萃华退", "20230619", None, "退市整理期")],
        delist_map={"002731.SZ": "20261113"},
    )
    assert rows[0][2] == "20261113", "end_date 应被封到退市日"
    assert stat["capped"] == 1


def test_null_end_kept_when_still_listed():
    """在市股的 NULL 区间保持 NULL（= 至今）。"""
    rows, stat = sp.build_rows(
        [rec("002055.SZ", "ST得润", "20260106", None, "ST")],
        delist_map={},
    )
    assert rows[0][2] is None
    assert stat["capped"] == 0


def test_null_end_not_capped_when_delist_before_start():
    """退市日早于戴帽日属于脏数据，不能拿它封口（否则 end < start）。"""
    rows, _ = sp.build_rows(
        [rec("000001.SZ", "ST某股", "20240101", None, "ST")],
        delist_map={"000001.SZ": "20230101"},
    )
    assert rows[0][2] is None


# ----------------------------------------------------------------------
# 3. 区间查询边界
# ----------------------------------------------------------------------


def _insert(conn, code, start, end, st_type="ST"):
    conn.execute(
        "INSERT OR REPLACE INTO st_period (ts_code, start_date, end_date, st_type, "
        "reason, source) VALUES (?,?,?,?,?,?)",
        (code, start, end, st_type, None, "namechange"))
    conn.commit()


def test_st_set_includes_both_boundaries(mem_conn):
    """区间两端都算在内：start_date 当天已是 ST，end_date 当天仍是 ST。"""
    _insert(mem_conn, "600001.SH", "20240101", "20240630")
    assert "600001.SH" in sp.st_set_from_table(mem_conn, "20240101")
    assert "600001.SH" in sp.st_set_from_table(mem_conn, "20240630")
    assert "600001.SH" not in sp.st_set_from_table(mem_conn, "20231231")
    assert "600001.SH" not in sp.st_set_from_table(mem_conn, "20240701")


def test_st_set_handles_open_interval(mem_conn):
    """end_date 为 NULL = 至今仍 ST。"""
    _insert(mem_conn, "600002.SH", "20240101", None)
    assert "600002.SH" in sp.st_set_from_table(mem_conn, "20251231")


def test_st_set_dedups_multiple_types(mem_conn):
    """同一只票同时有 ST 和 *ST 两段重叠时，集合里只算一次。"""
    _insert(mem_conn, "600003.SH", "20240101", "20241231", "ST")
    _insert(mem_conn, "600003.SH", "20240601", "20250630", "*ST")
    got = sp.st_set_from_table(mem_conn, "20240701")
    assert got == {"600003.SH"}


# ----------------------------------------------------------------------
# 4. 旁证（limit_price 反推）
# ----------------------------------------------------------------------


def _bar(conn, code, date, pre, up, susp=0):
    conn.execute(
        "INSERT INTO daily_bar (ts_code, trade_date, close, pre_close, limit_up, "
        "is_suspended, adj_source) VALUES (?,?,?,?,?,?,?)",
        (code, date, pre, pre, up, susp, "derived"))
    conn.commit()


def test_limit_price_detects_st_by_5pct_ratio(mem_conn):
    _bar(mem_conn, "600001.SH", "20240102", 10.00, 10.50, 0)     # 5% → ST
    _bar(mem_conn, "600002.SH", "20240102", 10.00, 11.00, 0)     # 10% → 正常
    st, normal = sp.st_set_from_limit_price(mem_conn, "20240102")
    assert st == {"600001.SH"}
    assert normal == {"600002.SH"}


def test_limit_price_tolerates_rounding(mem_conn):
    """低价股的 5% 涨跌停要四舍五入到 0.01，比值会偏到 1.06，不能死卡 1.05。"""
    _bar(mem_conn, "600003.SH", "20240102", 0.33, 0.35, 0)       # 0.3465→0.35，比值 1.0606
    st, _ = sp.st_set_from_limit_price(mem_conn, "20240102")
    assert st == {"600003.SH"}


def test_limit_price_skips_unreformed_s_stock(mem_conn):
    """S佳通 未股改也是 5% 涨跌幅，但它不是 ST —— 不能算进旁证。"""
    mem_conn.execute(
        "INSERT INTO stock_basic (ts_code, name, industry, market, board, list_date, "
        "delist_date, is_st, st_update_date, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("600182.SH", "S佳通", None, "主板", "主板", "19990101",
         None, 0, None, "2026-11-18"))
    mem_conn.commit()
    _bar(mem_conn, "600182.SH", "20240102", 10.00, 10.50, 0)
    st, _ = sp.st_set_from_limit_price(mem_conn, "20240102")
    assert st == set()


def test_limit_price_ignores_non_main_board(mem_conn):
    """创业板 ST 是 20%，与正常股比值接近，反推没有区分力，必须跳过。"""
    _bar(mem_conn, "300001.SZ", "20240102", 10.00, 12.00, 0)
    _bar(mem_conn, "688001.SH", "20240102", 10.00, 12.00, 0)
    st, normal = sp.st_set_from_limit_price(mem_conn, "20240102")
    assert st == set() and normal == set()


def test_limit_price_skips_suspended(mem_conn):
    """停牌日无涨跌停价，不能参与判定。"""
    _bar(mem_conn, "600004.SH", "20240102", 10.00, 10.50, 1)
    st, _ = sp.st_set_from_limit_price(mem_conn, "20240102")
    assert st == set()
