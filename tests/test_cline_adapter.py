"""#48: ClineAdapter headless 子进程适配（假 spawn 注入单测 + 可跳过的真 CLI 冒烟）。

CLI 契约实测（cline 3.0.77，Windows npm shim；完整记录见 app/adapters/cline.py
模块 docstring 与 PR 正文）：
- 调用形态：cline --json --auto-approve <true|false> -c <ws> <prompt>；
  prompt 为单个 argv 参数且必须含空白（CLI 校验 /\\s/，否则
  "Unknown command or unquoted prompt"）；
- 输出：stdout JSONL 事件流（hook_event / agent_event / run_result），
  错误事件实测走 stderr（JSON 行）；最终回复 = run_result.text；
- 会话标识 conv_...（hook_event.taskId / agent_event.conversationId）→
  首现即 hooks.thread_bound 上报；--id resume headless 不可用（强制
  interactive，无 TTY 拒绝）→ 每个 Run 均为新会话（resume_note 注入 prompt）。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.adapters.base import EngineError, RunHooks
from app.adapters.cline import ClineAdapter, _shim_safe_prompt
from app.main import create_app
from tests.test_api_skeleton import _headers, _settings, _wait_terminal

CONV = "conv_1798501128501_tv38gcn"  # 实测会话标识形态（conv_<ts>_<rand>）


class FakeStderr:
    def __init__(self, data: bytes) -> None:
        self._d = data

    async def read(self, n: int = -1) -> bytes:
        if n < 0:
            out, self._d = self._d, b""
            return out
        out = self._d[:n]
        self._d = self._d[n:]
        return out


class FakeProc:
    """模拟 cline 子进程（duck-typed）：JSONL 事件流 + 可注入退出码/阻塞 stdout。"""

    def __init__(self, events: list[str], rc: int = 0, stderr: str = "",
                 block_stdout: bool = False) -> None:
        self._lines = [e.encode("utf-8") + b"\n" for e in events]
        self.returncode = rc
        self._block = block_stdout
        self._block_event = asyncio.Event()
        self.killed = False
        self.stdout = self
        self.stderr = FakeStderr(stderr.encode("utf-8"))
        self.pid = 42424

    async def read(self, n: int = -1) -> bytes:
        """分块 read 兼容（适配器自组行缓冲，免疫 64 KiB 行长按制，同 codex 票 11）。"""
        if self._block:
            await self._block_event.wait()  # 永不返回，直到任务被取消
        if not self._lines:
            return b""
        data = self._lines.pop(0)
        if 0 <= n < len(data):
            self._lines.insert(0, data[n:])
            return data[:n]
        return data

    async def wait(self) -> int:
        return self.returncode

    def kill(self) -> None:
        self.killed = True


class FakeSpawn:
    def __init__(self, *, events: list[str] | None = None, rc: int = 0,
                 stderr: str = "", block_stdout: bool = False) -> None:
        self.events = events or []
        self.rc = rc
        self.stderr = stderr
        self.block_stdout = block_stdout
        self.calls: list[dict] = []
        self.last_proc: FakeProc | None = None

    async def __call__(self, cmd: list[str], cwd: str,
                       env: dict[str, str] | None = None) -> FakeProc:
        self.calls.append({"cmd": list(cmd), "cwd": cwd, "env": env})
        self.last_proc = FakeProc(self.events, rc=self.rc, stderr=self.stderr,
                                  block_stdout=self.block_stdout)
        return self.last_proc


def _cline_events(thread: str = CONV, result: str = "done cline") -> list[str]:
    """cline --json 实测事件流形态（hook_event → agent_event → run_result）。"""
    return [
        json.dumps({"ts": "2026-12-28T23:27:31.680Z", "type": "hook_event",
                    "hookEventName": "agent_start", "agentId": "agent_x",
                    "taskId": thread, "parentAgentId": None}),
        json.dumps({"ts": "2026-12-28T23:27:31.684Z", "type": "agent_event",
                    "event": {"type": "iteration_start", "iteration": 1,
                              "agentId": "agent_x", "conversationId": thread,
                              "parentAgentId": None}}),
        json.dumps({"ts": "2026-12-28T23:27:35.386Z", "type": "agent_event",
                    "event": {"type": "content_end", "contentType": "text",
                              "text": result, "agentId": "agent_x",
                              "conversationId": thread}}),
        json.dumps({"ts": "2026-12-28T23:27:35.426Z", "type": "agent_event",
                    "event": {"type": "done", "reason": "completed", "text": result,
                              "iterations": 1, "agentId": "agent_x",
                              "conversationId": thread}}),
        json.dumps({"ts": "2026-12-28T23:27:36.736Z", "type": "run_result",
                    "finishReason": "completed", "iterations": 1, "text": result,
                    "model": {"id": "m", "provider": "p"}}),
    ]


def _ctx(task_id: str = "T48", run_id: str = "R48", ws: str | None = None,
         **task_kw):
    """构造 task/run/RunHooks + 记录器（thread_bound / side_effect 台账）。"""
    base = os.path.abspath(os.path.join("tests", "tmp_workspace", "cline_tests"))
    ws = ws or os.path.join(base, task_id, "ws")
    os.makedirs(ws, exist_ok=True)
    task = {"task_id": task_id, "workspace": ws,
            "instruction": "只回复一个词 OK",  # 含空白：CLI prompt 校验要求
            "engine_thread_id": None, "writes_authorized": False, **task_kw}
    run = {"run_id": run_id}
    effects: list[dict] = []
    bound: list[str] = []

    class _Dispatcher:
        async def thread_bound(self, tid: str, thread_id: str) -> None:
            bound.append(thread_id)
            task["engine_thread_id"] = thread_id

        async def record_side_effect(self, rid: str, kind: str, detail: str,
                                     path: str | None = None) -> None:
            effects.append({"kind": kind, "detail": detail, "path": path})

    return task, run, RunHooks(task, run, _Dispatcher()), effects, bound


def _wait_status(c: TestClient, tid: str, want: str, timeout: float = 15.0) -> dict:
    deadline = time.time() + timeout
    cur: dict = {}
    while time.time() < deadline:
        cur = c.get(f"/api/tasks/{tid}", headers=_headers()).json()
        if cur["status"] == want:
            return cur
        time.sleep(0.1)
    raise AssertionError(f"task {tid} 未在 {timeout}s 内到 {want}: {cur.get('status')}")


# ---------------------------------------------------------------------------
# 结果解析 / thread 上报 / 命令形态
# ---------------------------------------------------------------------------

async def test_cline_execute_result_thread_and_cmd_shape():
    """最终回复 = run_result.text；会话 id 建立后立即上报；命令形态与 env 契约。"""
    spawn = FakeSpawn(events=_cline_events())
    adapter = ClineAdapter(cli="cline", spawn=spawn)
    task, run, hooks, _effects, bound = _ctx()
    result = await adapter.execute(task, run, None, hooks)
    assert result == "done cline"
    assert bound == [CONV]  # Task/Thread/Run 三层分离：thread 建后立即写库
    ws_abs = os.path.abspath(task["workspace"])
    cmd = spawn.calls[0]["cmd"]
    assert cmd == ["cline", "--json", "--auto-approve", "false",
                   "-c", ws_abs, "只回复一个词 OK"]
    assert spawn.calls[0]["cwd"] == ws_abs  # workspace 显式传参，永不 os.chdir
    env = spawn.calls[0]["env"]
    assert env and env["CLINE_TRUST_WORKSPACE"] == "1"  # 信任门（任务 workspace 服务端分配）


async def test_cline_thread_reported_from_agent_event_without_hook():
    """无 hook_event 时 agent_event.conversationId 同样上报（首现即报）。"""
    events = [e for e in _cline_events()
              if json.loads(e).get("type") != "hook_event"]
    spawn = FakeSpawn(events=events)
    adapter = ClineAdapter(cli="cline", spawn=spawn)
    task, run, hooks, _effects, bound = _ctx(task_id="T48nohook")
    await adapter.execute(task, run, None, hooks)
    assert bound == [CONV]


async def test_cline_prompt_whitespace_padding_and_empty():
    """CLI 校验 prompt 必须含空白：无空白指令补尾空格；空指令显式失败。"""
    spawn = FakeSpawn(events=_cline_events())
    adapter = ClineAdapter(cli="cline", spawn=spawn)
    task, run, hooks, _e, _b = _ctx(task_id="T48pad", instruction="OK")
    await adapter.execute(task, run, None, hooks)
    prompt = spawn.calls[0]["cmd"][-1]
    assert prompt != "OK" and re.search(r"[\s]", prompt)

    task2, run2, hooks2, _e2, _b2 = _ctx(task_id="T48empty", instruction="   ")
    with pytest.raises(EngineError):
        await adapter.execute(task2, run2, None, hooks2)


async def test_cline_writes_authorized_switches_auto_approve():
    """安全基线：缺省 --auto-approve false（保守）；writes_authorized → true。"""
    spawn = FakeSpawn(events=_cline_events())
    adapter = ClineAdapter(cli="cline", spawn=spawn)
    task, run, hooks, _e, _b = _ctx(task_id="T48write", writes_authorized=True)
    await adapter.execute(task, run, None, hooks)
    cmd = spawn.calls[0]["cmd"]
    assert cmd[cmd.index("--auto-approve") + 1] == "true"


async def test_cline_approved_pending_op_switches_auto_approve():
    """已批准挂起操作（审批恢复）同 codex _sandbox 语义 → --auto-approve true。"""
    spawn = FakeSpawn(events=_cline_events())
    adapter = ClineAdapter(cli="cline", spawn=spawn)
    task, run, hooks, _e, _b = _ctx(task_id="T48appr")
    run["decision"] = "approved"
    run["pending_op"] = {"kind": "task_workspace", "path": task["workspace"]}
    await adapter.execute(task, run, None, hooks)
    cmd = spawn.calls[0]["cmd"]
    assert cmd[cmd.index("--auto-approve") + 1] == "true"


# ---------------------------------------------------------------------------
# 失败路径 → EngineError
# ---------------------------------------------------------------------------

async def test_cline_nonzero_exit_with_stderr_error_event():
    """rc!=0 + stderr JSON error 事件（实测错误走 stderr）→ EngineError 含消息。"""
    err_line = json.dumps({"ts": "x", "type": "error", "message": "boom: 权限拒绝"})
    spawn = FakeSpawn(events=[], rc=1, stderr=err_line + "\n")
    adapter = ClineAdapter(cli="cline", spawn=spawn)
    task, run, hooks, _e, _b = _ctx(task_id="T48boom")
    with pytest.raises(EngineError) as ei:
        await adapter.execute(task, run, None, hooks)
    assert "boom: 权限拒绝" in str(ei.value)


async def test_cline_nonzero_exit_plain_stderr():
    """rc!=0 无 error 事件 → EngineError 含退出码与 stderr 尾部。"""
    spawn = FakeSpawn(events=[], rc=2, stderr="disk full\n")
    adapter = ClineAdapter(cli="cline", spawn=spawn)
    task, run, hooks, _e, _b = _ctx(task_id="T48rc2")
    with pytest.raises(EngineError) as ei:
        await adapter.execute(task, run, None, hooks)
    msg = str(ei.value)
    assert "退出码 2" in msg and "disk full" in msg


async def test_cline_error_event_in_stdout_raises():
    """stdout 流内 type=error 事件（防御性扫描）→ EngineError。"""
    events = [json.dumps({"ts": "x", "type": "error", "message": "stream boom"})]
    spawn = FakeSpawn(events=events)
    adapter = ClineAdapter(cli="cline", spawn=spawn)
    task, run, hooks, _e, _b = _ctx(task_id="T48streamerr")
    with pytest.raises(EngineError) as ei:
        await adapter.execute(task, run, None, hooks)
    assert "stream boom" in str(ei.value)


async def test_cline_cli_missing_fails_run_only():
    """CLI 缺席（默认 spawn → which 守卫）→ EngineError「缺席」。"""
    adapter = ClineAdapter(cli="ld-no-such-cline")  # 任何宿主都不存在
    task, run, hooks, _e, _b = _ctx(task_id="T48missing")
    with pytest.raises(EngineError) as ei:
        await adapter.execute(task, run, None, hooks)
    assert "缺席" in str(ei.value)


async def test_cline_non_default_profile_explicit_failure():
    """显式非默认 profile → EngineError（能力面 False，绝不静默回退 default）。"""
    spawn = FakeSpawn(events=_cline_events())
    adapter = ClineAdapter(cli="cline", spawn=spawn)
    task, run, hooks, _e, _b = _ctx(task_id="T48prof", engine_profile_id="worker")
    with pytest.raises(EngineError):
        await adapter.execute(task, run, None, hooks)
    assert spawn.calls == []  # 引擎从未启动
    # default / None 放行
    task2, run2, hooks2, _e2, _b2 = _ctx(task_id="T48prof2", engine_profile_id="default")
    await adapter.execute(task2, run2, None, hooks2)
    assert len(spawn.calls) == 1


# ---------------------------------------------------------------------------
# 取消 / 崩溃路径 → 杀进程树（无孤儿）
# ---------------------------------------------------------------------------

def test_cline_cancel_kills_subprocess():
    """取消 = 终止子进程树（同 codex kill tree 路径）；任务落 cancelled。"""
    spawn = FakeSpawn(events=_cline_events(), block_stdout=True)
    adapter = ClineAdapter(cli="cline", spawn=spawn)
    settings = _settings("cline-cancel")
    with TestClient(create_app(settings, {"cline": adapter})) as c:
        r = c.post("/api/tasks", json={"instruction": "很慢的任务", "engine": "cline"},
                   headers=_headers())
        tid = r.json()["task_id"]
        _wait_status(c, tid, "running")
        pr = c.post(f"/api/tasks/{tid}/cancel", headers=_headers())
        assert pr.status_code == 200, pr.text
        assert spawn.last_proc.killed is True
        assert c.get(f"/api/tasks/{tid}", headers=_headers()).json()["status"] == "cancelled"


async def test_cline_crash_path_kills_process_tree():
    """stdout.read 抛未预期异常（管道崩溃）：先终止子进程树再抛出，防孤儿残留。"""
    proc = FakeProc(events=[], rc=1)

    class _CrashRead:
        def __init__(self, inner):
            self._inner = inner

        async def read(self, n=-1):
            raise RuntimeError("pipe exploded")

    class _CrashSpawn:
        def __init__(self):
            self.calls = []

        async def __call__(self, cmd, cwd, env=None):
            self.calls.append((cmd, cwd, env))
            proc.stdout = _CrashRead(proc.stdout)
            return proc

    spawn = _CrashSpawn()
    adapter = ClineAdapter(cli="cline", spawn=spawn)
    task, run, hooks, _e, _b = _ctx(task_id="T48crash")
    with pytest.raises(RuntimeError):
        await adapter.execute(task, run, None, hooks)
    assert proc.killed is True


# ---------------------------------------------------------------------------
# resume 语义（headless 限制）/ 副作用台账 / 能力面 / 核对
# ---------------------------------------------------------------------------

async def test_cline_resume_note_starts_new_session_without_id():
    """cline 3.0.77 headless 无法 --id resume（强制 interactive，无 TTY 拒绝）：
    每个 Run 均为新会话（不带 --id）；resume_note 注入 prompt。"""
    spawn = FakeSpawn(events=_cline_events())
    adapter = ClineAdapter(cli="cline", spawn=spawn)
    task, run, hooks, _e, _b = _ctx(task_id="T48resume")
    task["engine_thread_id"] = CONV
    await adapter.execute(task, run, CONV, hooks, resume_note="继续第二步")
    cmd = spawn.calls[0]["cmd"]
    assert "--id" not in cmd  # 不发明 resume 调用形态
    prompt = cmd[-1]
    assert "只回复一个词 OK" in prompt and "[恢复备注] 继续第二步" in prompt


async def test_cline_tool_calls_recorded_in_side_effect_ledger():
    """工具调用意图入副作用台账（content_start 含 input；进程被杀也留尝试记录）；
    submit_and_exit 为完成信号不记。"""
    tool_start = json.dumps({
        "ts": "x", "type": "agent_event",
        "event": {"type": "content_start", "contentType": "tool",
                  "toolName": "editor", "toolCallId": "tc1",
                  "input": {"path": "C:/ws/probe.txt", "new_text": "hi"},
                  "conversationId": CONV}})
    submit = json.dumps({
        "ts": "x", "type": "agent_event",
        "event": {"type": "content_start", "contentType": "tool",
                  "toolName": "submit_and_exit", "toolCallId": "tc2",
                  "input": {"summary": "done"}, "conversationId": CONV}})
    events = [json.dumps({"ts": "x", "type": "hook_event",
                          "hookEventName": "agent_start", "taskId": CONV})]
    events += [tool_start, submit] + _cline_events()[1:]
    spawn = FakeSpawn(events=events)
    adapter = ClineAdapter(cli="cline", spawn=spawn)
    task, run, hooks, effects, _b = _ctx(task_id="T48ledger")
    await adapter.execute(task, run, None, hooks)
    assert any(e["kind"] == "cline_tool_editor" and e["path"] == "C:/ws/probe.txt"
               for e in effects)
    assert not any("submit_and_exit" in e["kind"] for e in effects)


async def test_cline_run_result_text_is_authoritative():
    """run_result.text = 权威最终回复（覆盖 done.text）；run_result.text 为空
    时回落 done.text（契约：模块 docstring「输出」节）。"""
    def _ev(final: str, done: str) -> list[str]:
        return [
            json.dumps({"ts": "x", "type": "hook_event",
                        "hookEventName": "agent_start", "taskId": CONV}),
            json.dumps({"ts": "x", "type": "agent_event",
                        "event": {"type": "done", "reason": "completed",
                                  "text": done, "conversationId": CONV}}),
            json.dumps({"ts": "x", "type": "run_result",
                        "finishReason": "completed", "text": final}),
        ]

    spawn = FakeSpawn(events=_ev("FINAL_TEXT", "DONE_TEXT"))
    adapter = ClineAdapter(cli="cline", spawn=spawn)
    task, run, hooks, _e, _b = _ctx(task_id="T48final")
    assert await adapter.execute(task, run, None, hooks) == "FINAL_TEXT"

    spawn2 = FakeSpawn(events=_ev("", "DONE_TEXT2"))
    adapter2 = ClineAdapter(cli="cline", spawn=spawn2)
    task2, run2, hooks2, _e2, _b2 = _ctx(task_id="T48fallback")
    assert await adapter2.execute(task2, run2, None, hooks2) == "DONE_TEXT2"


async def test_cline_reconcile_running_unsafe():
    """子进程无法跨服务重启存活 → 保守判不安全（同 codex，不盲目重试）。"""
    adapter = ClineAdapter(cli="cline")
    out = await adapter.reconcile_running({"task_id": "T"}, {"run_id": "R"}, CONV)
    assert out["safe"] is False and out["result"] is None and out["detail"]


def test_cline_capabilities_and_ensure_thread():
    """能力面如实上报（无 --agent/profile 面 → 双 False）；
    ensure_thread：已有绑定沿用，新任务 None（执行中 thread_bound 上报）。"""
    adapter = ClineAdapter(cli="cline")
    caps = adapter.capabilities()
    assert caps["agent_discovery"] is False
    assert caps["direct_profile_invocation"] is False

    async def _ensure():
        task_new = {"task_id": "T", "engine_thread_id": None}
        assert await adapter.ensure_thread(task_new, {"run_id": "R"}, None) is None
        task_bound = {"task_id": "T", "engine_thread_id": CONV}
        assert await adapter.ensure_thread(task_bound, {"run_id": "R"}, None) == CONV

    asyncio.run(_ensure())


# ---------------------------------------------------------------------------
# 传输层决策（node 直解 resolver 优先 / cmd /c shim 兜底）
# ---------------------------------------------------------------------------

def test_shim_safe_prompt_collapses_newlines():
    """cmd /c shim 传输限制（实测：换行被 cmd 拆分，多行 prompt 仅首行到达）：
    换行折叠为单空格，内容保留。"""
    assert _shim_safe_prompt("a\r\nb\nc") == "a b c"
    assert _shim_safe_prompt("plain ok") == "plain ok"


def test_resolve_launch_non_shim_used_directly():
    """非 shim（直接 exe / Unix shebang 脚本）→ 原样使用（POSIX 常态传输形态：
    npm 在 POSIX 装的 shim 即脚本本身，无 .cmd 批次伪影）。"""
    base = os.path.abspath(os.path.join("tests", "tmp_workspace", "cline_launch"))
    os.makedirs(base, exist_ok=True)
    fake_exe = os.path.join(base, "cline.exe")
    Path(fake_exe).write_text("", encoding="utf-8")
    which_exe = {"cline": fake_exe}
    prefix, shim_mode = ClineAdapter(
        cli="cline", which=lambda n: which_exe.get(n))._resolve_launch()
    assert prefix == [fake_exe] and shim_mode is False


@pytest.mark.skipif(sys.platform != "win32",
                    reason="Windows npm shim（.cmd）传输决策；POSIX 无 cmd /c shim 场景"
                           "（同 codex T18 平台门控先例）")
def test_resolve_launch_prefers_node_resolver_then_cmd_shim():
    """Windows .cmd shim：node + npm resolver 在位 → node 直解（绕过 cmd 拆换行）；
    node/resolver 缺席 → cmd /c 兜底（shim_mode=True）。"""
    base = os.path.abspath(os.path.join("tests", "tmp_workspace", "cline_launch"))
    npm = os.path.join(base, "npm")
    pkg_bin = os.path.join(npm, "node_modules", "cline", "bin")
    os.makedirs(pkg_bin, exist_ok=True)
    shim = os.path.join(npm, "cline.CMD")
    Path(shim).write_text("@echo off\r\n", encoding="utf-8")
    resolver = os.path.join(pkg_bin, "cline")
    Path(resolver).write_text("// npm resolver stub\n", encoding="utf-8")
    fake_node = os.path.join(base, "node.exe")
    Path(fake_node).write_text("", encoding="utf-8")

    # node + resolver 在位 → node 直解
    which = {"cline": shim, "node": fake_node}
    prefix, shim_mode = ClineAdapter(cli="cline",
                                     which=lambda n: which.get(n))._resolve_launch()
    assert prefix == [fake_node, resolver] and shim_mode is False

    # node 缺席 → cmd /c 兜底
    which_no_node = {"cline": shim}
    prefix2, shim_mode2 = ClineAdapter(
        cli="cline", which=lambda n: which_no_node.get(n))._resolve_launch()
    assert shim_mode2 is True
    assert prefix2[0] == (os.environ.get("ComSpec") or "cmd.exe") and prefix2[1] == "/c"
    assert prefix2[2] == shim


def test_resolve_launch_cli_missing_raises():
    adapter = ClineAdapter(cli="ld-no-such-cline", which=lambda n: None)
    with pytest.raises(EngineError) as ei:
        adapter._resolve_launch()
    assert "缺席" in str(ei.value)


# ---------------------------------------------------------------------------
# 真 CLI 冒烟（#48 验收；缺席则 skip）
# ---------------------------------------------------------------------------

@pytest.mark.skipif(shutil.which("cline") is None,
                    reason="cline CLI 缺席，跳过真机冒烟")
async def test_cline_real_cli_smoke_when_available():
    """真 CLI 冒烟（#48 验收①）：adapter 层直接调用（不经服务进程），
    workspace 自建临时目录；确认能执行出最终回复 + 会话 id 上报。"""
    ws = os.path.abspath(os.path.join("tests", "tmp_workspace", "cline_smoke_ws"))
    os.makedirs(ws, exist_ok=True)
    adapter = ClineAdapter(cli="cline")  # 默认 spawn → 真实子进程
    task, run, hooks, _effects, bound = _ctx(
        task_id="T48smoke", ws=ws, instruction="只回复一个词 OK")
    result = await adapter.execute(task, run, None, hooks)
    assert "OK" in result, result
    assert bound and bound[0].startswith("conv_"), bound


@pytest.mark.skipif(shutil.which("cline") is None,
                    reason="cline CLI 缺席，跳过真机 API 冒烟")
def test_cline_real_api_smoke_when_available():
    """真 CLI API 冒烟（#48 验收①）：提交 engine="cline" 任务 → 执行出最终回复。"""
    settings = _settings("cline-smoke-api")
    with TestClient(create_app(settings, {"cline": ClineAdapter(cli="cline")})) as c:
        r = c.post("/api/tasks",
                   json={"instruction": "只回复一个词 OK", "engine": "cline"},
                   headers=_headers())
        assert r.status_code == 201, r.text
        t = _wait_terminal(c, r.json()["task_id"], timeout=180)
        assert t["status"] == "reported", t["status"]
        assert "OK" in (t["result"] or "")
        assert t["engine_thread_id"]
