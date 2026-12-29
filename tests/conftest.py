"""pytest 全局 fixture。

#50 工厂引擎前置检查的测试环境基线：
生产派发前置检查 fail-closed（引擎未挂载 → issue 滞留原状态并记原因），
但 CI 环境不安装 codex/jarvis/opencode CLI 与包，既有工厂派发测试全部
按「引擎可用」前提编写。以下 autouse fixture 把调度器缺省探测替换为
恒 True，使既有测试不依赖宿主机真实安装状态（探测缝本身的行为由
tests/test_engine_registry.py 锁死）；#50 fail-closed 语义由
tests/test_factory_engine.py 经构造注入不可用探针显式验证——注入优先于
缺省，不受本 fixture 影响。
"""
from __future__ import annotations

import pytest

from app.factory import scheduler as _sched

#: 未经 fixture 替换的真实缺省探针工厂（验证缺省路径 = registry 安装探测用）
REAL_DEFAULT_ENGINE_PROBE = _sched._default_engine_probe


@pytest.fixture(autouse=True)
def _factory_engine_probe_always_available(monkeypatch):
    """#50：测试环境缺省引擎探测恒视为已挂载（不依赖宿主机安装状态）。"""
    monkeypatch.setattr(_sched, "_default_engine_probe", lambda: (lambda name: True))


@pytest.fixture
def real_default_engine_probe():
    """真实（未替换）缺省探针工厂——验证缺省路径 = registry 安装探测。"""
    return REAL_DEFAULT_ENGINE_PROBE