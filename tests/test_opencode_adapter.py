"""#49：opencode run 子进程适配器（spawn 注入单测 + 显式开启的真 CLI 冒烟）。

测试纪律（照 codex 适配器注入式模式）：
- 假 spawn 注入（FakeProc/FakeSpawn）：结果解析、thread 上报、取消终止、
  非零退出 → EngineError；不碰真进程；
- 临时目录 os.makedirs 自建（本机 pytest 禁用 tmp_path / tempfile.mkdtemp）；
- 真 CLI 冒烟默认 skip：真实调用消耗引擎配额/网络，仅 LD_OPENCODE_SMOKE=1
  且 opencode 在位时执行一次（#49 验收①证据采集方式，不进默认套件）。
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import time

import pytest
from fastapi.testclient import TestClient

from app.adapters.base import EngineError, RunHooks
from app.adapters.opencode import OpenCodeAdapter
from app.adapters.registry import DEFAULT_ENGINE_SPECS, EngineContext, EngineRegistry
from app.main import create_app
from tests.fakes import FakeEngine
from tests.test_api_skeleton import _headers, _settings, _wait_terminal


class FakeStdin:
    def __init__(self) -> None:
        self.data = b""

    def write(self, chunk: bytes) -> None:
        self.data += chunk

    async def drain(self) -> None:
        pass

    async def close(self) -> None:
        pass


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
    """模拟 opencode 子进程（duck-typed，同 codex 测试形态）：JSONL 事件流 +
    可注入退出码/阻塞 stdout。"""

    def __init__(self, events: list[str], rc: int = 0, stderr: str = "",
                 block_stdout: bool = False) -> None:
        self._lines = [e.encode("utf-8") + b"\n" for e in events]
        self.returncode = rc
        self._stderr = stderr.encode("utf-8")
        self._block = block_stdout
        self._block_event = asyncio.Event()
        self.killed = False
        self.stdin = FakeStdin()
        self.stdout = self
        self.stderr = FakeStderr(self._stderr)
        self.pid = 42424

    async def read(self, n: int = -1) -> bytes:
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


def _opencode_events(session: str = "ses_TEST49",
                     result: str = "done opencode") -> list[str]:
    """实测契约形态的 NDJSON 事件流（opencode run --format json）。"""
    return [
        json.dumps({"type": "step_start", "timestamp": 1, "sessionID": session,
                    "part": {"type": "step-start", "sessionID": session}}),
        json.dumps({"type": "tool_use", "timestamp": 2, "sessionID": session,
                    "part": {"type": "tool", "tool": "bash", "callID": "call_1",
                             "state": {"status": "completed",
                                       "input": {"command": "echo hi"},
                                       "output": "hi\n", "exit": 0}}}),
        json.dumps({"type": "text", "timestamp": 3, "sessionID": session,
                    "part": {"type": "text", "text": result,
                             "time": {"start": 3, "end": 3}}}),
        json.dumps({"type": "step_finish", "timestamp": 4, "sessionID": session,
                    "part": {"type": "step-finish", "reason": "stop"}}),
    ]


def _wait_status(c: TestClient, tid: str, want: str, timeout: float = 15.0) -> dict:
    deadline = time.time() + timeout
    cur: dict = {}
    while time.time() < deadline:
        cur = c.get(f"/api/tasks/{tid}", headers=_headers()).json()
        if cur["status"] == want:
            return cur
        time.sleep(0.1)
    raise AssertionError(f"task {tid} 未在 {timeout}s 内到 {want}: {cur.get('status')}")


def _ctx(task_id: str, ws: str, run_id: str):
    task = {"task_id": task_id, "workspace": ws, "instruction": "hi",
            "engine_thread_id": None, "writes_authorized": False}
    run = {"run_id": run_id}
    effects: list[dict] = []
    threads: list[str] = []

    class _Dispatcher:
        async def thread_bound(self, tid, thread_id):
            threads.append(thread_id)
            task["engine_thread_id"] = thread_id

        async def record_side_effect(self, rid, kind, detail, path=None):
            effects.append({"kind": kind, "detail": detail, "path": path})

    return task, run, RunHooks(task, run, _Dispatcher()), effects, threads


# ---------------------------------------------------------------------------
# 提交生命周期：结果解析 + thread 上报 + 台账 + 命令形态
# ---------------------------------------------------------------------------

def test_opencode_submit_lifecycle_thread_ledger_cmd():
    spawn = FakeSpawn(events=_opencode_events())
    adapter = OpenCodeAdapter(cli="opencode", spawn=spawn)
    settings = _settings("opencode-basic")
    with TestClient(create_app(settings, {"opencode": adapter})) as c:
        r = c.post("/api/tasks",
                   json={"instruction": "只回复一个词：OK", "engine": "opencode"},
                   headers=_headers())
        assert r.status_code == 201
        t = _wait_terminal(c, r.json()["task_id"])
        assert t["status"] == "reported"
        assert t["engine_thread_id"] == "ses_TEST49"        # thread 建后立即写库
        assert "done opencode" in (t["result"] or "")
        assert t["workspace"] and os.path.isdir(t["workspace"])  # 每任务 workspace
        cmd = spawn.calls[0]["cmd"]
        assert cmd == ["opencode", "run", "--format", "json"]  # 新任务：无 --session/--auto
        assert spawn.calls[0]["cwd"] == t["workspace"]
        assert spawn.last_proc.stdin.data.decode("utf-8") == "只回复一个词：OK"
        assert any(e["kind"] == "bash" for e in t["runs"][0]["side_effects"])


def test_opencode_followup_resumes_with_session():
    spawn = FakeSpawn(events=_opencode_events())
    adapter = OpenCodeAdapter(cli="opencode", spawn=spawn)
    settings = _settings("opencode-followup")
    with TestClient(create_app(settings, {"opencode": adapter})) as c:
        r = c.post("/api/tasks", json={"instruction": "第一步", "engine": "opencode"},
                   headers=_headers())
        tid = r.json()["task_id"]
        _wait_terminal(c, tid)
        r2 = c.post(f"/api/tasks/{tid}/followup", json={"instruction": "第二步"},
                    headers=_headers())
        assert r2.status_code == 200
        _wait_terminal(c, tid)
        assert len(spawn.calls) == 2
        cmd2 = spawn.calls[1]["cmd"]
        assert cmd2 == ["opencode", "run", "--format", "json",
                        "--session", "ses_TEST49"]
        assert spawn.last_proc.stdin.data.decode("utf-8") == "第二步"


def test_opencode_writes_authorized_adds_auto():
    """安全基线：缺省无 --auto（CLI 自动拒绝待审批权限=保守）；
    writes_authorized 才加 --auto 放开写授权。"""
    settings = _settings("opencode-write")
    spawn_default = FakeSpawn(events=_opencode_events())
    with TestClient(create_app(settings, {"opencode": OpenCodeAdapter(
            cli="opencode", spawn=spawn_default)})) as c:
        r = c.post("/api/tasks", json={"instruction": "只看不改", "engine": "opencode"},
                   headers=_headers())
        _wait_terminal(c, r.json()["task_id"])
        assert "--auto" not in spawn_default.calls[0]["cmd"]

    spawn_write = FakeSpawn(events=_opencode_events())
    settings2 = _settings("opencode-write2")
    with TestClient(create_app(settings2, {"opencode": OpenCodeAdapter(
            cli="opencode", spawn=spawn_write)})) as c:
        r = c.post("/api/tasks",
                   json={"instruction": "改文件", "engine": "opencode",
                         "writes_authorized": True},
                   headers=_headers())
        assert r.json()["writes_authorized"] is True
        _wait_terminal(c, r.json()["task_id"])
        assert "--auto" in spawn_write.calls[0]["cmd"]


# ---------------------------------------------------------------------------
# 失败路径：非零退出 / error 事件 / CLI 缺席 / 非默认 profile
# ---------------------------------------------------------------------------

def test_opencode_nonzero_exit_failed_with_stderr():
    spawn = FakeSpawn(events=[], rc=1, stderr="boom: 模型不可用")
    adapter = OpenCodeAdapter(cli="opencode", spawn=spawn)
    fake = FakeEngine()
    settings = _settings("opencode-boom")
    with TestClient(create_app(settings, {"opencode": adapter, "fake": fake})) as c:
        rc = c.post("/api/tasks", json={"instruction": "x", "engine": "opencode"},
                    headers=_headers())
        rf = c.post("/api/tasks", json={"instruction": "y", "engine": "fake"},
                    headers=_headers())
        tc = _wait_terminal(c, rc.json()["task_id"], want=("failed",))
        err = tc["runs"][0]["error"] or ""
        assert "opencode 退出码 1" in err and "boom: 模型不可用" in err
        assert _wait_terminal(c, rf.json()["task_id"])["status"] == "reported"


def test_opencode_error_event_fails_run():
    """NDJSON error 事件（error.data.message）→ EngineError，不静默当成功。"""
    events = [
        json.dumps({"type": "step_start", "timestamp": 1, "sessionID": "ses_ERR",
                    "part": {"type": "step-start"}}),
        json.dumps({"type": "error", "timestamp": 2, "sessionID": "ses_ERR",
                    "error": {"name": "APIError",
                              "data": {"message": "Rate limit exceeded"}}}),
    ]
    spawn = FakeSpawn(events=events, rc=1, stderr="")
    adapter = OpenCodeAdapter(cli="opencode", spawn=spawn)
    settings = _settings("opencode-err")
    with TestClient(create_app(settings, {"opencode": adapter})) as c:
        r = c.post("/api/tasks", json={"instruction": "x", "engine": "opencode"},
                   headers=_headers())
        t = _wait_terminal(c, r.json()["task_id"], want=("failed",))
        assert "Rate limit exceeded" in (t["runs"][0]["error"] or "")


def test_opencode_cli_missing_fails_run_only():
    adapter = OpenCodeAdapter(cli="ld-no-such-cli")  # 默认 spawn → shutil.which 守卫
    fake = FakeEngine()
    settings = _settings("opencode-missing")
    with TestClient(create_app(settings, {"opencode": adapter, "fake": fake})) as c:
        rc = c.post("/api/tasks", json={"instruction": "x", "engine": "opencode"},
                    headers=_headers())
        rf = c.post("/api/tasks", json={"instruction": "y", "engine": "fake"},
                    headers=_headers())
        tc = _wait_terminal(c, rc.json()["task_id"], want=("failed",))
        assert "缺席" in (tc["runs"][0]["error"] or "")
        assert _wait_terminal(c, rf.json()["task_id"])["status"] == "reported"


async def test_opencode_non_default_profile_explicit_failure():
    """能力面 direct_profile_invocation=False：非默认 profile 显式 EngineError，
    绝不静默回退 default agent（上游 run.ts 对不存在 agent 会静默回退）。"""
    spawn = FakeSpawn(events=_opencode_events())
    adapter = OpenCodeAdapter(cli="opencode", spawn=spawn)
    ws = os.path.join("tests", "tmp_workspace", "opencode_profile")
    os.makedirs(ws, exist_ok=True)
    task, run, hooks, _fx, _th = _ctx("Tprof", ws, "Rprof")
    task["engine_profile_id"] = "worker"
    with pytest.raises(EngineError):
        await adapter.execute(task, run, None, hooks)
    assert spawn.calls == []  # 显式拒绝发生在 spawn 之前


async def test_opencode_reconcile_never_safe():
    """重启核对：子进程无法跨服务重启存活 → 保守判不安全（同 codex）。"""
    adapter = OpenCodeAdapter(cli="opencode")
    out = await adapter.reconcile_running({"task_id": "T"}, {"run_id": "R"},
                                          "ses_X")
    assert out["safe"] is False
    assert out["result"] is None


# ---------------------------------------------------------------------------
# 取消 / 崩溃路径：杀进程树，无孤儿
# ---------------------------------------------------------------------------

def test_opencode_cancel_kills_subprocess():
    spawn = FakeSpawn(events=_opencode_events(), block_stdout=True)
    adapter = OpenCodeAdapter(cli="opencode", spawn=spawn)
    settings = _settings("opencode-cancel")
    with TestClient(create_app(settings, {"opencode": adapter})) as c:
        r = c.post("/api/tasks", json={"instruction": "很慢的任务",
                                       "engine": "opencode"},
                   headers=_headers())
        tid = r.json()["task_id"]
        _wait_status(c, tid, "running")
        pr = c.post(f"/api/tasks/{tid}/cancel", headers=_headers())
        assert pr.status_code == 200, pr.text
        assert spawn.last_proc.killed is True
        assert c.get(f"/api/tasks/{tid}",
                     headers=_headers()).json()["status"] == "cancelled"


async def test_opencode_crash_path_kills_process_tree():
    """stdout.read 抛未预期异常（模拟管道崩溃）：先终止子进程树再抛出，防孤儿。"""
    proc = FakeProc([], rc=1)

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
    adapter = OpenCodeAdapter(cli="opencode", spawn=spawn)
    ws = os.path.join("tests", "tmp_workspace", "opencode_crash")
    os.makedirs(ws, exist_ok=True)
    task, run, hooks, _fx, _th = _ctx("Tcrash", ws, "Rcrash")
    with pytest.raises(RuntimeError):
        await adapter.execute(task, run, None, hooks)
    assert proc.killed is True


# ---------------------------------------------------------------------------
# 解析细节：多 text 段拼接 / 非 JSON 行跳过 / 长行免疫
# ---------------------------------------------------------------------------

async def test_opencode_multi_text_parts_joined_and_noise_skipped():
    """多个 text 段按序拼接；非 JSON 行（权限告警等诊断输出）跳过不崩。"""
    events = [
        "! permission requested: edit (*); auto-rejecting",  # 非 JSON 诊断行
        json.dumps({"type": "step_start", "sessionID": "ses_MUL",
                    "part": {"type": "step-start"}}),
        json.dumps({"type": "text", "sessionID": "ses_MUL",
                    "part": {"type": "text", "text": "第一段"}}),
        json.dumps({"type": "text", "sessionID": "ses_MUL",
                    "part": {"type": "text", "text": "  "}}),  # 空白段跳过
        json.dumps({"type": "text", "sessionID": "ses_MUL",
                    "part": {"type": "text", "text": "第二段"}}),
        json.dumps({"type": "step_finish", "sessionID": "ses_MUL",
                    "part": {"type": "step-finish", "reason": "stop"}}),
    ]
    spawn = FakeSpawn(events=events)
    adapter = OpenCodeAdapter(cli="opencode", spawn=spawn)
    ws = os.path.join("tests", "tmp_workspace", "opencode_mul")
    os.makedirs(ws, exist_ok=True)
    task, run, hooks, _fx, threads = _ctx("Tmul", ws, "Rmul")
    result = await adapter.execute(task, run, None, hooks)
    assert result == "第一段\n第二段"
    assert threads == ["ses_MUL"]


async def test_opencode_long_event_line_survives_chunked_read():
    """128 KiB text 段经分块 read（64 KiB 块）：自组行缓冲不丢不裂（同 codex 票 11）。"""
    big = "x" * 131072
    events = [
        json.dumps({"type": "text", "sessionID": "ses_BIG",
                    "part": {"type": "text", "text": big}}),
    ]
    spawn = FakeSpawn(events=events)
    adapter = OpenCodeAdapter(cli="opencode", spawn=spawn)
    ws = os.path.join("tests", "tmp_workspace", "opencode_big")
    os.makedirs(ws, exist_ok=True)
    task, run, hooks, _fx, _th = _ctx("Tbig", ws, "Rbig")
    result = await adapter.execute(task, run, None, hooks)
    assert result == big


# ---------------------------------------------------------------------------
# registry 接线（#47 规格表）：opencode 缺席不注册不报错；在位 → OpenCodeAdapter
# ---------------------------------------------------------------------------

class _Spy:
    def __init__(self, absent: set[str]) -> None:
        self._absent = absent

    def which(self, cmd: str) -> str | None:
        return None if cmd in self._absent else cmd

    def find_spec(self, name):
        return object()


def _reg_ctx() -> EngineContext:
    """DEFAULT_ENGINE_SPECS 走真实构造器：jarvis 需要 checkpoints_db 路径
    （JarvisAdapter 构造仅存路径，不触盘）。"""
    return EngineContext(codex_cli="codex",
                         checkpoints_db=os.path.join(
                             "tests", "tmp_workspace", "reg_opencode_jarvis.db"))


def test_registry_opencode_absent_not_registered_no_raise():
    """#49 验收②：opencode 缺席 → 不注册、无异常（其余引擎照常装配）。"""
    reg = EngineRegistry(DEFAULT_ENGINE_SPECS, which=_Spy({"opencode"}).which,
                         find_spec=_Spy(set()).find_spec)
    engines = reg.assemble(_reg_ctx())  # 不抛
    assert "opencode" not in engines
    assert set(engines) == {"codex", "jarvis", "cline"}  # cline 已接入（#48）照常注册


