"""pytest 引导：确保项目根在 sys.path（未做 pip install -e . 时也能跑），并隔离真实凭证。

为什么必须隔离：
    开发机上的 .env 里有**真实 token**。若不隔离，`test_settings_without_token_*`
    之类用例会因为读到真 token 而失败——而它测的本来是"没有 token 时的行为"。
    更糟的是：这种失败会让人以为是代码问题，实际是测试环境没干净。

约定：所有测试默认「无环境变量 + 无 .env」，需要 token 的用例自己 monkeypatch。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def isolate_credentials(monkeypatch, tmp_path):
    """切断测试与真实凭证的联系。

    两件事：
      1) 清掉 TUSHARE_TOKEN 环境变量
      2) 把 settings.ENV_FILE 指向不存在的路径 → load_dotenv 返回空
    """
    from config import settings

    monkeypatch.delenv(settings.ENV_TUSHARE_TOKEN, raising=False)
    monkeypatch.setattr(settings, "ENV_FILE", tmp_path / "no_such.env", raising=False)
