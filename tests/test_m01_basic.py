"""M01 证券主数据（stock_basic）的测试。

重点验证 T4 的决策：「退市股取两源交集，不查差异」。

这个决策有两个会静默出错的实现细节：
    · 退市股若写 `delist_date=NULL`，会被当成在市股票选进池子 —— **方向和幸存者偏差相反**，
      等于把已退市的票当成可买的
    · 交集算错（比如把"只在 BaoStock 有"的也写进去），就变成并集，等于信了单源
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from config import constants as C  # noqa: E402
from src.m01_ingest import basic as B  # noqa: E402
from src.m01_ingest import schema  # noqa: E402


@pytest.fixture()
def mem_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    schema.create_all(conn, verbose=False)
    yield conn
    conn.close()


def ts_record(code, name="测试", market="主板", list_date="20000101",
              delist_date=None, industry="测试业"):
    return {"ts_code": code, "name": name, "market": market,
            "list_date": list_date, "delist_date": delist_date,
            "industry": industry}


def bs_record(code, status="0", typ="1", out="2010-05-20"):
    ex, num = code.split(".")
    return {"ts_code": code, "code_name": "x",
            "ipoDate": "2000-01-01", "outDate": out,
            "type": typ, "status": status}


# ----------------------------------------------------------------------
# 交集逻辑（T4 核心决策）
# ----------------------------------------------------------------------


def test_delisted_uses_intersection():
    """两源都认的退市股才保留；Tushare-only 与 BaoStock-only 都排除。"""
    ts_d = [ts_record("600001.SH", delist_date="20091229"),
            ts_record("600009.SH", delist_date="20200101")]   # 只有 Tushare 有
    bs_all = [bs_record("600001.SH"),                        # 交集
              bs_record("600022.SH")]                        # 只有 BaoStock 有

    rows, st = B.build_rows([], ts_d, bs_all)

    codes = [r[0] for r in rows]
    assert "600001.SH" in codes, "交集必须保留"
    assert "600009.SH" not in codes, "Tushare-only 不采用"
    assert "600022.SH" not in codes, "BaoStock-only 不采用"
    assert st.delisted_kept == 1
    assert st.delisted_tushare == 2
    assert st.delisted_baostock == 2


def test_baostock_only_warned_not_written():
    """只在 BaoStock 有的退市股要计数告警，但不入库。"""
    ts_d = [ts_record("600001.SH", delist_date="20091229")]
    bs_all = [bs_record("600001.SH"), bs_record("600022.SH")]
    rows, st = B.build_rows([], ts_d, bs_all)
    assert any("仅 BaoStock 有" in w for w in st.warnings)
    assert len(rows) == 1


def test_baostock_filters_non_stock_and_listed():
    """BaoStock 的指数记录（type!=1）与在市记录（status!=0）不参与退市集合。"""
    ts_d = [ts_record("600001.SH", delist_date="20091229")]
    bs_all = [
        bs_record("600001.SH"),
        bs_record("000300.SH", typ="2"),      # 指数
        bs_record("600100.SH", status="1"),   # 在市
    ]
    _, st = B.build_rows([], ts_d, bs_all)
    assert st.delisted_baostock == 1, "只有股票+退市的才计数"


def test_listed_not_overwritten_by_delisted():
    """若同一代码既在在市表又在退市交集里，以在市为准。"""
    ts_l = [ts_record("600001.SH")]
    ts_d = [ts_record("600001.SH", delist_date="20091229")]
    bs_all = [bs_record("600001.SH")]
    rows, st = B.build_rows(ts_l, ts_d, bs_all)
    assert len(rows) == 1, "不该写两行"
    assert rows[0][6] is None, "在市股 delist_date 应为 NULL"
    assert st.delisted_kept == 0


# ----------------------------------------------------------------------
# 退市日期的三级兜底
# ----------------------------------------------------------------------


def test_delist_date_uses_tushare_first():
    ts_d = [ts_record("600001.SH", delist_date="20091229")]
    bs_all = [bs_record("600001.SH", out="2010-05-20")]
    rows, _ = B.build_rows([], ts_d, bs_all)
    assert rows[0][6] == "20091229", "优先用 Tushare 的 delist_date"


def test_delist_date_falls_back_to_baostock():
    """Tushare 没给 delist_date 时，用 BaoStock 的 outDate（要去横杠）。"""
    ts_d = [ts_record("600001.SH", delist_date=None)]
    bs_all = [bs_record("600001.SH", out="2010-05-20")]
    rows, _ = B.build_rows([], ts_d, bs_all)
    assert rows[0][6] == "20100520"


def test_delist_date_sentinel_when_both_missing():
    """两源都没有退市日期 → 用 00000000 哨兵，**绝不留 NULL**。

    留 NULL 会被 `delist_date IS NULL` 判为在市股票，选进池子去回测 ——
    等于把已退市的票当成可买的，方向比幸存者偏差更糟。
    """
    ts_d = [ts_record("600001.SH", delist_date=None)]
    bs_all = [bs_record("600001.SH", out="")]
    rows, _ = B.build_rows([], ts_d, bs_all)
    assert rows[0][6] == "00000000"
    assert rows[0][6] is not None


# ----------------------------------------------------------------------
# 板块映射
# ----------------------------------------------------------------------


def test_market_to_board_mapping():
    cases = [
        ("主板", C.BOARD_MAIN), ("创业板", C.BOARD_GEM),
        ("科创板", C.BOARD_STAR), ("北交所", C.BOARD_BSE),
    ]
    ts_l = [ts_record(f"60000{i}.SH", market=m) for i, (m, _) in enumerate(cases)]
    rows, _ = B.build_rows(ts_l, [], [])
    boards = [r[4] for r in rows]
    for _, expect in cases:
        assert expect in boards


def test_unknown_market_defaults_to_main():
    """未知 market 兜底为主板，但这是宽松兜底——校验里会发现板块分布异常。"""
    rows, _ = B.build_rows([ts_record("600001.SH", market="某新板块")], [], [])
    assert rows[0][4] == C.BOARD_MAIN


# ----------------------------------------------------------------------
# 分流告警（前提失效的信号）
# ----------------------------------------------------------------------


def test_divergence_warn_when_too_large():
    """两源退市股数量差异 > 5% → 告警，说明"差异足够小"的前提可能失效。"""
    # Tushare 100 只，BaoStock 60 只，差异 40% > 5%
    ts_d = [ts_record(f"60{i:04d}.SH", delist_date="20200101") for i in range(100)]
    bs_all = [bs_record(f"60{i:04d}.SH") for i in range(60)]
    _, st = B.build_rows([], ts_d, bs_all)
    assert any("超过" in w and "阈值" in w for w in st.warnings)


def test_no_divergence_warn_when_close():
    """差异小（<5%）不告警 —— 这是当前 Tushare 344 vs BaoStock 342 的情形。"""
    ts_d = [ts_record(f"60{i:04d}.SH", delist_date="20200101") for i in range(100)]
    bs_all = [bs_record(f"60{i:04d}.SH") for i in range(99)]
    _, st = B.build_rows([], ts_d, bs_all)
    assert not any("阈值" in w for w in st.warnings)


# ----------------------------------------------------------------------
# 入库与校验
# ----------------------------------------------------------------------


def test_run_basic_writes_and_verifies(mem_conn, monkeypatch):
    """端到端：写入后校验应通过，且退市股可查。"""
    ts_l = [ts_record("600000.SH", market="主板"),
            ts_record("300001.SZ", market="创业板")]
    ts_d = [ts_record("600001.SH", name="邯郸钢铁(退)", delist_date="20091229")]
    bs_all = [bs_record("600001.SH")]

    monkeypatch.setattr(B, "fetch_tushare_basic",
                        lambda c, s: ts_l if s == "L" else ts_d)
    monkeypatch.setattr(B, "fetch_baostock_basic", lambda: bs_all)

    st = B.run_basic(mem_conn, client=None)
    assert st.written == 3
    assert st.delisted_kept == 1
    assert B.verify_basic(mem_conn) is True

    r = mem_conn.execute(
        "SELECT delist_date FROM stock_basic WHERE ts_code='600001.SH'").fetchone()
    assert r[0] == "20091229"


def test_verify_fails_when_no_delisted(mem_conn):
    """退市股为 0 → 必须判失败（幸存者偏差无法消除）。"""
    mem_conn.execute(
        "INSERT INTO stock_basic VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("600000.SH", "浦发", None, "主板", "MAIN", "19991110", None, 0, None, "t"))
    mem_conn.commit()
    assert B.verify_basic(mem_conn) is False


def test_verify_warns_single_board(mem_conn):
    """板块只有一种 → market→board 映射可能失效，判失败。"""
    rows = [
        ("600000.SH", "a", None, "主板", "MAIN", "20000101", None, 0, None, "t"),
        ("600001.SH", "b", None, "主板", "MAIN", "20000101", "20091229", 0, None, "t"),
    ]
    mem_conn.executemany("INSERT INTO stock_basic VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    mem_conn.commit()
    assert B.verify_basic(mem_conn) is False