def test_registry_opencode_present_registers_adapter():
    """#49 验收①：opencode 在位 → 注册表构造出 OpenCodeAdapter。"""
    reg = EngineRegistry(DEFAULT_ENGINE_SPECS, which=_Spy(set()).which,
                         find_spec=_Spy(set()).find_spec)
    engines = reg.assemble(_reg_ctx())
    assert isinstance(engines["opencode"], OpenCodeAdapter)


# ---------------------------------------------------------------------------
# 真 CLI 冒烟（#49 验收①）：adapter 层直接调用，不经服务进程；
# 真实调用消耗配额/网络 → 仅 LD_OPENCODE_SMOKE=1 时执行，默认 skip
# ---------------------------------------------------------------------------

async def test_opencode_real_cli_smoke_when_enabled():
    if os.environ.get("LD_OPENCODE_SMOKE") != "1":
        pytest.skip("LD_OPENCODE_SMOKE != 1：真机冒烟消耗引擎配额，默认不进套件")
    if shutil.which("opencode") is None:
        pytest.skip("opencode CLI 缺席，跳过真机冒烟")
    ws = os.path.abspath(os.path.join("tests", "tmp_workspace", "opencode_smoke_ws"))
    os.makedirs(ws, exist_ok=True)
    adapter = OpenCodeAdapter(cli="opencode")  # 默认 spawn → 真子进程
    task = {"task_id": "SMOKE49", "workspace": ws,
            "instruction": "只回复一个词：OK", "engine_thread_id": None,
            "writes_authorized": False}
    run = {"run_id": "RSMOKE49"}
    threads: list[str] = []

    class _Dispatcher:
        async def thread_bound(self, tid, thread_id):
            threads.append(thread_id)

        async def record_side_effect(self, rid, kind, detail, path=None):
            pass

    result = await adapter.execute(task, run, None, RunHooks(task, run, _Dispatcher()))
    print(f"\n[SMOKE] session={threads} result={result!r}")
    assert "OK" in result
    assert threads and threads[0].startswith("ses_")
