"""配置加载：路径 + 数据源凭证。

设计要点（与 M00 文档 §3 的一处偏离，已注明）：
    M00 文档写"token 缺失时启动即失败"。但若在 load_settings() 里直接抛异常，
    全新环境跑 `pytest` 就会失败——而 M00 的验收标准是 pytest 全绿。

这里拆成两步：
    load_settings()            只加载路径，token 可为 None（骨架阶段不需要）
    require_tushare_token()    在真正要取数时（M01）才抛异常，信息明确

凭证只从环境变量读，绝不落配置文件（防止误提交 git）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

ENV_TUSHARE_TOKEN = "TUSHARE_TOKEN"


@dataclass(frozen=True)
class Settings:
    """运行时配置。所有路径均为绝对路径。"""

    db_path: Path
    report_dir: Path
    log_dir: Path
    data_dir: Path
    tushare_token: str | None

    def ensure_dirs(self) -> None:
        """幂等创建运行期目录。"""
        for d in (self.data_dir, self.db_path.parent, self.report_dir, self.log_dir):
            d.mkdir(parents=True, exist_ok=True)


def load_settings() -> Settings:
    """加载配置。不校验 token——那是 require_tushare_token() 的事。"""
    data_dir = Path(os.environ.get("STOCK_DATA_DIR", PROJECT_ROOT / "data"))
    token = os.environ.get(ENV_TUSHARE_TOKEN) or None
    return Settings(
        db_path=data_dir / "stock.db",
        report_dir=Path(os.environ.get("STOCK_REPORT_DIR", PROJECT_ROOT / "reports")),
        log_dir=Path(os.environ.get("STOCK_LOG_DIR", PROJECT_ROOT / "logs")),
        data_dir=data_dir,
        tushare_token=token,
    )


def require_tushare_token() -> str:
    """在需要取数时调用。缺失则抛出可执行的错误提示。"""
    token = os.environ.get(ENV_TUSHARE_TOKEN)
    if not token:
        raise RuntimeError(
            "缺少环境变量 TUSHARE_TOKEN，无法拉取行情/财务数据。\n"
            "请先设置（Windows PowerShell）:\n"
            "    $env:TUSHARE_TOKEN = '你的密钥'\n"
            "（bash / Git Bash）:\n"
            "    export TUSHARE_TOKEN='你的密钥'\n"
            "密钥获取：https://tushare.pro/ 个人中心 → 接口 TOKEN\n"
            "注意：不要写入任何配置文件，也不要提交到 git。"
        )
    return token


def has_tushare_token() -> bool:
    return bool(os.environ.get(ENV_TUSHARE_TOKEN))


__all__ = [
    "PROJECT_ROOT",
    "ENV_TUSHARE_TOKEN",
    "Settings",
    "load_settings",
    "require_tushare_token",
    "has_tushare_token",
]
