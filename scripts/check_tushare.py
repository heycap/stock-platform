#!/usr/bin/env python
"""T11 · Tushare 数据源能力验证（M01 开工前的第一道闸门）。

跑法：
    python scripts/check_tushare.py --write        # 全跑（约 5 分钟，有节流）
    python scripts/check_tushare.py --only delisted   # 只跑一项，快速排查
    python scripts/check_tushare.py --throttle 65     # 调整同接口最小间隔（秒）

为什么单独一个脚本、而不是等 M01：
    M01 要拉 8–10 年、约 800 万行。如果退市股拿不到，
    这 800 万行拉完才发现有偏差，比不拉更糟。

四项验证（对应 docs/TODO.md T11）：
    1. 积分档位       决定"能拉多快、能开哪些接口"
    2. 退市股可得性   stock_basic(list_status='D')  —— 拿不到则回测作废
    3. namechange 权限                            —— 拿不到则 ST 判定降级
    4. 返回是否截断   单次 daily 行数 vs 当日应交易股票数

⚠️ 关于"频率超限"（v2 新增，血泪教训）：
    v1 版本一次性连调 stock_basic 三次，直接触发"1次/分钟"限流，
    四项验证全部报错，最后输出"M01 不得开工"——**这是假警报**。
    能力问题（没权限）和节奏问题（调太快）必须分开：
      · 没权限 → 换数据源或降级方案
      · 频率超限 → 等一会儿再试，不要改架构
    现在同接口强制间隔 ≥ --throttle 秒，且限流会归类为 RATE_LIMIT + 自动重试一次。

退出码：0 = 全部通过；1 = 有真实 FAIL；2 = 前置不满足（无 token / 无 tushare）；
       3 = 验证未完成（被限流或权限挡住，结论未知，不等于失败）
"""

from __future__ import annotations

import argparse
import re
import sys
import time
import traceback
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from config.settings import get_env, mask_token  # noqa: E402

PASS, WARN, FAIL, SKIP, BLOCK = "PASS", "WARN", "FAIL", "SKIP", "BLOCK"

# 同接口两次调用之间至少隔这么久。免费档 stock_basic 限 1 次/分钟，
# 62 秒留 2 秒余量；有 2000 积分可降到 5 秒。
DEFAULT_THROTTLE = 62

# A 股 2016 年至今退市约 200+ 家；低于这个数说明历史回溯不足
MIN_PLAUSIBLE_DELISTED = 50


@dataclass
class Item:
    """一项验证的结果。"""

    key: str
    title: str
    status: str = SKIP
    detail: str = ""
    numbers: dict[str, object] = field(default_factory=dict)


# ----------------------------------------------------------------------
# 限流器
# ----------------------------------------------------------------------

_last_call_at: dict[str, float] = {}
_rate_limit_hint: str | None = None


def wait_turn(api: str, throttle: int) -> None:
    """确保同一接口两次调用间隔 ≥ throttle 秒。"""
    last = _last_call_at.get(api)
    if last is None:
        return
    gap = time.time() - last
    if gap < throttle:
        wait = throttle - gap
        print(f"    … 节流：{api} 距上次调用 {gap:.0f}s，等 {wait:.0f}s")
        time.sleep(wait)


def call_api(pro, api: str, throttle: int, **kwargs):
    """调接口 + 节流 + 限流自动重试一次。

    限流是节奏问题，不是能力问题——所以重试，而不是直接判 FAIL。
    """
    global _rate_limit_hint

    def _once():
        wait_turn(api, throttle)
        try:
            return getattr(pro, api)(**kwargs)
        finally:
            _last_call_at[api] = time.time()

    try:
        return _once()
    except Exception as exc:  # noqa: BLE001
        kind = classify_error(exc)
        if kind != "RATE_LIMIT":
            raise
        hint = extract_limit_hint(str(exc))
        if hint:
            _rate_limit_hint = hint
        print(f"    … 触发限流（{hint or '未知频次'}），等 {throttle}s 后重试一次")
        time.sleep(throttle)
        return _once()


