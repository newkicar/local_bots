"""pytest 全局 fixture。

#50 工厂引擎前置检查的测试环境基线：
生产派发前置检查 fail-closed（引擎未挂载 → issue 滞留原状态并记原因），
但 CI 环境不安装 codex/jarvis/opencode CLI 与包，既有工厂派发测试全部
按「引擎可用」前提编写。以下 autouse fixture 把提交接缝的缺省探测替换为
恒 True，使既有测试不依赖宿主机真实安装状态（探测政策本身由
tests/test_engine_registry.py + tests/test_submission_factory.py 锁死）；
#50 fail-closed 语义由 tests/test_factory_engine.py 经注入不可用探针
显式验证——注入优先于缺省，不受本 fixture 影响。

#87 探针单点化：scheduler 的重复探针层（_default_engine_probe）已删除，
引擎挂载探针政策唯一存在于 app/submission.py（SubmissionService）——
本 fixture 相应从 patch scheduler 模块改指 patch 接缝模块。

#104 测试卫生：会话级清理 tests/tmp_workspace/ 跨轮残留（见
_clean_tmp_workspace），消灭残留目录撞 os.makedirs 引发的 WinError 183 复发类。
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from app import submission as _submission

#: 未经 fixture 替换的真实缺省探针工厂（验证缺省路径 = registry 安装探测用；
#: import 期捕获，不受 autouse fixture 的 monkeypatch 影响）
REAL_DEFAULT_ENGINE_PROBE = _submission._registry_engine_probe


@pytest.fixture(autouse=True)
def _factory_engine_probe_always_available(monkeypatch):
    """#50/#87：测试环境接缝缺省引擎探测恒视为已挂载（不依赖宿主机安装状态）。"""
    monkeypatch.setattr(_submission, "_registry_engine_probe",
                        lambda settings: (lambda name: True))


@pytest.fixture
def real_default_engine_probe():
    """真实（未替换）缺省探针工厂——验证缺省路径 = registry 安装探测。

    #87 签名变化：_registry_engine_probe(settings) 显式接收 Settings
    （不再内部 get_settings()），用例直接传入构造好的命名空间。
    """
    return REAL_DEFAULT_ENGINE_PROBE


#: 跨轮残留 scratch 目录（gitignored，norecursedirs 排除收集），#104 清理对象
TMP_WORKSPACE = Path(__file__).resolve().parent / "tmp_workspace"


@pytest.fixture(scope="session", autouse=True)
def _clean_tmp_workspace():
    """#104：会话开始前清空 tests/tmp_workspace/ 内容。

    上一轮残留目录撞上测试里不带 exist_ok 的 os.makedirs(d) 即抛
    FileExistsError WinError 183（2026-12-28 本地全量 6F 定性为环境噪音，
    其中 2 例直接死于此，docs/DECISION_LOG.tsv local-full-pytest-env-noise-20261228）。
    人工「记得先清再跑」依赖执行者记忆，此处收口为单一强制执行点；
    删除面严格限于该 scratch 目录自身内容，不越界触碰仓内其它文件。
    目录本身保留（会话启动时不存在亦是 CI 已验证状态，测试自行 makedirs）。
    """
    if TMP_WORKSPACE.is_dir():
        for child in TMP_WORKSPACE.iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
    yield