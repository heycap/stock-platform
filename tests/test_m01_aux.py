"""M01 辅助表（moneyflow / daily_basic / index_bar）的测试。

重点验证三处会静默出错的地方：
    · 单位换算（万元→元 ×10000，千元→元 ×1000）—— 错了差 10000 倍不报错
    · `moneyflow` 的字段顺序是 trade_date 在前 —— 靠位置取值必错
    · `daily_basic` 会返回 code=0 但 0 行 —— 只判 code 会静默跳过整天
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from config import constants as C  # noqa: E402
from src.m01_ingest import aux_tables as aux  # noqa: E402
from src.m01_ingest import pipeline as P  # noqa: E402
from src.m01_ingest import schema  # noqa: E402


def resp(items, fields, code=0):
    return {"code": code, "data": {"items": items, "fields": fields}}


class FakeClient:
    def __init__(self, by_api: dict[str, list]):
        self.by_api = {k: list(v) for k, v in by_api.items()}
        self.calls = 0
        self.retries = 0
        self.rate_limits = 0
        self.seen_fields: list[str] = []

    def call(self, api_name, params=None, fields="", retries=3, auto_limit=True):
        self.calls += 1
        self.seen_fields.append(fields)
        q = self.by_api.get(api_name, [])
        if not q:
            return resp([], [])
        item = q.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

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

    def truncation_warning(self, r):
        return None


@pytest.fixture()
def mem_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    schema.create_all(conn, verbose=False)
    yield conn
    conn.close()


# ----------------------------------------------------------------------
# moneyflow
# ----------------------------------------------------------------------

MF_FIELDS = ["trade_date", "ts_code", "buy_elg_amount", "buy_lg_amount",
             "buy_md_amount", "buy_sm_amount", "net_mf_amount",
             "sell_elg_amount", "sell_lg_amount", "sell_md_amount",
             "sell_sm_amount"]


def test_moneyflow_unit_converted_to_yuan():
    """资金流万元 → 元（×10000）。

    构造：小单买入 100 万元 → 入库应为 1,000,000 元。
    """
    row = ["20240102", "600000.SH", 0.0, 200.0, 300.0, 100.0, -50.0,
           0.0, 50.0, 100.0, 200.0]
    client = FakeClient({"moneyflow": [resp([row], MF_FIELDS)]})
    out = aux.fetch_moneyflow(client, "20240102")
    assert len(out) == 1
    rec = out[0]
    # 列序：ts_code, trade_date, buy_sm, sell_sm, buy_md, sell_md, buy_lg, sell_lg, buy_elg, sell_elg, net_lg, net_mf, source
    assert rec[2] == pytest.approx(100.0 * 10_000), "小单买入 100 万 → 100 万元转 1000000 元"
    assert rec[6] == pytest.approx(200.0 * 10_000), "大单买入"
    assert rec[7] == pytest.approx(50.0 * 10_000), "大单卖出"


def test_moneyflow_net_lg_computed():
    """net_lg_amount 自己算（买 - 卖），源头没这个字段。"""
    row = ["20240102", "600000.SH", 0.0, 200.0, 0.0, 0.0, 0.0,
           0.0, 50.0, 0.0, 0.0]
    client = FakeClient({"moneyflow": [resp([row], MF_FIELDS)]})
    out = aux.fetch_moneyflow(client, "20240102")
    net_lg = out[0][10]
    assert net_lg == pytest.approx((200.0 - 50.0) * 10_000)


def test_moneyflow_field_order_by_name_not_position():
    """moneyflow 的字段顺序是 trade_date 在前、ts_code 在后 —— 按名取值才不会错。

    若代码里用 `r[0]` 当 ts_code，会把日期写进代码列，且不报错。
    """
    row = ["20240102", "600000.SH", 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    client = FakeClient({"moneyflow": [resp([row], MF_FIELDS)]})
    rec = aux.fetch_moneyflow(client, "20240102")[0]
    assert rec[0] == "600000.SH", "ts_code 必须是代码，不是日期"
    assert rec[1] == "20240102"


def test_moneyflow_requests_fields_explicitly():
    """必须显式传 fields —— stock_basic 的 delist_date 坑证明默认字段靠不住。"""
    client = FakeClient({"moneyflow": [resp([], MF_FIELDS)]})
    aux.fetch_moneyflow(client, "20240102")
    assert client.seen_fields and "buy_lg_amount" in client.seen_fields[0]


def test_moneyflow_empty_returns_empty_list():
    client = FakeClient({"moneyflow": [resp([], MF_FIELDS)]})
    assert aux.fetch_moneyflow(client, "20240102") == []


# ----------------------------------------------------------------------
# daily_basic
# ----------------------------------------------------------------------

DB_FIELDS = ["ts_code", "trade_date", "turnover_rate", "turnover_rate_f",
             "volume_ratio", "pe_ttm", "pb", "ps_ttm", "dv_ttm",
             "total_mv", "circ_mv"]


def test_daily_basic_mv_converted_to_yuan():
    """市值万元 → 元（×10000）。

    用真实数据锚定：302132.SZ 20240102，close=44.31，total_share=59076 万股
    → total_mv = 2617659.77 万元 = 261.77 亿元。
    """
    row = ["302132.SZ", "20240102", 1.3033, 2.8208, 1.37,
           268.80, 10.997, 15.61, 0.0672, 2617659.77, 2617659.77]
    client = FakeClient({"daily_basic": [resp([row], DB_FIELDS)]})
    rec = aux.fetch_daily_basic(client, "20240102")[0]
    # 列序：ts_code, trade_date, turnover_rate, turnover_rate_f, volume_ratio,
    #       pe_ttm, pb, ps_ttm, dv_ttm, total_mv, circ_mv
    assert rec[9] == pytest.approx(2617659.77 * 10_000)
    assert rec[9] / 1e8 == pytest.approx(261.77, abs=0.01), "应约 261.77 亿元"
    assert rec[2] == pytest.approx(1.3033), "换手率是百分数，不做换算"


def test_daily_basic_code_zero_but_empty_is_detected():
    """**核心坑**：code=0 但 0 行 —— 不能当成"当天无数据"。

    实测 daily_basic 在限流时返回 {code:0, items:[]}。
    若只判 code，会把整天数据静默跳过，且不报错。
    """
    client = FakeClient({"daily_basic": [resp([], DB_FIELDS)]})
    out = aux.fetch_daily_basic(client, "20240102")
    assert out == []

    # 而 has_rows 必须能识别这种"假成功"
    assert P.has_rows(resp([], DB_FIELDS)) is False
    assert P.has_rows(resp([["x"]], ["a"])) is True


# ----------------------------------------------------------------------
# index_bar
# ----------------------------------------------------------------------

IDX_FIELDS = ["ts_code", "trade_date", "close", "open", "high", "low",
              "pre_close", "change", "pct_chg", "vol", "amount"]


def test_index_amount_qian_to_yuan():
    """指数成交额千元 → 元（×1000）。

    真实锚点：000300.SH 20240110 amount=159777649.8381 千元 = 1597.8 亿元。
    """
    row = ["000300.SH", "20240110", 3277.13, 3281.67, 3312.92, 3268.25,
           3292.50, -15.37, -0.4668, 94199366.0, 159777649.8381]
    client = FakeClient({"index_daily": [resp([row], IDX_FIELDS)]})
    out = aux.fetch_index(client, "000300.SH", "20240101", "20240110")
    assert len(out) == 1
    rec = out[0]
    # 列序：index_code, trade_date, open, high, low, close, vol, amount
    assert rec[0] == "000300.SH"
    assert rec[7] == pytest.approx(159777649.8381 * 1000)
    assert rec[7] / 1e8 == pytest.approx(1597.78, abs=0.1), "应约 1597.8 亿元"


def test_index_pulls_four_codes(mem_conn):
    """四个指数都拉，各写各的 checkpoint。"""
    rows = [["000300.SH", "20240102", 1, 1, 1, 1, 1, 1, 1, 10.0, 1000.0]]
    by_api = {"index_daily": [resp(rows, IDX_FIELDS) for _ in aux.INDEX_CODES]}
    client = FakeClient(by_api)
    st = aux.run_index(client, mem_conn, "20240101", "20240110")
    assert st.dates_done == len(aux.INDEX_CODES)
    n = mem_conn.execute("SELECT COUNT(DISTINCT index_code) FROM index_bar").fetchone()[0]
    assert n == len(aux.INDEX_CODES)


def test_index_skips_done_same_range(mem_conn):
    """同区间的已完成指数不重拉。"""
    P.save_checkpoint(mem_conn, "idx:000300.SH",
                      "000300.SH:20240101:20240110", "DONE", 100)
    client = FakeClient({})
    st = aux.run_index(client, mem_conn, "20240101", "20240110")
    assert st.dates_skipped == 1
    assert client.calls == len(aux.INDEX_CODES) - 1


def test_index_reruns_when_range_changed(mem_conn):
    """**核心缺陷回归**：区间变了必须重拉，不能因为代码做过就跳过。

    2026-11-17 踩过：cursor 只记代码，先拉 1 个月验证后再拉 2 年，
    整段被跳过，库里只有 22 天数据且不报错。
    现在 cursor 带区间，区间不同必然重拉。
    """
    P.save_checkpoint(mem_conn, "idx:000300.SH",
                      "000300.SH:20240101:20240131", "DONE", 22)
    rows = [["000300.SH", "20240102", 1, 1, 1, 1, 1, 1, 1, 10.0, 1000.0]]
    client = FakeClient({"index_daily": [resp(rows, IDX_FIELDS)
                                         for _ in aux.INDEX_CODES]})
    st = aux.run_index(client, mem_conn, "20240101", "20251231")
    assert st.dates_skipped == 0, "区间变了不该跳过"
    assert st.dates_done == len(aux.INDEX_CODES)
    # 旧 checkpoint 被覆盖成新区间
    cur = mem_conn.execute(
        "SELECT cursor FROM checkpoint WHERE task='idx:000300.SH'").fetchone()[0]
    assert cur == "000300.SH:20240101:20251231"


# ----------------------------------------------------------------------
# 按日循环
# ----------------------------------------------------------------------


def test_empty_day_not_marked_done(mem_conn):
    """0 行的日期**不标 DONE** —— 否则 --resume 会永久跳过这一天。"""
    cal = [["SSE", "20240102", 1, ""]]
    client = FakeClient({
        "trade_cal": [resp(cal, ["exchange", "cal_date", "is_open", "pretrade_date"])],
        "moneyflow": [resp([], MF_FIELDS)],
    })
    st = aux.run_by_date(client, mem_conn, "moneyflow", "mf:", aux.fetch_moneyflow,
                         "20240102", "20240102", False, aux.INSERT_MF)
    assert st.empty_days == ["20240102"]
    assert st.dates_done == 0
    n = mem_conn.execute("SELECT COUNT(*) FROM checkpoint").fetchone()[0]
    assert n == 0, "0 行不该写 DONE 记录"


def test_resume_skips_done_date(mem_conn):
    P.save_checkpoint(mem_conn, "mf:20240102", "20240102", "DONE", 5000)
    cal = [["SSE", "20240102", 1, ""], ["SSE", "20240103", 1, ""]]
    row = ["20240103", "600000.SH", 0, 0, 0, 0, 0, 0, 0, 0, 0]
    client = FakeClient({
        "trade_cal": [resp(cal, ["exchange", "cal_date", "is_open", "pretrade_date"])],
        "moneyflow": [resp([row], MF_FIELDS)],
    })
    st = aux.run_by_date(client, mem_conn, "moneyflow", "mf:", aux.fetch_moneyflow,
                         "20240102", "20240103", True, aux.INSERT_MF)
    assert st.dates_skipped == 1
    assert st.dates_done == 1


def test_checkpoint_prefix_isolation(mem_conn):
    """不同表的前缀必须隔离 —— mf: 的进度不能被 db: 误用。"""
    P.save_checkpoint(mem_conn, "mf:20240102", "20240102", "DONE", 100)
    assert P.done_cursors(mem_conn, "mf:") == {"20240102"}
    assert P.done_cursors(mem_conn, "db:") == set()
    assert P.done_cursors(mem_conn, "day:") == set()


def test_consecutive_empty_aborts(mem_conn):
    """连续 3 天 0 行且零成功 → 中止，不空转。"""
    days = [[f"SSE", f"2024010{i+2}", 1, ""] for i in range(5)]
    client = FakeClient({
        "trade_cal": [resp(days, ["exchange", "cal_date", "is_open", "pretrade_date"])],
        "moneyflow": [resp([], MF_FIELDS) for _ in range(5)],
    })
    st = aux.run_by_date(client, mem_conn, "moneyflow", "mf:", aux.fetch_moneyflow,
                         "20240102", "20240106", False, aux.INSERT_MF)
    assert len(st.empty_days) == 3


# ----------------------------------------------------------------------
# 单位常量一致性
# ----------------------------------------------------------------------


def test_unit_constants_match_docs():
    """库内单位必须是「元」—— 三张表的金额字段共用这一套。"""
    assert C.MONEYFLOW_SOURCE_UNIT == 10_000
    assert C.MV_SOURCE_UNIT == 10_000
    assert C.AMOUNT_SOURCE_UNIT == 1_000
    assert C.AMOUNT_DB_UNIT == 1
    assert C.MV_DB_UNIT == 1


# ----------------------------------------------------------------------
# 区间覆盖对账（2026-11-17 事故回归）
# ----------------------------------------------------------------------


def test_verify_fails_when_index_range_incomplete(mem_conn):
    """**事故回归**：只拉了 1 个月的 index_bar 必须判 FAIL。

    2026-11-17：拉 `--start 20240101 --end 20240131` 做验证，拿到 22 行 × 4 指数，
    就在报告里写「✅ 已真实入库」。老板要的是 2 年，22/485 = 4.5% 却拿了 ✅。

    根因是校验只判 `COUNT(*) > 0`（问"有数据吗"），
    而不是"区间对上了吗"。现在必须拿外部期望区间对账。
    """
    rows = [["000300.SH", "20240102", 1, 1, 1, 1, 1, 1, 1, 10.0, 1000.0]]
    for code, _ in aux.INDEX_CODES:
        mem_conn.execute(
            "INSERT INTO index_bar VALUES (?,?,?,?,?,?,?,?)",
            (code, "20240102", 1, 1, 1, 1, 1, 1))
    mem_conn.commit()

    # 期望 2 年，实际只有 1 天 → 必须 FAIL
    assert aux.verify(mem_conn, ("20240101", "20251231")) is False


def _seed_all_tables(conn):
    """把三张表都填到覆盖区间，供通过性测试用。"""
    for code, _ in aux.INDEX_CODES:
        for d in ("20240102", "20251231"):
            conn.execute(
                "INSERT INTO index_bar VALUES (?,?,?,?,?,?,?,?)",
                (code, d, 1, 1, 1, 1, 1, 1))
    for d in ("20240102", "20251231"):
        conn.execute(
            "INSERT INTO moneyflow (ts_code, trade_date, buy_lg_amount, sell_lg_amount, "
            "net_lg_amount, source) VALUES (?,?,?,?,?,?)",
            ("600000.SH", d, 100.0, 50.0, 50.0, "tushare_moneyflow"))
        conn.execute(
            "INSERT INTO daily_basic (ts_code, trade_date, total_mv, circ_mv) "
            "VALUES (?,?,?,?)", ("600000.SH", d, 1e10, 1e10))
    # 单位核验需要 daily_bar 有对应成交额
    for d in ("20240102", "20251231"):
        conn.execute(
            "INSERT INTO daily_bar (ts_code, trade_date, close, vol, amount, adj_source) "
            "VALUES (?,?,?,?,?,?)", ("600000.SH", d, 10.0, 1000.0, 1e6, "derived"))
    conn.commit()


def test_verify_passes_when_range_covered(mem_conn):
    """区间覆盖完整时通过。"""
    _seed_all_tables(mem_conn)
    assert aux.verify(mem_conn, ("20240101", "20251231")) is True


def test_verify_without_expect_is_lenient_and_that_is_the_bug(mem_conn):
    """不传期望区间时只判存在性 —— 这正是事故根因，测试把行为钉住。

    若将来有人把 `verify(conn)` 简化回不带区间，这条会提醒他：
    不传区间时 1 行数据也能过。
    """
    _seed_all_tables(mem_conn)
    # 删掉除 20240102 之外的 index 数据，只留一天
    mem_conn.execute("DELETE FROM index_bar WHERE trade_date != '20240102'")
    mem_conn.commit()

    loose = aux.verify(mem_conn)                                  # 不带区间
    strict = aux.verify(mem_conn, ("20240101", "20251231"))       # 带区间
    assert strict is False, "带区间必须 FAIL（这正是事故场景）"
    assert loose is True, "不带区间时只有 1 天也能过 —— 这就是为什么命令行必须传区间"


def test_coverage_ok_reports_which_end_missing(mem_conn):
    """缺口报得具体：起点晚 / 终点早，分别说清。"""
    ok1, note1 = aux._coverage_ok(mem_conn, "index_bar", "20240301", "20251231",
                                  ("20240101", "20251231"))
    assert ok1 is False and "起点" in note1

    ok2, note2 = aux._coverage_ok(mem_conn, "index_bar", "20240102", "20240601",
                                  ("20240101", "20251231"))
    assert ok2 is False and "终点" in note2


def test_holiday_boundary_not_a_false_failure(mem_conn):
    """**假失败回归**：20240101 是元旦，数据只能从 20240102 开始，不该判错。

    严格比较 `lo <= 20240101` 会让所有正确数据都失败。
    假失败会让人不再信任校验，比没有校验更糟。
    """
    ok, note = aux._coverage_ok(mem_conn, "daily_bar", "20240102", "20251231",
                                ("20240101", "20251231"))
    assert ok is True, f"元旦边界应通过，实际：{note}"


def test_tolerance_does_not_mask_real_gap(mem_conn):
    """容差不能被真缺口钻空子：晚 60 天必须失败。"""
    ok, _ = aux._coverage_ok(mem_conn, "index_bar", "20240301", "20251231",
                             ("20240101", "20251231"))
    assert ok is False