def extract_limit_hint(text: str) -> str | None:
    """从"频率超限(1次/分钟)"里抠出频次，用于判断积分档位与拉数耗时。"""
    m = re.search(r"(\d+)\s*次\s*/\s*分钟", text)
    if m:
        return f"{m.group(1)} 次/分钟"
    m = re.search(r"(\d+)\s*次\s*/\s*(小时|天)", text)
    if m:
        return f"{m.group(1)} 次/{m.group(2)}"
    return None


def classify_error(exc: BaseException) -> str:
    """把 tushare 的报错归类。

    顺序有讲究，每一步都是踩过的坑：
      1. RATE_LIMIT 先判 —— 否则"频率超限"里含"积分"字样会被当成没权限，
         于是得出"要换数据源"的错误结论（v1 版本就这么错过）
      2. TOKEN 次之 —— "您的token不对"既不含权限也不含网络，落到 OTHER 会提示"检查网络"
      3. 然后才是 PERMISSION / NETWORK
    """
    text = f"{type(exc).__name__}: {exc}"
    low = text.lower()

    rate_words = ("频率超限", "每分钟", "次数超", "超过访问频次", "rate limit", "too many requests")
    token_words = ("token", "令牌", "密钥", "凭证", "credential")
    perm_words = ("权限", "permission", "not authorized", "没有访问", "无权")
    net_words = ("timeout", "timed out", "connection", "网络", "proxy", "ssl", "max retries")

    if any(w in low for w in rate_words):
        return "RATE_LIMIT"
    if any(w in low for w in token_words):
        return "TOKEN"
    # "积分不足"算权限问题，但"积分"单独出现要小心——已由 RATE_LIMIT 先拦
    if any(w in low for w in perm_words) or "积分不足" in low:
        return "PERMISSION"
    if any(w in low for w in net_words):
        return "NETWORK"
    return "OTHER"


# ----------------------------------------------------------------------
# 判定（纯函数，可测）
# ----------------------------------------------------------------------


def judge_delisted(count: int, listed_count: int) -> tuple[str, str]:
    """退市股可得性。这是四项里唯一会让整个回测作废的一条。"""
    if count <= 0:
        return FAIL, "退市股数为 0 → 幸存者偏差无法消除，回测结论不可信，必须换数据源"
    ratio = count / listed_count if listed_count else 0
    if count <= MIN_PLAUSIBLE_DELISTED:
        return WARN, (
            f"退市股仅 {count} 只（占在市 {ratio:.2%}），明显偏少——"
            f"A 股 2016 年至今退市约 200+ 家，低于 {MIN_PLAUSIBLE_DELISTED} 只说明历史回溯不足"
        )
    return PASS, f"退市股 {count} 只（占在市 {ratio:.1%}），数量合理"


def judge_truncation(returned: int, expected: int, cap_hint: int = 6000) -> tuple[str, str]:
    """单次返回是否被截断。

    判据不是"行数等于上限"，而是"返回值与应交易数差太多"——
    接口上限会变，盯死 6000 会误判。
    """
    if expected <= 0:
        return SKIP, "无法估算应交易日股票数，跳过"
    if returned >= cap_hint:
        return WARN, f"返回 {returned} 行已达常见上限 {cap_hint}，疑似截断 → 需分批"
    missing = expected - returned
    if missing <= max(50, expected * 0.02):
        return PASS, f"返回 {returned} 行 / 应交易约 {expected} 只，无截断迹象"
    return WARN, (
        f"返回 {returned} 行，比应交易约 {expected} 只少 {missing} 行 → "
        "可能截断，也可能当日有停牌/退市，需按交易日抽样复核"
    )


