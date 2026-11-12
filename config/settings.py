"""配置加载：路径 + 数据源凭证。

设计要点（与 M00 文档 §3 的一处偏离，已注明）：
    M00 文档写"token 缺失时启动即失败"。但若在 load_settings() 里直接抛异常，
    全新环境跑 `pytest` 就会失败——而 M00 的验收标准是 pytest 全绿。

这里拆成两步：
    load_settings()            只加载路径，token 可为 None（骨架阶段不需要）
    require_tushare_token()    在真正要取数时（M01）才抛异常，信息明确

凭证来源优先级：环境变量 > 仓库根目录的 .env 文件（.env 已在 .gitignore）。
支持 .env 是为了"填一次就不用再管"——否则每开一个终端都要重新设置一次。
但**绝不写进任何会被提交的文件**：.env.example 里只有占位符。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

ENV_TUSHARE_TOKEN = "TUSHARE_TOKEN"
ENV_FILE = PROJECT_ROOT / ".env"


def load_dotenv(path: Path | None = None) -> dict[str, str]:
    """极简 .env 解析，零依赖。

    支持：
        KEY=value
        export KEY=value
        KEY="value"  /  KEY='value'
        # 注释行、空行

    不支持多行值、变量插值——用不上，也就不写，省得引入隐藏行为。
    文件不存在时返回空字典（不是错误：全新克隆的仓库本来就没有 .env）。

    注意 path 的默认值在**运行时**才解析：写成 `path=ENV_FILE` 会在函数定义时求值，
    之后改 settings.ENV_FILE 就不生效了——测试想隔离 .env 会做不到。
    """
    target = Path(path) if path is not None else ENV_FILE
    result: dict[str, str] = {}
    if not target.exists():
        return result

    for raw in target.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        if key:
            result[key] = value
    return result


def get_env(name: str) -> str | None:
    """环境变量优先，其次 .env 文件。空字符串视为未设置。"""
    value = os.environ.get(name)
    if value:
        return value
    return load_dotenv().get(name) or None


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
    data_dir = Path(os.environ.get("STOCK_DATA_DIR") or PROJECT_ROOT / "data")
    token = get_env(ENV_TUSHARE_TOKEN)
    return Settings(
        db_path=data_dir / "stock.db",
        report_dir=Path(os.environ.get("STOCK_REPORT_DIR") or PROJECT_ROOT / "reports"),
        log_dir=Path(os.environ.get("STOCK_LOG_DIR") or PROJECT_ROOT / "logs"),
        data_dir=data_dir,
        tushare_token=token,
    )


def require_tushare_token() -> str:
    """在需要取数时调用。缺失则抛出可执行的错误提示。"""
    token = get_env(ENV_TUSHARE_TOKEN)
    if not token:
        raise RuntimeError(
            "缺少 TUSHARE_TOKEN，无法拉取行情/财务数据。\n"
            "最省事的做法（一次配置，之后都不用管）：\n"
            "  1) 复制 .env.example 为 .env\n"
            "  2) 把 TUSHARE_TOKEN= 后面填上你的密钥\n"
            "  3) 重跑命令即可（.env 已在 .gitignore，不会被提交）\n"
            "临时做法（只对当前终端有效）：\n"
            "  PowerShell : $env:TUSHARE_TOKEN = '你的密钥'\n"
            "  Git Bash   : export TUSHARE_TOKEN='你的密钥'\n"
            "密钥获取：https://tushare.pro/ → 个人中心 → 接口 TOKEN"
        )
    return token


def has_tushare_token() -> bool:
    return get_env(ENV_TUSHARE_TOKEN) is not None


def mask_token(token: str | None) -> str:
    """脱敏展示，用于日志与验证脚本输出。永远不要把完整 token 打印出来。"""
    if not token:
        return "(未配置)"
    if len(token) <= 8:
        return "*" * len(token)
    return f"{token[:4]}{'*' * (len(token) - 8)}{token[-4:]}"


__all__ = [
    "PROJECT_ROOT",
    "ENV_TUSHARE_TOKEN",
    "ENV_FILE",
    "Settings",
    "load_dotenv",
    "get_env",
    "load_settings",
    "require_tushare_token",
    "has_tushare_token",
    "mask_token",
]
