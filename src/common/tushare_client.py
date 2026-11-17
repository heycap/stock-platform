"""Tushare 中转 HTTP 客户端（M01 与诊断脚本共用）。

为什么不用 tushare SDK：
    中转模式的 base url 是私有的，SDK 要改私有属性（`pro._DataApi__http_url = ...`），
    既脆弱又不便控制重试与超时。直接 POST 更透明，出问题能看清是哪一层。

为什么抽到 src/common：
    `scripts/check_tushare_token.py` 与 M01 都需要"按 retry_after 重试 + 显式 limit"。
    两处各写一份，迟早分叉——改了一处忘了另一处，就会出现"诊断脚本说没问题、
    拉数却丢数据"的诡异现象。

⚠️ 中转模式（2026-11-17 老板拍板接受）：
    非官方直连、无 SLA、token 与请求经第三方。数据落地后固化在本地 SQLite，
    但增量更新依赖它。降级路径见 docs/modules/M01-数据接入层.md 坑表。
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.constants import (  # noqa: E402
    TUSHARE_DEFAULT_LIMIT,
    TUSHARE_MAX_LIMIT,
    TUSHARE_RETRY_DEFAULT_WAIT,
    TUSHARE_RETRY_MAX,
)

DEFAULT_API_URL = "http://tus.sxdata.top/tu_share/"


class TushareError(RuntimeError):
    """接口返回非 0 且不是可重试的 429。带上 code 便于上层分类处理。"""

    def __init__(self, api_name: str, code, msg: str):
        self.api_name = api_name
        self.code = code
        self.msg = msg
        super().__init__(f"{api_name} 失败 code={code} msg={msg}")


class TushareClient:
    """中转客户端。

    用法：
        client = TushareClient(token)
        resp = client.call("daily", {"trade_date": "20240102"})
        rows = client.rows(resp)
    """

    def __init__(self, token: str, url: str = DEFAULT_API_URL,
                 timeout: int = 90, throttle: float = 0.0):
        if not token:
            raise ValueError("token 不能为空")
        self.token = token
        self.url = url
        self.timeout = timeout
        self.throttle = throttle        # 每次调用后固定等待秒数
        self.calls = 0
        self.retries = 0

    def call(self, api_name: str, params: dict | None = None,
             fields: str = "", retries: int = TUSHARE_RETRY_MAX,
             auto_limit: bool = True) -> dict:
        """调用一个接口。

        auto_limit：自动注入 `limit=TUSHARE_MAX_LIMIT`（若调用方未显式给）。
            **默认必须注入**——Tushare 默认 limit=5000，而全市场 5300+ 只，
            每次静默丢 300 多只，不报错。这是本模块存在的首要理由。

        重试策略：**只对 429 重试**，且等待时间取服务端给的 `retry_after`。
            其它错误（权限、参数错）重试没用，直接抛 TushareError。
            实测 429 是并发限制（edge_conn_limit）而非分钟配额，
            按 retry_after 等待后 20/20 全部成功。
        """
        p = dict(params or {})
        if auto_limit and "limit" not in p:
            p["limit"] = TUSHARE_MAX_LIMIT

        body = json.dumps({
            "api_name": api_name,
            "token": self.token,
            "params": p,
            "fields": fields,
        }).encode("utf-8")

        last: dict = {}
        for attempt in range(retries):
            self.calls += 1
            req = urllib.request.Request(
                self.url, data=body, headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                try:
                    data = json.loads(exc.read())
                except Exception:  # noqa: BLE001
                    last = {"code": f"HTTP{exc.code}", "msg": str(exc)}
                    time.sleep(1)
                    continue
            except (TimeoutError, OSError) as exc:
                # ⚠️ TimeoutError 不是 URLError 子类（3.10+ 直接抛 socket.timeout），
                # 漏捕获会把整个拉数进程打崩。第一天就踩过。
                last = {"code": "TIMEOUT", "msg": f"{type(exc).__name__}: {exc}"}
                time.sleep(1)
                continue
            except urllib.error.URLError as exc:
                last = {"code": "NETWORK", "msg": str(exc)}
                time.sleep(1)
                continue
            except json.JSONDecodeError as exc:
                last = {"code": "BADJSON", "msg": str(exc)}
                time.sleep(1)
                continue
            finally:
                if self.throttle:
                    time.sleep(self.throttle)

            if data.get("code") == 0:
                if attempt:
                    self.retries += 1
                return data

            last = data
            if data.get("code") == 429:
                wait = data.get("retry_after", TUSHARE_RETRY_DEFAULT_WAIT)
                time.sleep(float(wait))
                continue
            raise TushareError(api_name, data.get("code"), str(data.get("msg"))[:300])

        # 重试用尽
        raise TushareError(
            api_name, last.get("code", "UNKNOWN"),
            f"重试 {retries} 次仍失败：{str(last.get('msg'))[:200]}")

    # ---- 便捷读取 ----

    @staticmethod
    def rows(resp: dict) -> list[list]:
        return (resp.get("data") or {}).get("items") or []

    @staticmethod
    def fields(resp: dict) -> list[str]:
        return (resp.get("data") or {}).get("fields") or []

    @classmethod
    def to_records(cls, resp: dict) -> list[dict]:
        """把 items + fields 转成 dict 列表，便于按列名取值（不用记下标）。"""
        f = cls.fields(resp)
        return [dict(zip(f, r)) for r in cls.rows(resp)]

    def truncation_warning(self, resp: dict) -> str | None:
        """返回行数恰好等于默认 limit 时给出告警**字符串**，否则 None。

        为什么只告警不抛异常：
            2018 年前全市场不到 5000 只，那时返回 5000 行是**正常满额**，
            不是截断。只有拿"当日应有股票数"对比才能定性，所以异常级别不够格
            —— 真正的判据在 backfill 的入库后健康检查里。

        这个方法的价值在于：漏传 limit 时至少留一句话，不至于静默。
        """
        n = len(self.rows(resp))
        if n == TUSHARE_DEFAULT_LIMIT:
            return (f"返回恰好 {n} 行 = Tushare 默认 limit，"
                    f"极可能被截断（应传 limit={TUSHARE_MAX_LIMIT}）")
        return None