def judge_integral(points: int | None, limit_hint: str | None) -> tuple[str, str]:
    """积分档位。它决定两件事：能开哪些接口、M01 要拉多久。

    tushare 大致档位（公开积分表）：
      <200   → 基础接口，单接口 1 次/分钟
      ≥2000  → 财务/公告/namechange 等，单接口 200 次/分钟
    """
    if points is None:
        if limit_hint:
            return WARN, (
                f"读不到积分，但从限流信息看单接口约 {limit_hint} → 大概率是低积分档。"
                "低档下 M01 拉 10 年全市场要几十小时，且 namechange/财务可能没权限"
            )
        return WARN, "读不到积分，且没有限流信息可用于反推档位"

    if points >= 2000:
        return PASS, f"积分 {points}，满足本项目全部接口需求（财务/公告/namechange）"
    if points >= 120:
        return WARN, (
            f"积分 {points}，低于 2000。可用基础行情，但 namechange/财务/公告可能无权限；"
            "且单接口频次很低，M01 全量拉取预计数十小时"
        )
    return FAIL, f"积分 {points}，过低，基础接口都会频繁限流"


def judge_feasibility_hours(limit_hint: str | None, n_stocks: int = 3200, n_days: int = 2450):
    """按限流频次粗估 M01 全量拉取耗时，用来回答"这个 token 够不够用"。"""
    if not limit_hint:
        return None
    m = re.match(r"(\d+)\s*次/分钟", limit_hint)
    if not m:
        return None
    per_min = max(1, int(m.group(1)))
    by_stock = n_stocks / per_min / 60      # 按股票拉：每只 1 次
    by_day = n_days / per_min / 60          # 按日拉：每日 1 次
    return {"by_stock_h": by_stock, "by_day_h": by_day, "per_min": per_min}


# ----------------------------------------------------------------------
# 各项验证
# ----------------------------------------------------------------------


def check_integral(pro, throttle: int) -> Item:
    item = Item("integral", "积分档位（决定可用接口与拉数速度）")
    points: int | None = None
    try:
        df = call_api(pro, "user", throttle, token=get_env("TUSHARE_TOKEN") or "")
        if df is not None and len(df):
            row = df.iloc[0].to_dict()
            raw = row.get("points") or row.get("积分")
            points = int(raw) if str(raw).isdigit() else None
    except Exception as exc:  # noqa: BLE001
        item.numbers["error"] = classify_error(exc)

    status, detail = judge_integral(points, _rate_limit_hint)
    if points is not None:
        item.numbers["points"] = points
    item.status, item.detail = status, detail

    est = judge_feasibility_hours(_rate_limit_hint)
    if est:
        item.numbers.update(est)
        item.detail += (
            f"\n        按 {est['per_min']} 次/分钟估算 M01 全量拉取："
            f"按日拉约 {est['by_day_h']:.0f} 小时，按股票拉约 {est['by_stock_h']:.0f} 小时"
        )
    return item


def check_delisted(pro, throttle: int, listed_cache: dict) -> Item:
    item = Item("delisted", "退市股可得性 (stock_basic list_status='D')")
    try:
        df_d = call_api(pro, "stock_basic", throttle,
                        exchange="", list_status="D",
                        fields="ts_code,name,list_date,delist_date")
        n_d = 0 if df_d is None else len(df_d)

        # L 状态复用缓存，避免对本就限流的接口多调一次
        if "listed" in listed_cache:
            n_l = listed_cache["listed"]
        else:
            df_l = call_api(pro, "stock_basic", throttle,
                            exchange="", list_status="L", fields="ts_code,list_date")
            n_l = 0 if df_l is None else len(df_l)
            listed_cache["listed"] = n_l
            listed_cache["df_l"] = df_l

        item.numbers = {"delisted": n_d, "listed": n_l}
        item.status, item.detail = judge_delisted(n_d, n_l)
        if n_d:
            sample = df_d.head(3).to_dict("records")
            item.detail += "；样例：" + "; ".join(
                f"{r.get('ts_code')} {r.get('name')} 退市 {r.get('delist_date')}" for r in sample
            )
    except Exception as exc:  # noqa: BLE001
        kind = classify_error(exc)
        item.status = BLOCK if kind == "RATE_LIMIT" else FAIL
        item.detail = f"[{kind}] {exc}"
        item.numbers["error"] = kind
    return item


