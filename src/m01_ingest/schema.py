"""M01 · 建表 DDL（SQLite）。

设计原则（对应 docs/03-数据契约.md）：
    - 字段只增不改不删。改语义 = 新字段 + 迁移脚本 + 版本号表。
    - 金额入库即元（2026-11-16 定案），不在查询时再换算。
    - 日期统一 YYYYMMDD 字符串，不用 DATE 类型（SQLite 日期函数弱，字符串比较更快更稳）。
    - 主键必带 trade_date，便于按日切片与断点续传。

本文件只建 M01 负责的表。M02 的财务表、M04+ 的因子/信号表各自建，避免一个文件变成巨石。

跑法：
    python -m src.m01_ingest.schema            # 建表（幂等，已存在则跳过）
    python -m src.m01_ingest.schema --check     # 只检查，不建
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# ---------------------------------------------------------------
# 建表语句
# ---------------------------------------------------------------

# 1) 证券主数据
DDL_STOCK_BASIC = """
CREATE TABLE IF NOT EXISTS stock_basic (
    ts_code        TEXT PRIMARY KEY,
    name           TEXT NOT NULL,
    industry       TEXT,
    market         TEXT NOT NULL,       -- 主板 / 创业板 / 科创板 / 北交所
    board          TEXT,                -- MAIN / GEM / STAR / BSE / ST（对应 constants.BOARD_*）
    list_date      TEXT NOT NULL,       -- YYYYMMDD
    delist_date    TEXT,                -- YYYYMMDD，在市为 NULL
    is_st          INTEGER NOT NULL DEFAULT 0,
    st_update_date TEXT,
    updated_at     TEXT NOT NULL
);
"""
# is_st 只是"当前状态"的快照，回测必须查 st_period 时点表 —— 见 03 §三注

DDL_STOCK_BASIC_IDX = [
    "CREATE INDEX IF NOT EXISTS idx_basic_market ON stock_basic(market);",
    "CREATE INDEX IF NOT EXISTS idx_basic_delist ON stock_basic(delist_date);",
]

# 2) ST 时点表（回测唯一合法的 ST 判定来源）
DDL_ST_PERIOD = """
CREATE TABLE IF NOT EXISTS st_period (
    ts_code    TEXT NOT NULL,
    start_date TEXT NOT NULL,           -- 戴帽生效日 YYYYMMDD
    end_date   TEXT,                    -- 摘帽日；NULL = 至今仍 ST
    st_type    TEXT,                    -- ST（其他风险警示）/ *ST（退市风险警示）
    reason     TEXT,
    source     TEXT NOT NULL,           -- namechange / limit_price（ST_SOURCE 的值）
    PRIMARY KEY (ts_code, start_date)
);
"""
DDL_ST_PERIOD_IDX = [
    "CREATE INDEX IF NOT EXISTS idx_st_code_date ON st_period(ts_code, start_date);",
]

# 3) 交易日历
DDL_TRADE_CAL = """
CREATE TABLE IF NOT EXISTS trade_cal (
    cal_date      TEXT PRIMARY KEY,     -- YYYYMMDD
    is_open       INTEGER NOT NULL,     -- 1 交易 / 0 休市
    pretrade_date TEXT
);
"""

# 4) 日线（后复权 + 制度状态）
DDL_DAILY_BAR = """
CREATE TABLE IF NOT EXISTS daily_bar (
    ts_code            TEXT NOT NULL,
    trade_date         TEXT NOT NULL,   -- YYYYMMDD
    open               REAL,            -- 原始价（未复权）
    high               REAL,
    low                REAL,
    close              REAL,
    pre_close          REAL,
    pct_chg            REAL,            -- 当日涨跌幅（%，数据源原始值）
                                        -- ⚠️ 必须存源头的、不能用 close/pre_close 自己算：
                                        -- 它是复权因子对账的**唯一外部真值**。
                                        -- 自己算的话，递推写反时两边一起反，校验永远通过。
    open_adj           REAL,            -- 后复权价，因子只用这四列
    high_adj           REAL,
    low_adj            REAL,
    close_adj          REAL,
    adj_factor         REAL,
    adj_source         TEXT NOT NULL DEFAULT 'derived',
                                        -- derived=自算（唯一主口径）/ vendor=数据源给的，仅校验
    vol                REAL,            -- 成交量（手）
    amount             REAL,            -- 成交额（元，M01 已由千元 ×1000）
    limit_up           REAL,            -- 涨停价（原始价口径）
    limit_down         REAL,
    is_suspended       INTEGER NOT NULL DEFAULT 0,
    is_limit_up_close  INTEGER NOT NULL DEFAULT 0,
    is_limit_down_close INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (ts_code, trade_date)
);
"""
DDL_DAILY_BAR_IDX = [
    "CREATE INDEX IF NOT EXISTS idx_bar_date ON daily_bar(trade_date);",
    "CREATE INDEX IF NOT EXISTS idx_bar_code ON daily_bar(ts_code, trade_date);",
]

# 5) 每日指标
DDL_DAILY_BASIC = """
CREATE TABLE IF NOT EXISTS daily_basic (
    ts_code         TEXT NOT NULL,
    trade_date      TEXT NOT NULL,
    turnover_rate   REAL,               -- %
    turnover_rate_f REAL,
    volume_ratio    REAL,
    pe_ttm          REAL,               -- ⚠️ 历史不可用于回测（用当前财报算的），见 M02 §2.1
    pb              REAL,               -- 同上
    ps_ttm          REAL,
    dv_ttm          REAL,
    total_mv        REAL,               -- 元
    circ_mv         REAL,               -- 元
    PRIMARY KEY (ts_code, trade_date)
);
"""
DDL_DAILY_BASIC_IDX = [
    "CREATE INDEX IF NOT EXISTS idx_basic_date ON daily_basic(trade_date);",
]

# 6) 资金流（大单口径：lg 20–100万 / elg ≥100万，见 constants）
DDL_MONEYFLOW = """
CREATE TABLE IF NOT EXISTS moneyflow (
    ts_code        TEXT NOT NULL,
    trade_date     TEXT NOT NULL,
    buy_sm_amount  REAL,                -- 小单买入额（元）
    sell_sm_amount REAL,
    buy_md_amount  REAL,                -- 中单（5–20万）
    sell_md_amount REAL,
    buy_lg_amount  REAL,                -- 大单（20–100万）
    sell_lg_amount REAL,
    buy_elg_amount REAL,                -- 特大单（≥100万）
    sell_elg_amount REAL,
    net_lg_amount  REAL,                -- 大单净额 = buy_lg - sell_lg
    net_mf_amount  REAL,                -- 全单净流入
    source         TEXT NOT NULL DEFAULT 'tushare_moneyflow',
    PRIMARY KEY (ts_code, trade_date)
);
"""
DDL_MONEYFLOW_IDX = [
    "CREATE INDEX IF NOT EXISTS idx_mf_date ON moneyflow(trade_date);",
]

# 7) 融资融券
DDL_MARGIN = """
CREATE TABLE IF NOT EXISTS margin (
    ts_code    TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    rzye       REAL,                    -- 融资余额（元）
    rzmre      REAL,                    -- 融资买入额
    rqyl       REAL,                    -- 融券余量
    PRIMARY KEY (ts_code, trade_date)
);
"""

# 8) 指数日线
DDL_INDEX_BAR = """
CREATE TABLE IF NOT EXISTS index_bar (
    index_code TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    open       REAL,
    high       REAL,
    low        REAL,
    close      REAL,
    vol        REAL,
    amount     REAL,                    -- 元
    PRIMARY KEY (index_code, trade_date)
);
"""

# 9) 市场宽度（状态机输入）
DDL_MARKET_BREADTH = """
CREATE TABLE IF NOT EXISTS market_breadth (
    trade_date    TEXT PRIMARY KEY,
    amount_total  REAL,                 -- 全市场成交额（元）
    amount_ma20   REAL,
    up_count      INTEGER,
    down_count    INTEGER,
    limit_up_count INTEGER,
    limit_down_count INTEGER,
    above_ma20_ratio REAL               -- 站上 MA20 的股票占比
);
"""

# 10) 股票池快照（月末快照，期内固定 —— 防"今天入池、昨天不在"的前视）
DDL_POOL_SNAPSHOT = """
CREATE TABLE IF NOT EXISTS pool_snapshot (
    snapshot_date TEXT NOT NULL,        -- 快照对应的月末交易日 YYYYMMDD
    ts_code       TEXT NOT NULL,
    reason        TEXT,                 -- 入池理由（便于复盘）
    PRIMARY KEY (snapshot_date, ts_code)
);
"""

# 11) 断点续传（M01 全量拉数必须，否则失败一次从头来）
DDL_CHECKPOINT = """
CREATE TABLE IF NOT EXISTS checkpoint (
    task        TEXT NOT NULL,          -- 如 'daily_bar:600519.SH'
    cursor      TEXT,                   -- 已完成的最后位置（日期或代码）
    status      TEXT NOT NULL,          -- PENDING / RUNNING / DONE / FAILED
    rows_written INTEGER NOT NULL DEFAULT 0,
    error       TEXT,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (task)
);
"""

# 12) schema 版本（字段只增不改的执法依据）
DDL_SCHEMA_VERSION = """
CREATE TABLE IF NOT EXISTS schema_version (
    version    INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL,
    note       TEXT
);
"""


# (表名, [DDL...]) —— 顺序即依赖顺序
TABLES: list[tuple[str, list[str]]] = [
    ("stock_basic", [DDL_STOCK_BASIC, *DDL_STOCK_BASIC_IDX]),
    ("st_period", [DDL_ST_PERIOD, *DDL_ST_PERIOD_IDX]),
    ("trade_cal", [DDL_TRADE_CAL]),
    ("daily_bar", [DDL_DAILY_BAR, *DDL_DAILY_BAR_IDX]),
    ("daily_basic", [DDL_DAILY_BASIC, *DDL_DAILY_BASIC_IDX]),
    ("moneyflow", [DDL_MONEYFLOW, *DDL_MONEYFLOW_IDX]),
    ("margin", [DDL_MARGIN]),
    ("index_bar", [DDL_INDEX_BAR]),
    ("market_breadth", [DDL_MARKET_BREADTH]),
    ("pool_snapshot", [DDL_POOL_SNAPSHOT]),
    ("checkpoint", [DDL_CHECKPOINT]),
    ("schema_version", [DDL_SCHEMA_VERSION]),
]

SCHEMA_VERSION = 4

# 迁移：(版本号, 说明, [SQL...])。按版本升序执行，已执行过的跳过。
#
# 为什么需要迁移而不是改 CREATE TABLE：
#   `CREATE TABLE IF NOT EXISTS` 对**已存在**的表完全不动，改了 DDL 也不会生效。
#   所以加字段必须显式 ALTER，否则新库是新的、老库还是老样子，
#   两边行为不一致且不报错——最难查的那种。
#
# 字段只增不改不删（03 §十三 第 2 条）：ALTER 只能 ADD COLUMN，不许 DROP/RENAME。
MIGRATIONS: list[tuple[int, str, list[str]]] = [
    (
        2,
        "daily_bar 加 adj_source：复权因子改自算，需区分 derived / vendor",
        ["ALTER TABLE daily_bar ADD COLUMN adj_source TEXT NOT NULL DEFAULT 'derived'"],
    ),
    (
        3,
        "daily_bar 加 pct_chg：复权因子对账的外部真值，必须存源头的",
        ["ALTER TABLE daily_bar ADD COLUMN pct_chg REAL"],
    ),
    (
        4,
        "daily_bar 加 limit_source：涨跌停价区分 stk_limit 直供 / derived 自算，"
        "否则自算填补的行会把自己的值当基准，对账永远 100%",
        [
            "ALTER TABLE daily_bar ADD COLUMN limit_source TEXT NOT NULL DEFAULT 'stk_limit'",
            # 种子期从来没拉过 stk_limit，这些行一定是自算的
            "UPDATE daily_bar SET limit_source='derived' WHERE trade_date < '20240102'",
        ],
    ),
]


def _columns(conn, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def migrate(conn, verbose: bool = True) -> list[str]:
    """执行未应用的迁移。幂等：已存在的列会被跳过。

    先查列是否存在再加，而不是靠版本号——因为版本号表可能被手工改动过，
    列的存在性才是事实。这样重复执行也安全。
    """
    applied: list[str] = []
    for version, note, stmts in MIGRATIONS:
        for sql in stmts:
            # 从 ALTER TABLE x ADD COLUMN y ... 里抠出表名与列名，做存在性检查
            parts = sql.split()
            if len(parts) >= 6 and parts[0].upper() == "ALTER" and parts[3].upper() == "ADD":
                table, col = parts[2], parts[5]
                if col in _columns(conn, table):
                    continue
            conn.execute(sql)
            applied.append(f"v{version}: {note}")
    if applied:
        conn.execute(
            "INSERT OR REPLACE INTO schema_version(version, applied_at, note) VALUES (?,?,?)",
            (SCHEMA_VERSION, _now(), "；".join(applied)))
    conn.commit()
    if verbose and applied:
        print(f"迁移完成 {len(applied)} 项：")
        for a in applied:
            print(f"  + {a}")
    return applied


def table_names() -> list[str]:
    return [t for t, _ in TABLES]


def create_all(conn, verbose: bool = True) -> list[str]:
    """建全部表。幂等：已存在则跳过。返回新建的表名列表。"""
    existing = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    created: list[str] = []
    for name, stmts in TABLES:
        for sql in stmts:
            conn.execute(sql)
        if name not in existing:
            created.append(name)
    conn.execute(
        "INSERT OR IGNORE INTO schema_version(version, applied_at, note) VALUES (?,?,?)",
        (1, _now(), "M01 初始建表"),
    )
    conn.commit()
    # 建表后立刻跑迁移，保证"新建库"与"老库升级"最终结构一致
    migrate(conn, verbose=verbose)
    if verbose:
        print(f"建表完成：新建 {len(created)} 张，已存在 {len(TABLES) - len(created)} 张")
        for n in created:
            print(f"  + {n}")
    return created


def check_all(conn) -> tuple[list[str], list[str]]:
    """只检查不建。返回 (已存在, 缺失)。"""
    existing = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    want = table_names()
    return [t for t in want if t in existing], [t for t in want if t not in existing]


def _now() -> str:
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="M01 建表")
    ap.add_argument("--check", action="store_true", help="只检查，不建表")
    ap.add_argument("--db", default=None, help="指定数据库路径（默认用 settings）")
    args = ap.parse_args(argv)

    from config.settings import load_settings
    from src.common.db import get_conn

    if args.db:
        conn = get_conn(Path(args.db))
        db_desc = args.db
    else:
        settings = load_settings()
        settings.ensure_dirs()
        conn = get_conn()
        db_desc = str(settings.db_path)

    print(f"数据库：{db_desc}")

    if args.check:
        have, miss = check_all(conn)
        print(f"已存在 {len(have)}/{len(table_names())} 张表")
        if miss:
            print(f"缺失：{', '.join(miss)}")
            return 1
        print("全部就绪")
        return 0

    create_all(conn)
    print(f"schema_version = {SCHEMA_VERSION}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
