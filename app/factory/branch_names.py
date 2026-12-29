"""#89 issue 分支名构造单一 owner。

工厂 issue 分支名约定（factory/ 前缀 + issue- + GitHub issue 号）此前以
内联 f-string 散布 janitor / rebase / recovery / scheduler 多个模块（勘定
13 处 / 5 模块），无 owner：约定变更必漏改。#89 起本模块是该字面量的唯一
构造点（issue_branch）与校验面（ISSUE_BRANCH_RE / is_issue_branch），
其余模块一律按名引用、零字面量散布；测试保留字面量作为格式钉桩。
"""
from __future__ import annotations

import re

#: 分支前缀——app/ 代码中该字面量的唯一出现处（构造 + 校验同源）
_BRANCH_PREFIX = "factory/issue-"

#: issue 分支全匹配模式（rebase 推送安全门等校验面复用）
ISSUE_BRANCH_RE: re.Pattern[str] = re.compile(
    re.escape(_BRANCH_PREFIX) + r"\d+")


def issue_branch(gh_issue_number: int) -> str:
    """GitHub issue 号 → 工厂 issue 分支名（唯一构造点）。"""
    return f"{_BRANCH_PREFIX}{gh_issue_number}"


def is_issue_branch(branch: str | None) -> bool:
    """分支名是否为工厂 issue 分支形状（全匹配；缺失/异形状一律 False）。"""
    return ISSUE_BRANCH_RE.fullmatch(str(branch or "")) is not None