def check_namechange(pro, throttle: int) -> Item:
    """只探一只票：限流环境下每多调一次就多等一分钟，探一只足够判断权限。"""
    item = Item("namechange", "ST 历史来源 (namechange 接口权限)")
    code = "000001.SZ"  # 深发展 → 平安银行，必然有改名记录
    try:
        df = call_api(pro, "namechange", throttle, ts_code=code,
                      fields="ts_code,name,start_date,end_date,change_reason")
        n = 0 if df is None else len(df)
        item.numbers = {"probe": code, "rows": n}
        if n:
            item.status = PASS
            item.detail = f"{code} 返回 {n} 条改名记录，接口可用"
            first = df.iloc[0].to_dict()
            item.detail += f"（样例：{first.get('start_date')} 改为 {first.get('name')}）"
        else:
            item.status = WARN
            item.detail = f"{code} 返回 0 条——接口能调但无数据，可能在网页端需单独开通"
    except Exception as exc:  # noqa: BLE001
        kind = classify_error(exc)
        # 限流 → 结论未知；权限 → 真的没有
        item.status = BLOCK if kind == "RATE_LIMIT" else (FAIL if kind == "PERMISSION" else WARN)
        item.detail = f"[{kind}] {exc}"
        item.numbers["error"] = kind
    return item


def check_truncation(pro, throttle: int, trade_date: str, listed_cache: dict) -> Item:
    item = Item("truncate", f"单次返回是否截断 (daily {trade_date})")
    try:
        df = call_api(pro, "daily", throttle, trade_date=trade_date)
        returned = 0 if df is None else len(df)

        if "df_l" in listed_cache:
            df_l = listed_cache["df_l"]
        else:
            df_l = call_api(pro, "stock_basic", throttle,
                            exchange="", list_status="L", fields="ts_code,list_date")
            listed_cache["df_l"] = df_l
        expected = 0
        if df_l is not None and len(df_l):
            expected = int((df_l["list_date"] <= trade_date).sum())

        item.numbers = {"returned": returned, "expected": expected}
        if returned == 0:
            item.status = WARN
            item.detail = (
                f"{trade_date} 返回 0 行——该日可能未收盘或非交易日。"
                "用 --trade-date YYYYMMDD 指定一个确定已收盘的交易日重跑"
            )
        else:
            item.status, item.detail = judge_truncation(returned, expected)
    except Exception as exc:  # noqa: BLE001
        kind = classify_error(exc)
        item.status = BLOCK if kind == "RATE_LIMIT" else FAIL
        item.detail = f"[{kind}] {exc}"
        item.numbers["error"] = kind
    return item


def resolve_trade_date(pro, throttle: int, override: str | None) -> str:
    """取一个**大概已收盘**的交易日，不调用 trade_cal。

    为什么不用 trade_cal：实测这个 token 的 trade_cal 限额是 **1 次/小时**，
    为了拿一个日期等一小时不值得（而且额度要留给每日流水线）。
    改用工作日推算 + 调用方覆盖：

      · 15:30 之后 → 今天（若是工作日）
      · 否则 → 最近一个工作日

    节假日会被算成交易日，此时 daily 返回 0 行，脚本会明确提示
    「该日可能非交易日，用 --trade-date 指定」，不会误判成数据异常。
    """
    if override:
        return override

    now = datetime.now()
    day = now.date()
    if now.time() < datetime.strptime("15:30", "%H:%M").time():
        day -= timedelta(days=1)
    while day.weekday() >= 5:          # 5=周六 6=周日
        day -= timedelta(days=1)
    return day.strftime("%Y%m%d")


# ----------------------------------------------------------------------
# 输出
# ----------------------------------------------------------------------


