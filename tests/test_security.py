"""app/security.py 共享敏感形态正则单测（#174）。

钉住 token 系正则的单点契约：七前缀全命中、本体长度下界、非命中边界；
再钉双向复用（factory/github.py 与 task_manager 引用同一对象）与分层护栏
（task_manager 不得 import factory 上层——importlinter 契约
task-manager-no-factory-upper 为主防线（#181），本文件 AST 护栏为次防线：
相对导入按包归一化 + `from app import factory` 子模块形态识别，
两层并集覆盖全部导入形态）。
"""
from __future__ import annotations

import ast
import inspect

import pytest

import app.task_manager as tm_mod
from app.factory import github as gh_mod
from app.security import GITHUB_TOKEN_RE


@pytest.mark.parametrize("prefix", [
    "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "lsv2_",
])
def test_github_token_re_matches_all_prefixes(prefix):
    """七前缀裸 token（无 key= 前缀）全命中（#174 编目漏过形态）。"""
    assert GITHUB_TOKEN_RE.fullmatch(prefix + "AB1234567890cd") is not None


def test_github_token_re_body_lower_bound():
    """本体至少 8 位（与原 _TOKEN_RE 下界一致）：短本体不命中，恰 8 位命中。"""
    assert GITHUB_TOKEN_RE.search("ghp_short") is None        # 本体 5 < 8
    assert GITHUB_TOKEN_RE.search("ghp_1234567") is None      # 本体 7 < 8
    assert GITHUB_TOKEN_RE.search("ghp_12345678") is not None  # 本体 8 = 下界


@pytest.mark.parametrize("text", [
    "no secrets here",
    "xoxb-slack-token-value",          # Slack 前缀不属 GitHub 系
    "sk-ant-api03-ABCDEFGHIJKLMNOP",   # sk- 系归 task_manager._SK_KEY_RE 管辖
    "ghp_",                            # 仅前缀无本体
])
def test_github_token_re_non_matches(text):
    """非 GitHub token 系普通文本/其它前缀不误伤。"""
    assert GITHUB_TOKEN_RE.search(text) is None


def test_consumers_share_single_source():
    """双向复用（#174）：redact_secrets 与活动脱敏引用同一正则对象，防分叉。"""
    assert gh_mod.GITHUB_TOKEN_RE is GITHUB_TOKEN_RE
    assert tm_mod.GITHUB_TOKEN_RE is GITHUB_TOKEN_RE


def _resolve_relative_package(package: str, level: int, module: str | None) -> str:
    """把相对 ImportFrom 归一化成绝对模块名前缀（#181）。

    package 为被检模块所在包（app/task_manager.py → "app"）。level=1 即该包；
    level≥2 起逐层上跳，超出顶层包返回空串——该形态运行时 ImportError
    （attempted relative import beyond top-level package），不可能建立真实
    依赖，判定上无需处理。
    """
    parts = package.split(".") if package else []
    for _ in range(level - 1):
        if not parts:
            return ""
        parts.pop()
    base = ".".join(parts)
    if module:
        base = f"{base}.{module}" if base else module
    return base


def _imported_module_names(source: str, package: str) -> set[str]:
    """AST 归一化收集被检源码引用的候选全限定模块名（#181）。

    覆盖形态（探针 D 实证三绕过 + 既有绝对形态）：
    - 绝对：``import app.factory[.x]``、``from app.factory[.x] import y``；
    - 相对：``from . import factory`` / ``from .factory import github``——
      level>0 按 package 归一化，``from . import factory`` 的 imported name
      也是候选（原护栏只收 node.module，对 module=None 整条跳过而失明）；
    - ``from app import factory``：imported name 作为 package 的子模块候选
      （原护栏只看 node.module="app" 而漏掉 factory 子模块）。
    """
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                base = _resolve_relative_package(package, node.level, node.module)
                if base:
                    names.add(base)
                    names.update(f"{base}.{alias.name}" for alias in node.names)
            else:
                names.add(node.module)
                names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def _hits_factory(name: str) -> bool:
    """app.factory 包及其子模块命中（词边界：factory_xxx 等不误伤）。"""
    return name == "app.factory" or name.startswith("app.factory.")


@pytest.mark.parametrize("source,should_hit", [
    # 三种绕过形态（#181 探针 D 实证）必须全部命中
    ("from . import factory", True),
    ("from .factory import github", True),
    ("from app import factory", True),
    # 别名形态同样命中（imported name 走候选）
    ("from . import factory as f", True),
    ("from app import factory as f", True),
    # 既有绝对形态（#174 覆盖）不回归
    ("from app.factory import github", True),
    ("import app.factory.github", True),
    # 好例子不误伤：app 包内普通模块 / 非 factory 子树
    ("from app import main", False),
    ("from app.security import GITHUB_TOKEN_RE", False),
    ("from . import security", False),
    ("from .timeutil import now_iso", False),
    # 词边界：factory 前缀普通标识符不误伤
    ("from app import factory_helper", False),
])
def test_factory_import_resolver_covers_bypass_forms(source, should_hit):
    """ resolver 单元自检（#181）：三种绕过形态 + 既有绝对形态命中，
    普通包内导入不误伤；与真实文件注入探针互为印证。"""
    names = _imported_module_names(source, "app")
    hit = any(_hits_factory(name) for name in names)
    assert hit is should_hit, f"{source!r} 期望命中={should_hit}，候选={sorted(names)}"


def test_task_manager_does_not_import_factory():
    """分层护栏（#174/#181）：task_manager（底层持久化）不得 import factory
    上层；敏感形态只能经 app.security 获取（防上层依赖/循环 import）。

    #181 起护栏归一化相对导入（level>0 按包解析）与 `from app import factory`
    子模块形态；主防线为 .importlinter 契约 task-manager-no-factory-upper
    （import-linter 静态图覆盖全部导入形态），本护栏为次防线，两层并集
    覆盖全部形态（探针结论见 docs/DECISION_LOG.tsv issue-181-*）。"""
    names = _imported_module_names(inspect.getsource(tm_mod), tm_mod.__package__)
    violated = sorted(name for name in names if _hits_factory(name))
    assert not violated, (
        "task_manager 不得 import app.factory 上层：敏感形态走 app.security（#174）；"
        f"命中形态：{violated}"
    )