"""日志：控制台 + 按日分文件的 UTF-8 日志。

按日分文件是为了"出问题能找到当天记录"（M00 §5 坑表）。
"""

from __future__ import annotations

import logging
import sys
from datetime import date
from logging.handlers import RotatingFileHandler
from pathlib import Path

from config.settings import load_settings

_LOG_FORMAT = "%(asctime)s %(levelname)-7s [%(name)s] %(message)s"
_DATE_FORMAT = "%H:%M:%S"

# 记录已配置过的 logger 名，避免重复添加 handler（会导致日志打印多遍）
_CONFIGURED: set[str] = set()


def _log_file_path() -> Path:
    settings = load_settings()
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    return settings.log_dir / f"{date.today():%Y%m%d}.log"


def get_logger(name: str, level: int = logging.INFO) -> logging.Logger:
    """获取日志器。同名重复调用不会重复挂 handler。"""
    logger = logging.getLogger(name)
    if name in _CONFIGURED:
        return logger

    logger.setLevel(level)
    logger.propagate = False

    console = logging.StreamHandler(stream=sys.stdout)
    console.setFormatter(logging.Formatter(_LOG_FORMAT, _DATE_FORMAT))
    logger.addHandler(console)

    try:
        file_handler = RotatingFileHandler(
            _log_file_path(), maxBytes=20 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        file_handler.setFormatter(logging.Formatter(_LOG_FORMAT, _DATE_FORMAT))
        logger.addHandler(file_handler)
    except OSError as exc:  # 日志目录不可写时降级为仅控制台，不阻断主流程
        logger.warning("无法写入日志文件，降级为仅控制台输出：%s", exc)

    _CONFIGURED.add(name)
    return logger
