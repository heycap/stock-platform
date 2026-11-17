"""M01 拉数编排的测试（假客户端，不联网）。

重点验证几处会静默出错的地方：
    · 单位换算方向（vol 手 / amount 千元 → 入库手/元）
    · 两阶段拆分：阶段一不许写因子，阶段二才回填
    · 封板判定（含"盘中打开过"不算封死）
    · 截断告警、连续失败中止
    · 断点续传不重复拉
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from config import constants as C  # noqa: E402
from src.m01_ingest import backfill as bf  # noqa: E402
from src.m01_ingest import schema  # noqa: E402


# ----------------------------------------------------------------------
# 假客户端
# ----------------------------------------------------------------------


def resp(items, fields=None, code=0):
    return {"code": code, "data": {"items": items, "fields": fields or []}}


class FakeClient:
    """按 api_name 返回预设响应，并记录调用次数。"""

    def __init__(self, by_api: dict[str, list]):
        self.by_api = {k: list(v) for k, v in by_api.items()}
        self.calls = 0
        self.retries = 0
        self.url = "fake"

    def call(self, api_name, params=None, fields="", retries=3, auto_limit=True):
        self.calls += 1
        queue = self.by_api.get(api_name, [])
        if not queue:
            return resp([])
        item = queue.pop(0)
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
        from config.constants import TUSHARE_DEFAULT_LIMIT
        return "被截断" if len(self.rows(r)) == TUSHARE_DEFAULT_LIMIT else None


DAILY_FIELDS = ["ts_code", "trade_date", "open", "high", "low", "close",
                "pre_close", "change", "pct_chg", "vol", "amount"]

# daily_bar 插入行的下标（与 backfill.INSERT_BAR 的列顺序一致）。
# 第一次写测试时手数错了两个位置，导致封板断言"通过"在错误字段上 ——
# 所以显式声明，不再靠数。
I_VOL, I_AMOUNT = 14, 15
I_LIMIT_UP, I_LIMIT_DOWN = 16, 17
I_SUSPENDED, I_UP_CLOSE, I_DOWN_CLOSE = 18, 19, 20
I_ADJ_SOURCE = 13
LIMIT_FIELDS = ["trade_date", "ts_code", "up_limit", "down_limit"]
SUSP_FIELDS = ["ts_code", "trade_date", "suspend_timing", "suspend_type"]


def daily_row(code="600000.SH", date="20240102", close=10.0, pre=10.0,
              high=10.5, low=9.5, pct=0.0, vol=1000.0, amt=1_000_000.0):
    return [code, date, 10.0, high, low, close, pre, 0.0, pct, vol, amt]


# ----------------------------------------------------------------------
# 阶段一：单位换算
# ----------------------------------------------------------------------


def test_fetch_day_unit_conversion():
    """vol 手 → 手（×100/100=不变）；amount 千元 → 元（×1000）。"""
    client = FakeClient({
        "daily": [resp([daily_row(vol=1000.0, amt=1_000_000.0)], DAILY_FIELDS)],
        "stk_limit": [resp([], LIMIT_FIELDS)],
        "suspend_d": [resp([], SUSP_FIELDS)],
    })
    rows, _ = bf.fetch_day(client, "20240102")
    assert len(rows) == 1
    row = rows[0]
    # vol: 1000 手 × VOL_SOURCE_UNIT(100) / VOL_DB_UNIT(100) = 1000 手
    assert row[I_VOL] == pytest.approx(1000.0)
    # amount: 1,000,000 千元 × 1000 / 1 = 10 亿元
    assert row[I_AMOUNT] == pytest.approx(1_000_000.0 * 1000)


def test_fetch_day_leaves_adj_empty():
    """阶段一**不许**写复权价与因子 —— 那是阶段二的活。"""
    client = FakeClient({
        "daily": [resp([daily_row()], DAILY_FIELDS)],
        "stk_limit": [resp([], LIMIT_FIELDS)],
        "suspend_d": [resp([], SUSP_FIELDS)],
    })
    rows, _ = bf.fetch_day(client, "20240102")
    row = rows[0]
    # 下标 8..12 是 open_adj/high_adj/low_adj/close_adj/adj_factor
    assert row[8] is None and row[9] is None and row[10] is None
    assert row[11] is None and row[12] is None
    assert row[I_ADJ_SOURCE] == C.ADJ_SOURCE_DERIVED, "来源标记应预先写上"


def test_fetch_day_row_width():
    """行宽必须与 INSERT 占位符数一致，否则 executemany 报 bindings 错。"""
    client = FakeClient({
        "daily": [resp([daily_row()], DAILY_FIELDS)],
        "stk_limit": [resp([], LIMIT_FIELDS)],
        "suspend_d": [resp([], SUSP_FIELDS)],
    })
    rows, _ = bf.fetch_day(client, "20240102")
    assert len(rows[0]) == bf._BAR_FIELD_COUNT


def test_fetch_day_raises_on_empty():
    """daily 返回 0 行必须报错，不能静默入空。"""
    client = FakeClient({
        "daily": [resp([], DAILY_FIELDS)],
        "stk_limit": [resp([], LIMIT_FIELDS)],
        "suspend_d": [resp([], SUSP_FIELDS)],
    })
    with pytest.raises(RuntimeError, match="0 行"):
        bf.fetch_day(client, "20240102")


def test_fetch_day_raises_on_truncation():
    """返回恰好 5000 行（= 默认 limit）必须报错 —— 那是被截断的信号。"""
    rows = [daily_row(code=f"60{i:04d}.SH") for i in range(C.TUSHARE_DEFAULT_LIMIT)]
    client = FakeClient({
        "daily": [resp(rows, DAILY_FIELDS)],
        "stk_limit": [resp([], LIMIT_FIELDS)],
        "suspend_d": [resp([], SUSP_FIELDS)],
    })
    with pytest.raises(RuntimeError, match="截断"):
        bf.fetch_day(client, "20240102")


# ----------------------------------------------------------------------
# 阶段一：停牌与封板
# ----------------------------------------------------------------------


def test_fetch_day_suspended_zeroes_volume():
    """停牌日 vol/amount 必须归零，否则成交量均线被污染。"""
    client = FakeClient({
        "daily": [resp([daily_row(code="600000.SH")], DAILY_FIELDS)],
        "stk_limit": [resp([], LIMIT_FIELDS)],
        "suspend_d": [resp([["600000.SH", "20240102", None, "S"]], SUSP_FIELDS)],
    })
    rows, _ = bf.fetch_day(client, "20240102")
    row = rows[0]
    assert row[I_SUSPENDED] == 1, "is_suspended 应为 1"
    assert row[I_VOL] == 0.0 and row[I_AMOUNT] == 0.0


def test_fetch_day_limit_up_close_all_day():
    """一字涨停：close==low==limit_up → is_limit_up_close=1。"""
    client = FakeClient({
        "daily": [resp([daily_row(close=11.0, pre=10.0, high=11.0, low=11.0)],
                       DAILY_FIELDS)],
        "stk_limit": [resp([["20240102", "600000.SH", 11.0, 9.0]], LIMIT_FIELDS)],
        "suspend_d": [resp([], SUSP_FIELDS)],
    })
    rows, _ = bf.fetch_day(client, "20240102")
    row = rows[0]
    assert row[I_UP_CLOSE] == 1, "一字涨停应标记封死"


def test_fetch_day_limit_up_opened_intraday():
    """盘中打开过（low < limit_up）→ 不算封死，应可买入。"""
    client = FakeClient({
        "daily": [resp([daily_row(close=11.0, pre=10.0, high=11.0, low=10.2)],
                       DAILY_FIELDS)],
        "stk_limit": [resp([["20240102", "600000.SH", 11.0, 9.0]], LIMIT_FIELDS)],
        "suspend_d": [resp([], SUSP_FIELDS)],
    })
    rows, _ = bf.fetch_day(client, "20240102")
    row = rows[0]
    assert row[I_UP_CLOSE] == 0, "盘中打开过不该标记为封死"


def test_fetch_day_limit_down_close():
    client = FakeClient({
        "daily": [resp([daily_row(close=9.0, pre=10.0, high=9.0, low=9.0)],
                       DAILY_FIELDS)],
        "stk_limit": [resp([["20240102", "600000.SH", 11.0, 9.0]], LIMIT_FIELDS)],
        "suspend_d": [resp([], SUSP_FIELDS)],
    })
    rows, _ = bf.fetch_day(client, "20240102")
    row = rows[0]
    assert row[I_DOWN_CLOSE] == 1


def test_fetch_day_missing_limit_api_does_not_crash():
    """stk_limit 挂掉不该阻断入库（T6 前允许 limit 为空）。"""
    client = FakeClient({
        "daily": [resp([daily_row()], DAILY_FIELDS)],
        "stk_limit": [RuntimeError("boom")],
        "suspend_d": [resp([], SUSP_FIELDS)],
    })
    rows, _ = bf.fetch_day(client, "20240102")
    assert rows and rows[0][I_LIMIT_UP] is None


# ----------------------------------------------------------------------
# 阶段二：自算因子
# ----------------------------------------------------------------------


@pytest.fixture()
def conn_with_bars():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    schema.create_all(conn, verbose=False)
    yield conn
    conn.close()


def _insert_bars(conn, code: str, series: list[tuple]) -> None:
    """series: [(date, close, pre_close, pct_chg), ...]"""
    cols = ("ts_code, trade_date, open, high, low, close, pre_close, pct_chg, "
            "open_adj, high_adj, low_adj, close_adj, adj_factor, adj_source, "
            "vol, amount, limit_up, limit_down, "
            "is_suspended, is_limit_up_close, is_limit_down_close")
    n = len(cols.split(","))
    rows = [
        (code, d, c, c, c, c, pre, pct,
         None, None, None, None, None, "derived",
         100.0, 1000.0, None, None, 0, 0, 0)
        for d, c, pre, pct in series
    ]
    conn.executemany(f"INSERT INTO daily_bar ({cols}) VALUES ({','.join('?' * n)})", rows)
    conn.commit()


def test_stage_two_fills_adj(conn_with_bars):
    """阶段二：未除权序列，因子全 1，*_adj == 原始价。"""
    _insert_bars(conn_with_bars, "600000.SH", [
        ("20240102", 10.0, 10.0, 0.0),
        ("20240103", 10.2, 10.0, 2.0),
        ("20240104", 10.1, 10.2, -0.98),
    ])
    bf.run_stage_two(conn_with_bars, verbose=False)
    r = conn_with_bars.execute(
        "SELECT close, close_adj, adj_factor FROM daily_bar ORDER BY trade_date").fetchall()
    for row in r:
        assert row["adj_factor"] == pytest.approx(1.0)
        assert row["close_adj"] == pytest.approx(row["close"])


def test_stage_two_raises_factor_on_ex_rights(conn_with_bars):
    """除权日因子按 close_prev/pre_close 上调，复权价连续。"""
    _insert_bars(conn_with_bars, "600519.SH", [
        ("20240618", 1521.50, 1521.00, 0.03),
        ("20240619", 1492.00, 1490.62, 0.09),   # 除权，pre != 前收
    ])
    bf.run_stage_two(conn_with_bars, verbose=False)
    r = conn_with_bars.execute(
        "SELECT trade_date, close, close_adj, adj_factor FROM daily_bar "
        "ORDER BY trade_date").fetchall()
    f1 = 1521.50 / 1490.62
    assert r[0]["adj_factor"] == pytest.approx(1.0)
    assert r[1]["adj_factor"] == pytest.approx(f1)
    assert r[1]["close_adj"] == pytest.approx(1492.00 * f1)


def test_stage_two_flags_bad_pct_chg(conn_with_bars):
    """pct_chg 与复权收益对不上 → 记入 adj_failures，不静默通过。"""
    _insert_bars(conn_with_bars, "600000.SH", [
        ("20240102", 10.0, 10.0, 0.0),
        ("20240103", 10.2, 10.0, 99.0),      # 故意错的 pct_chg
    ])
    st = bf.run_stage_two(conn_with_bars, verbose=False)
    assert st.adj_failures, "对账失败必须被记录"


def test_stage_two_skips_empty(conn_with_bars):
    st = bf.run_stage_two(conn_with_bars, verbose=False)
    assert st.rows == 0


# ----------------------------------------------------------------------
# 断点续传
# ----------------------------------------------------------------------


def test_resume_skips_done_dates(conn_with_bars):
    """已标记 DONE 的日期不再拉取。"""
    bf.save_checkpoint(conn_with_bars, "day:20240102", "20240102", "DONE", 100)
    client = FakeClient({
        "trade_cal": [resp([
            ["SSE", "20240102", 1, ""], ["SSE", "20240103", 1, ""]], 
            ["exchange", "cal_date", "is_open", "pretrade_date"])],
        "daily": [resp([daily_row(date="20240103")], DAILY_FIELDS)],
        "stk_limit": [resp([], LIMIT_FIELDS)],
        "suspend_d": [resp([], SUSP_FIELDS)],
    })
    st = bf.run_stage_one(client, conn_with_bars, "20240102", "20240103", resume=True)
    assert st.dates_skipped == 1
    assert st.dates_done == 1


def test_stage_one_aborts_on_consecutive_failures(conn_with_bars):
    """连续 3 天失败且零成功 → 中止，不空转。"""
    days = [[["SSE", f"2024010{i+2}", 1, ""] for i in range(5)],
            ["exchange", "cal_date", "is_open", "pretrade_date"]]
    client = FakeClient({
        "trade_cal": [resp(*days)],
        "daily": [RuntimeError("boom")] * 5,
    })
    st = bf.run_stage_one(client, conn_with_bars, "20240102", "20240106", resume=False)
    assert len(st.failed_dates) == 3, "应在第 3 次失败后中止"
    assert st.dates_done == 0


def test_trading_dates_sorted_and_filtered():
    client = FakeClient({
        "trade_cal": [resp(
            [["SSE", "20240105", 1, ""], ["SSE", "20240102", 1, ""],
             ["SSE", "20240103", 0, ""], ["SSE", "20240104", 1, ""]],
            ["exchange", "cal_date", "is_open", "pretrade_date"])],
    })
    days = bf.trading_dates(client, "20240101", "20240105")
    assert days == ["20240102", "20240104", "20240105"], "只留交易日且升序"


# ----------------------------------------------------------------------
# 停牌补行（03 铁律 3）
# ----------------------------------------------------------------------


def test_suspended_stock_missing_from_daily_gets_row(conn_with_bars):
    """daily 里没有、但 suspend_d 列出的停牌股，必须补一行。

    实测背景：2024-01-02 的 suspend_d 有 17 只，其中 16 只在 daily 里完全缺失。
    不补行 → 该股从时间序列里消失，"连跌 N 日""停牌前收盘"全偏，且不报错。
    """
    # 先给这只票放一条历史，才有"前收"可用
    _insert_bars(conn_with_bars, "000046.SZ", [
        ("20231229", 8.50, 8.40, 1.19),
    ])
    rows, no_hist, _bj = bf.build_suspended_rows(conn_with_bars, "20240102", {"000046.SZ"})
    assert not no_hist
    assert len(rows) == 1
    row = rows[0]
    assert row[0] == "000046.SZ" and row[1] == "20240102"
    # OHLC 全部等于前收
    assert row[2] == row[3] == row[4] == row[5] == 8.50
    assert row[6] == 8.50, "pre_close 也应等于前收"
    assert row[7] == 0.0, "停牌日涨跌幅为 0"
    assert row[I_VOL] == 0.0 and row[I_AMOUNT] == 0.0
    assert row[I_SUSPENDED] == 1


def test_suspended_fill_skips_when_no_history(conn_with_bars):
    """库内无历史（新股首日即停牌）→ 补不了，返回代码让调用方告警，不静默。"""
    rows, no_hist, _bj = bf.build_suspended_rows(conn_with_bars, "20240102", {"688999.SH"})
    assert rows == []
    assert no_hist == ["688999.SH"]


def test_suspended_fill_does_not_duplicate(conn_with_bars):
    """当日已有该股行情时，不该再补一行。"""
    _insert_bars(conn_with_bars, "600000.SH", [("20240102", 10.0, 10.0, 0.0)])
    rows, _nh, _bj = bf.build_suspended_rows(conn_with_bars, "20240102", {"600000.SH"})
    assert rows == []


def test_suspended_fill_uses_latest_close_not_earliest(conn_with_bars):
    """前收必须取库内**最近**一条 close，不是最早一条。"""
    _insert_bars(conn_with_bars, "600000.SH", [
        ("20231201", 5.00, 5.00, 0.0),
        ("20231229", 12.34, 12.00, 2.8),
    ])
    rows, _nh, _bj = bf.build_suspended_rows(conn_with_bars, "20240102", {"600000.SH"})
    assert rows[0][5] == pytest.approx(12.34), "应取最近的 12.34 而非最初的 5.00"


# ----------------------------------------------------------------------
# suspend_type 的 S / R 区分（踩过的坑）
# ----------------------------------------------------------------------


def test_fetch_day_only_counts_type_S_as_suspended():
    """suspend_d 返回 S(停牌) 与 R(复牌) 两类，只有 S 算停牌。

    实测：300096.SZ 20240102 是 R（复牌补跌 −19.94%，有成交），
    第一版没看 type 把它标成停牌，导致"停牌日 vol 归零"把真实成交抹掉。
    """
    client = FakeClient({
        "daily": [resp([daily_row(code="300096.SZ", vol=27999.0, amt=15287.454),
                        daily_row(code="000046.SZ")], DAILY_FIELDS)],
        "stk_limit": [resp([], LIMIT_FIELDS)],
        "suspend_d": [resp([
            ["300096.SZ", "20240102", None, "R"],     # 复牌，不是停牌
            ["000046.SZ", "20240102", None, "S"],     # 真停牌
        ], SUSP_FIELDS)],
    })
    rows, suspended = bf.fetch_day(client, "20240102")
    assert suspended == {"000046.SZ"}, "只应把 S 类计入停牌"
    by_code = {r[0]: r for r in rows}
    # R 类的成交量必须保留
    assert by_code["300096.SZ"][I_VOL] == pytest.approx(27999.0)
    assert by_code["300096.SZ"][I_SUSPENDED] == 0


def test_suspended_type_lowercase_also_works():
    """type 小写 s 也认（接口大小写不保证）。"""
    client = FakeClient({
        "daily": [resp([daily_row()], DAILY_FIELDS)],
        "stk_limit": [resp([], LIMIT_FIELDS)],
        "suspend_d": [resp([["600000.SH", "20240102", None, "s"]], SUSP_FIELDS)],
    })
    _, suspended = bf.fetch_day(client, "20240102")
    assert suspended == {"600000.SH"}


# ----------------------------------------------------------------------
# 种子期
# ----------------------------------------------------------------------


def test_run_seed_pulls_days_before_start(conn_with_bars):
    """种子期只拉 start 之前的交易日，用于建立停牌股的前收基线。"""
    cal = [["SSE", f"202312{d:02d}", 1 if d < 29 else 0, ""] for d in range(20, 32)]
    client = FakeClient({
        "trade_cal": [resp(cal, ["exchange", "cal_date", "is_open", "pretrade_date"])],
        "daily": [resp([daily_row(date=f"202312{d:02d}")
                        for d in range(20, 32)], DAILY_FIELDS) for _ in range(20)],
    })
    n = bf.run_seed(client, conn_with_bars, "20240102", lookback=5)
    assert n > 0
    # 只拉了 start 之前的日期
    dates = {r[0] for r in conn_with_bars.execute(
        "SELECT DISTINCT trade_date FROM daily_bar")}
    assert all(d < "20240102" for d in dates)


def test_run_seed_skips_when_already_have(conn_with_bars):
    """库内已有更早数据时，种子期不重复拉。"""
    _insert_bars(conn_with_bars, "600000.SH", [("20231201", 10.0, 10.0, 0.0)])
    cal = [["SSE", "20231228", 1, ""]]
    client = FakeClient({
        "trade_cal": [resp(cal, ["exchange", "cal_date", "is_open", "pretrade_date"])],
    })
    n = bf.run_seed(client, conn_with_bars, "20240102", lookback=5)
    assert n == 0 or client.calls <= 1


def test_bj_suspended_skipped_without_noise(conn_with_bars):
    """北交所停牌股跳过补行，且**不进 no_hist 告警**。

    EXCLUDE_BSE=True，北交所本来就不在池内；而 daily 对 43x/83x/87x
    老代码覆盖残缺（单只拉也 0 行），永远补不上。
    若进告警，每天 15 条噪音会掩盖主板真问题。
    """
    rows, no_hist, bj = bf.build_suspended_rows(
        conn_with_bars, "20240102", {"831396.BJ", "835438.BJ", "600000.SH"})
    assert rows == [], "北交所不补；600000 库内无历史也不补"
    assert bj == 2, "两只北交所应被计数"
    assert no_hist == ["600000.SH"], "只报主板补不上的，不报北交所"


def test_bj_counted_even_when_others_succeed(conn_with_bars):
    """北交所在场时，主板能补的仍要补。"""
    _insert_bars(conn_with_bars, "600000.SH", [("20231229", 10.0, 10.0, 0.0)])
    rows, no_hist, bj = bf.build_suspended_rows(
        conn_with_bars, "20240102", {"831396.BJ", "600000.SH"})
    assert len(rows) == 1 and rows[0][0] == "600000.SH"
    assert bj == 1 and no_hist == []


def test_suspended_fill_never_uses_future_close(conn_with_bars):
    """**前视偏差回归**：补行只能取目标日**之前**的 close，绝不能取库里最新的那条。

    2026-11-17 深夜真实事故：补拉中间缺失的 20250319 时，库里已有到 20251231 的
    全量数据，旧查询没限定日期，15 只停牌股的 0319 行被填成了 2025-12-31 的收盘价。
    - 300280.SZ 填了 0.33（0318 实际 8.74，20251013 之后才跌到 0.33）
    - 000722.SZ 填了 11.80（0318 实际 10.80）

    后果不只是那一行错：还制造了 14 条假「因子下降」告警，并让这些票 0320 起的
    因子按假除权调整。若将来补更早年份，每一行都会被未来价污染，且不报错。
    """
    # 目标日之前：10.00；目标日之后（未来）：3.33
    _insert_bars(conn_with_bars, "600000.SH", [
        ("20250317", 10.00, 10.00, 0.0),
        ("20251231", 3.33, 3.33, 0.0),
    ])
    rows, no_hist, _bj = bf.build_suspended_rows(conn_with_bars, "20250319", {"600000.SH"})
    assert not no_hist
    assert rows[0][5] == pytest.approx(10.00), \
        f"补行必须用 0317 的 10.00，实际取了 {rows[0][5]}（= 未来的 3.33，前视偏差）"
    assert rows[0][6] == pytest.approx(10.00), "pre_close 同样必须等于前收"


def test_suspended_fill_ignores_rows_after_target_date(conn_with_bars):
    """目标日之后才上市的股票，补行时应判为「库内无历史」，不能拿未来价凑。"""
    _insert_bars(conn_with_bars, "688999.SH", [("20250601", 20.00, 20.00, 0.0)])
    rows, no_hist, _bj = bf.build_suspended_rows(conn_with_bars, "20250319", {"688999.SH"})
    assert rows == []
    assert no_hist == ["688999.SH"]