def render_console(items: list[Item], token_ok: bool) -> str:
    lines = [
        "=" * 78,
        "T11 · Tushare 数据源能力验证",
        "=" * 78,
        f"凭证：{mask_token(get_env('TUSHARE_TOKEN')) if token_ok else '未配置'}",
        "-" * 78,
    ]
    for it in items:
        lines.append(f"[{it.status:5s}] {it.title}")
        if it.detail:
            for ln in it.detail.split("\n"):
                lines.append(f"         {ln.strip()}")
    lines.append("-" * 78)

    if not items:
        # 空列表曾导致"三项全过"的假阳性——零项验证不可能"全过"
        lines.append("结论：⏸ 未执行任何验证（缺少凭证或连接失败），不代表通过")
        lines.append("=" * 78)
        return "\n".join(lines)

    fails = [i for i in items if i.status == FAIL]
    blocks = [i for i in items if i.status == BLOCK]
    warns = [i for i in items if i.status == WARN]

    if fails:
        lines.append(f"结论：❌ {len(fails)} 项 FAIL —— 见下方处置建议，不要先拉数")
    elif blocks:
        lines.append(
            f"结论：⏸ 有 {len(blocks)} 项被限流/权限挡住，**结论未知**（不等于失败）。"
            "等几分钟重跑，或用 --only 逐项跑"
        )
    elif warns:
        lines.append(f"结论：⚠️ 无 FAIL，{len(warns)} 项 WARN —— 可开工，报告里要标注")
    else:
        lines.append("结论：✅ 四项全过 —— M01 可以开工拉数")
    lines.append("=" * 78)
    return "\n".join(lines)


CONN_ADVICE = {
    "RATE_LIMIT": "接口限流。等 1 分钟再跑即可——**这是节奏问题，不是能力问题**，不要因此改架构。",
    "TOKEN": "token 无效或没复制全。去 https://tushare.pro/ 个人中心重新复制（通常 40 位），"
             "整段粘进 .env 的 TUSHARE_TOKEN= 后面，不带空格和引号。",
    "PERMISSION": "token 有效但没这个接口权限。常见原因：积分不足或接口需单独申请。",
    "NETWORK": "网络不通。重试即可；持续失败再查代理。网络问题不该触发架构调整。",
    "OTHER": "未识别的错误。把原始信息贴给维护者，不要凭猜改配置。",
}

ADVICE = {
    "integral": [
        "积分 <2000 时：行情能拿，但 namechange / 财务 / 公告大概率无权限。",
        "两条路：① 升级到 2000 积分（公开价 ¥200/年，见 §11 B6）；② 降级方案——ST 用涨跌停反推、财务自建快照。",
        "顺带算一下时间成本：低档位下 M01 全量拉取要几十小时，期间任何一次失败都要重来。",
    ],
    "delisted": [
        "退市股拿不到 → **不要开始拉历史数据**。",
        "先确认：① 积分是否够；② 是否用 list_status='D'（不是 'L'）；③ 是否只是被限流（等 1 分钟重跑 --only delisted）。",
        "退市股缺失会让回测只覆盖「活到今天的公司」，收益被系统性高估，且**看起来一切正常**。",
    ],
    "namechange": [
        "ST 判定降级为「涨跌停价格反推」：config.constants.ST_SOURCE 改为 \"limit_price\"。",
        "同时改 tests/test_constants.py::test_st_source_declared 的断言，并在报告中标注「ST 为推断值」。",
        "四条边界要处理：新股首日 ±44%、停牌无 limit、除权日失真、创业板 ST 仍 ±20%。",
    ],
    "truncate": [
        "设计分批：按交易日切片拉取，单次行数控制在 5000 以内。",
        "M01 的 sync_bars_range 必须带断点续传（checkpoint 表），否则失败一次从头来。",
    ],
}


