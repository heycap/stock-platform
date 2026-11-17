"""M01 · 拉数通用工具（checkpoint / 交易日 / 单位换算）。

抽出来的原因：
    `daily_bar`、`moneyflow`、`daily_basic`、`index_bar` 四张表都要
    「按日期循环 + 断点续传 + 失败计数」。四个地方各写一份，改了一处忘另一处，
    就会出现"日线能续传、资金流不能"这种不对称 bug，且很难发现。

## checkpoint 的 task 命名约定

    种子期        seed:<trade_date>
    daily_bar     day:<trade_date>
    moneyflow     mf:<trade_date>
    daily_basic   db:<trade_date>
    index_bar     idx:<index_code>

前缀必须区分——共用一个 checkpoint 表，靠前缀隔离。
混用前缀会让 --resume 把 A 表的进度当成 B 表的，跳过没拉的数据。

## 单位约定（见 docs/02 §十六）

    价格        元 → 元
    vol         手 → 手（×VOL_SOURCE_UNIT/VOL_DB_UNIT = 1）
    amount      千元 → 元（×1000）
    市值/资金流  万元 → 元（×10000）

**存量表的单位口径必须统一**：`daily_bar.amount` 与 `moneyflow.*_amount`
最终都是元。混着来会让流动性门槛差 10⁴ 倍，且不报错。
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.constants import TUSHARE_MAX_LIMIT  # noqa: E402


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def fnum(v) -> float | None:
    """Tushare 空值可能是 None / '' / 'None'，统一转 None。"""
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def save_checkpoint(conn, task: str, cursor: str, status: str,
                    rows: int = 0, error: str | None = None) -> None:
    """写断点。`rows_written` 是**累加**而非覆盖，中断重跑能看出真实进度。"""
    conn.execute(
        """INSERT INTO checkpoint(task, cursor, status, rows_written, error, updated_at)
           VALUES (?,?,?,?,?,?)
           ON CONFLICT(task) DO UPDATE SET
             cursor=excluded.cursor, status=excluded.status,
             rows_written=checkpoint.rows_written + excluded.rows_written,
             error=excluded.error, updated_at=excluded.updated_at""",
        (task, cursor, status, rows, error, now_str()),
    )
    conn.commit()


def done_cursors(conn, prefix: str) -> set[str]:
    """已完成任务的 **cursor** 集合（即日期或代码，不带前缀）。

    返回 cursor 而非 task 名，是因为调用方判断的是"这个日期/代码做过了吗"，
    而不是"这个任务名存在吗"。prefix 必须带冒号，如 `mf:`。

    ⚠️ 早期 backfill 里有同名函数返回 **task 名**（`day:20240102`），
    两处语义不同极易误用 —— 2026-11-17 统一成 cursor 语义。
    若需要 task 名，用 `done_task_names()`。
    """
    return {r[0] for r in conn.execute(
        "SELECT cursor FROM checkpoint WHERE status='DONE' AND task LIKE ?",
        (f"{prefix}%",))}


def done_task_names(conn, prefix: str) -> set[str]:
    """已完成任务的**完整 task 名**集合（如 `day:20240102`）。"""
    return {r[0] for r in conn.execute(
        "SELECT task FROM checkpoint WHERE status='DONE' AND task LIKE ?",
        (f"{prefix}%",))}


def trading_dates(client, start: str, end: str) -> list[str]:
    """区间内交易日（升序）。"""
    resp = client.call("trade_cal", {
        "exchange": "SSE", "start_date": start, "end_date": end,
        "limit": TUSHARE_MAX_LIMIT})
    days = [r["cal_date"] for r in client.to_records(resp) if str(r["is_open"]) == "1"]
    return sorted(days)


def has_rows(resp: dict) -> bool:
    """判断响应是否"有数据"。

    ⚠️ **不能只看 `code == 0`**（2026-11-17 踩坑）：
        `daily_basic` 在限流时返回过 `{code: 0, data: {items: []}}` ——
        成功码 + 空数据。若只判 code，会把 0 行当成"当天无数据"静默跳过，
        结果整天缺失且不报错。
    """
    return bool((resp.get("data") or {}).get("items"))
