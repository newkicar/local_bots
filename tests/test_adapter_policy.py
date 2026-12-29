"""#80 政策单点函数（app/adapters/base.py）：_check_profile / writes_authorized /
with_resume_note + 三 CLI adapter 重启核对判词钩子 + 四引擎拒绝文案保持。

钉死单点语义，防三 adapter 复制回潮；归一前 vs 归一后行为对照见 #80 PR 正文。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.adapters.base import (
    EngineAdapter,
    EngineError,
    _check_profile,
    with_resume_note,
    writes_authorized,
)
from app.adapters.cline import _PROFILE_REJECTION as CLINE_REJECTION
from app.adapters.cline import ClineAdapter
from app.adapters.codex import _PROFILE_REJECTION as CODEX_REJECTION
from app.adapters.codex import CodexAdapter
from app.adapters.jarvis import _PROFILE_REJECTION as JARVIS_REJECTION
from app.adapters.jarvis import JarvisAdapter
from app.adapters.opencode import _PROFILE_REJECTION as OPENCODE_REJECTION
from app.adapters.opencode import OpenCodeAdapter


class _Hooks:
    """execute 单测用最小 hooks（政策拒绝路径不回调 hooks）。"""

    async def thread_bound(self, tid: str) -> None:
        ...

    async def side_effect(self, kind: str, detail: str, path: str | None = None) -> None:
        ...

    async def request_operation(self, kind: str, path: str, detail: str = "") -> None:
        ...


# ---------- _check_profile：显式非默认 profile → 显式 EngineError ----------


def test_check_profile_default_and_none_pass():
    _check_profile({"engine_profile_id": None}, rejection="x {pid!r}")
    _check_profile({"engine_profile_id": "default"}, rejection="x {pid!r}")
    _check_profile({}, rejection="x {pid!r}")


def test_check_profile_rejects_non_default_with_pid_repr():
    with pytest.raises(EngineError) as ei:
        _check_profile({"engine_profile_id": "worker"}, rejection="拒绝 {pid!r}")
    assert str(ei.value) == "拒绝 'worker'"


def test_profile_rejection_templates_format_with_engine_and_pid():
    """四引擎拒绝文案模板各自可格式化（{pid!r} → repr）且含引擎名——文案保持。"""
    for engine, template in (
        ("codex", CODEX_REJECTION),
        ("cline", CLINE_REJECTION),
        ("opencode", OPENCODE_REJECTION),
        ("jarvis", JARVIS_REJECTION),
    ):
        msg = template.format(pid="worker")
        assert engine in msg and "'worker'" in msg


async def test_cli_adapters_non_default_profile_message_kept():
    """三 CLI adapter 非默认 profile → EngineError 含引擎名与 profile id（文案保持）。"""
    for adapter, engine in (
        (CodexAdapter(), "codex"),
        (ClineAdapter(), "cline"),
        (OpenCodeAdapter(), "opencode"),
    ):
        task = {"task_id": "T", "instruction": "x", "engine_profile_id": "worker"}
        run = {"run_id": "R", "attempt": 1}
        with pytest.raises(EngineError) as ei:
            await adapter.execute(task, run, None, _Hooks())
        msg = str(ei.value)
        assert engine in msg and "'worker'" in msg


async def test_jarvis_non_default_profile_message_kept():
    """jarvis 非默认 profile → EngineError 含引擎名与 profile id（文案保持）。"""
    async def _factory(ws: str, ckpt: Any) -> Any:
        raise AssertionError("非默认 profile 绝不得触达引擎")

    adapter = JarvisAdapter(Path("tests/tmp_workspace/policy-jarvis") / "chk.db",
                            agent_factory=_factory)
    task = {"task_id": "T", "instruction": "x", "engine_profile_id": "worker"}
    with pytest.raises(EngineError) as ei:
        await adapter.execute(task, {"run_id": "R", "attempt": 1}, "T", _Hooks())
    msg = str(ei.value)
    assert "jarvis" in msg and "'worker'" in msg and "不静默回退" in msg


# ---------- writes_authorized：写授权规则单点 ----------


def test_writes_authorized_task_flag():
    assert writes_authorized({"writes_authorized": True}, {}) is True


def test_writes_authorized_approved_pending_op():
    run = {"decision": "approved", "pending_op": {"kind": "task_workspace", "path": "p"}}
    assert writes_authorized({"writes_authorized": False}, run) is True


def test_writes_authorized_approved_paths_only():
    """#84（#113）扁平列语义：pending_op 空但 approved_paths 非空 → 放开写。"""
    run = {"decision": "approved", "pending_op": None, "approved_paths": [r"C:\x"]}
    assert writes_authorized({"writes_authorized": False}, run) is True


@pytest.mark.parametrize("pending_op", [None, {}, [], "", 0])
def test_writes_authorized_falsy_pending_op_not_authorized(pending_op: Any):
    """真值门（含 #84 扁平列）：pending_op 空值且无 approved_paths 不算已批准。"""
    run = {"decision": "approved", "pending_op": pending_op}
    assert writes_authorized({"writes_authorized": False}, run) is False


@pytest.mark.parametrize("approved_paths", [None, []])
def test_writes_authorized_nothing_approved_is_conservative(approved_paths: Any):
    """#84 票面：op=None 且 paths 空/NULL 的形态只读更保守（信封时代恒真的唯一例外）。"""
    run = {"decision": "approved", "pending_op": None, "approved_paths": approved_paths}
    assert writes_authorized({"writes_authorized": False}, run) is False


def test_writes_authorized_unapproved_pending_op_not_authorized():
    run = {"decision": None, "pending_op": {"kind": "x"}, "approved_paths": [r"C:\x"]}
    assert writes_authorized({"writes_authorized": False}, run) is False


# ---------- with_resume_note：resume 备注组装单一 owner ----------


def test_with_resume_note_no_note_keeps_instruction():
    assert with_resume_note("指令", None) == "指令"
    assert with_resume_note("指令", "") == "指令"


def test_with_resume_note_appends_note():
    assert with_resume_note("指令", "继续") == "指令\n[恢复备注] 继续"


def test_with_resume_note_empty_instruction_note_only():
    assert with_resume_note("", "继续") == "[恢复备注] 继续"


# ---------- reconcile_running：safe=False 语义单点 + 判词钩子 ----------


@pytest.mark.parametrize(
    ("adapter", "needle"),
    [
        (CodexAdapter(), "codex exec 子进程"),
        (ClineAdapter(), "cline headless 子进程"),
        (OpenCodeAdapter(), "opencode run 子进程"),
    ],
)
async def test_cli_adapters_reconcile_unsafe_detail(adapter: EngineAdapter, needle: str):
    """三 CLI adapter 重启核对：safe=False + 引擎专属判词（base 钩子，#80）。"""
    out = await adapter.reconcile_running({"task_id": "T"}, {"run_id": "R"}, None)
    assert out["safe"] is False and out["result"] is None
    assert needle in out["detail"]


class _BareEngine(EngineAdapter):
    """未实现 reconcile 的最小引擎（基类安全兜底）。"""

    name = "bare"

    async def ensure_thread(self, task, run, hooks):
        return None

    async def execute(self, task, run, thread, hooks, *, resume_note=None):
        return ""


async def test_base_reconcile_default_detail_unchanged():
    out = await _BareEngine().reconcile_running({"task_id": "T"}, {"run_id": "R"}, None)
    assert out == {"safe": False, "result": None, "detail": "adapter 未实现 reconcile"}