def write_markdown(items: list[Item], path: Path) -> None:
    lines = [
        "# T11 · Tushare 数据源能力验证结果",
        "",
        f"> 验证时间：{datetime.now().strftime('%Y-%m-%d %H:%M')} ｜ 凭证：{mask_token(get_env('TUSHARE_TOKEN'))}",
        "> 本文件由 `python scripts/check_tushare.py --write` 生成，可重跑覆盖。",
        "",
        "| 项 | 结果 | 说明 |",
        "| --- | --- | --- |",
    ]
    for it in items:
        detail = it.detail.replace("|", "\\|").replace("\n", "<br>")
        lines.append(f"| {it.title} | **{it.status}** | {detail} |")

    fails = [i for i in items if i.status == FAIL]
    blocks = [i for i in items if i.status == BLOCK]
    lines += ["", "## 结论", ""]
    if fails:
        lines.append(f"**有 {len(fails)} 项 FAIL，M01 不得开工。**")
    elif blocks:
        lines.append(
            f"**{len(blocks)} 项被限流/权限挡住，验证未完成。** 这不等于失败——"
            "等几分钟后重跑，或 `--only <项>` 逐项验证。"
        )
    else:
        lines.append("无 FAIL，M01 可开工（WARN 项需在文档中标注）。")

    for it in items:
        if it.status in (FAIL, BLOCK, WARN) and it.key in ADVICE:
            lines += ["", f"### {it.title} 的处置", ""]
            lines += [f"- {a}" for a in ADVICE[it.key]]

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ----------------------------------------------------------------------
# 入口
# ----------------------------------------------------------------------

# 顺序按"信息价值 ÷ 接口额度成本"排：
#   delisted 最重要且 stock_basic 只是 1 次/分钟 → 先跑
#   truncate 依赖 daily，额度未知 → 第三
#   integral 要 user 接口、很可能没权限，且不影响其余结论 → 最后
ORDER = ["delisted", "namechange", "truncate", "integral"]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="T11 Tushare 数据源能力验证")
    ap.add_argument("--write", action="store_true", help="写 docs/T11-验证结果.md")
    ap.add_argument("--only", choices=ORDER + ["all"], default="all", help="只验证某一项")
    ap.add_argument("--throttle", type=int, default=DEFAULT_THROTTLE,
                    help=f"同接口最小调用间隔（秒），默认 {DEFAULT_THROTTLE}")
    ap.add_argument("--trade-date", default=None, help="指定已收盘交易日 YYYYMMDD")
    args = ap.parse_args(argv)

    token = get_env("TUSHARE_TOKEN")
    if not token:
        print(render_console([], token_ok=False))
        print("缺少 TUSHARE_TOKEN。三步配置：\n")
        print("  1) https://tushare.pro/ → 个人中心 → 接口 TOKEN，整段复制")
        print("  2) 把 .env.example 复制成 .env，粘到 TUSHARE_TOKEN= 后面")
        print("  3) 重跑本脚本\n")
        return 2

    try:
        import tushare as ts
    except ImportError:
        print("未安装 tushare：\n  python -m pip install -r requirements.txt\n")
        return 2

    print(f"tushare {getattr(ts, '__version__', '?')}｜节流 {args.throttle}s｜"
          f"{'只跑 ' + args.only if args.only != 'all' else '全跑（约 5 分钟）'}")
    pro = ts.pro_api(token)
    cache: dict = {}

    trade_date = resolve_trade_date(pro, args.throttle, args.trade_date)
    print(f"用于验证的交易日：{trade_date}（本地推算，未占用 trade_cal 额度）\n")

    items: list[Item] = []
    want = ORDER if args.only == "all" else [args.only]
    # 截断验证依赖上市清单，先跑 delisted 可以顺带缓存，省一次限流等待
    for key in ORDER:
        if key not in want:
            continue
        if key == "integral":
            items.append(check_integral(pro, args.throttle))
        elif key == "delisted":
            items.append(check_delisted(pro, args.throttle, cache))
        elif key == "namechange":
            items.append(check_namechange(pro, args.throttle))
        elif key == "truncate":
            items.append(check_truncation(pro, args.throttle, trade_date, cache))

    print(render_console(items, token_ok=True))

    for it in items:
        if it.status in (FAIL, BLOCK, WARN) and it.key in ADVICE:
            print(f"\n【{it.title} · 处置建议】")
            for a in ADVICE[it.key]:
                print(f"  - {a}")

    if args.write:
        out = PROJECT_ROOT / "docs" / "T11-验证结果.md"
        write_markdown(items, out)
        print(f"\n已写入：{out.relative_to(PROJECT_ROOT)}")

    if any(i.status == FAIL for i in items):
        return 1
    if any(i.status == BLOCK for i in items):
        return 3
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n中断。")
        sys.exit(130)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        sys.exit(1)
