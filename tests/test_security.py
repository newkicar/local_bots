"""app/security.py 共享敏感形态正则单测（#174）。

钉住 token 系正则的单点契约：七前缀全命中、本体长度下界、非命中边界；
再钉双向复用（factory/github.py 与 task_manager 引用同一对象）与分层护栏
（task_manager 不得 import factory 上层——importlinter 契约不覆盖该方向，
此处以 AST 钉住）。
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


def test_task_manager_does_not_import_factory():
    """分层护栏（#174）：task_manager（底层持久化）不得 import factory 上层；
    敏感形态只能经 app.security 获取（防上层依赖/循环 import）。"""
    tree = ast.parse(inspect.getsource(tm_mod))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    assert not any(name.startswith("app.factory") for name in imported), \
        "task_manager 不得 import app.factory 上层：敏感形态走 app.security（#174）"