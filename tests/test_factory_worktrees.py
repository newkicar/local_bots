"""T07 Worktree 模块测试（Windows 感知 worktree 生命周期）。

接缝：WorktreeManager 对 GitRunner 协议注入 FakeGitRunner（队列 + argv 形状断言），
对 FactoryStore 注入真实 SQLite 台账（tests/tmp_workspace/，禁用 tmp_path）。
SubprocessGitRunner 默认冒烟：git 缺失或 spawn 被沙箱拦截时 skip（同 T06 gh 冒烟约定）。
"""
import asyncio
import os
import shutil
from pathlib import Path

import pytest

from app.factory.store import FactoryStore
from app.factory.worktrees import (
    GitResult,
    PathConflictError,
    SubprocessGitRunner,
    WorktreeBusyError,
    WorktreeError,
    WorktreeManager,
    canonicalize_windows_path,
    parse_worktree_list,
)

BASE = Path(__file__).parent / "tmp_workspace" / "factory_worktrees"

CLONE = r"C:\repo\local-dots-factory-test"
ISSUE = "ISS-demo0001"
BRANCH = "factory/issue-42"
BASE_REF = "origin/master"
CP = canonicalize_windows_path(r"C:\wt\w1")


# ---------- fake runner ----------

def _list_result(entries):
    """entries: list of (path, head, branch|None|'bare'|'detached') -> porcelain 文本。"""
    blocks = []
    for path, head, branch in entries:
        if branch is None:
            continue
        if branch == "detached":
            lines = [f"worktree {path}", f"HEAD {head}", "detached"]
        elif branch == "bare":
            lines = [f"worktree {path}", "bare"]
        else:
            lines = [f"worktree {path}", f"HEAD {head}", f"branch refs/heads/{branch}"]
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


class FakeGitRunner:
    """按 argv 分派队列；无队列时返回成功默认值；记录全部调用。"""

    def __init__(self, queues=None):
        self.queues = queues or {}
        self.calls = []  # list of tuple(args)

    def _key(self, args):
        if args[0] != "-C":
            return None
        verb = args[2]
        sub = args[3] if len(args) > 3 else None
        return f"{verb} {sub}" if sub else verb

    async def run(self, args, *, timeout=120.0):
        args = tuple(args)
        self.calls.append(args)
        key = self._key(args)
        if key and self.queues.get(key):
            return self.queues[key].pop(0)
        return GitResult(True, 0, "", "")


# ---------- S1 canonicalize ----------

def test_canonicalize_case_fold_and_dots():
    a = canonicalize_windows_path(r"C:\Wt\..\.\\WT\w1")
    b = canonicalize_windows_path(r"c:\wt\w1")
    assert a == b
    assert a.endswith(r"\wt\w1")


def test_canonicalize_chinese_space_kept():
    p = canonicalize_windows_path(r"D:\数据 工厂\项目 甲")
    assert p.endswith(r"\数据 工厂\项目 甲")


def test_canonicalize_different_drive_or_dir():
    assert canonicalize_windows_path(r"C:\x\y") != canonicalize_windows_path(r"D:\x\y")
    assert canonicalize_windows_path(r"C:\x\w1") != canonicalize_windows_path(r"C:\x\w2")


# ---------- S2 create 正常 ----------

@pytest.fixture
def fake():
    return FakeGitRunner()


@pytest.fixture
async def store():
    os.makedirs(BASE, exist_ok=True)
    db_path = BASE / "factory.db"
    if db_path.exists():
        db_path.unlink()
    st = FactoryStore(str(db_path))
    await st.init()
    yield st
    await st.close()



async def test_create_happy_path(fake, store):
    fake.queues = {"worktree list": [GitResult(True, 0, _list_result([]), "")]}
    m = WorktreeManager(store, fake)
    rec = await m.create(ISSUE, BRANCH, r"C:\wt\w1", BASE_REF, CLONE)
    add_calls = [c for c in fake.calls if c[2:4] == ("worktree", "add")]
    assert len(add_calls) == 1
    assert add_calls[0] == ("-C", CLONE, "worktree", "add", "-b", BRANCH, CP, BASE_REF)
    assert rec["path"] == CP
    assert rec["state"] == "ready"
    ev = await store.events("worktree", rec["worktree_id"])
    assert [e["to_state"] for e in ev] == ["created", "ready"]
    assert await store.lease_holder(f"wt:{ISSUE}") is None
    lists = [c for c in fake.calls if c[2:4] == ("worktree", "list")]
    assert lists == [("-C", CLONE, "worktree", "list", "--porcelain")]


# ---------- S3 并发双开 ----------

async def test_concurrent_create_single_winner(store):
    fake = FakeGitRunner({"worktree list": [GitResult(True, 0, _list_result([]), "")] * 4})
    a = WorktreeManager(store, fake, holder="A")
    b = WorktreeManager(store, fake, holder="B")
    results = await asyncio.gather(
        a.create(ISSUE, BRANCH, r"C:\wt\w1", BASE_REF, CLONE),
        b.create(ISSUE, BRANCH, r"C:\wt\w1", BASE_REF, CLONE),
        return_exceptions=True,
    )
    busy = [r for r in results if isinstance(r, WorktreeBusyError)]
    ok = [r for r in results if isinstance(r, dict)]
    assert len(ok) == 1
    assert len(busy) == 1
    adds = [c for c in fake.calls if c[2:4] == ("worktree", "add")]
    assert len(adds) == 1
    lists = [c for c in fake.calls if c[2:4] == ("worktree", "list")]
    assert lists and all(lst == ("-C", CLONE, "worktree", "list", "--porcelain") for lst in lists)


# ---------- S4 幂等接管 ----------

async def test_create_idempotent_takeover(fake, store):
    fake.queues = {
        "worktree list": [
            GitResult(True, 0, _list_result([]), ""),
            GitResult(True, 0, _list_result([(CP, "abc123", BRANCH)]), ""),
        ],
        "worktree add": [GitResult(True, 0, "", "")],
    }
    m = WorktreeManager(store, fake)
    row1 = await m.create(ISSUE, BRANCH, r"C:\wt\w1", BASE_REF, CLONE)
    row2 = await m.create(ISSUE, BRANCH, r"c:\WT\W1", BASE_REF, CLONE)
    adds = [c for c in fake.calls if c[2:4] == ("worktree", "add")]
    assert len(adds) == 1
    assert row1["worktree_id"] == row2["worktree_id"]
    ev = await store.events("worktree", row1["worktree_id"])
    assert [e["to_state"] for e in ev] == ["created", "ready"]


# ---------- S5 add 失败清理 ----------

async def test_create_add_failure_cleanup(fake, store):
    fake.queues = {
        "worktree list": [GitResult(True, 0, _list_result([]), "")],
        "worktree add": [GitResult(False, 1, "", "fatal: 'C:/wt/w1' already exists")],
        "worktree remove": [GitResult(True, 0, "", "")],
        "worktree prune": [GitResult(True, 0, "", "")],
        "branch -D": [GitResult(True, 0, "", "")],
    }
    m = WorktreeManager(store, fake)
    with pytest.raises(WorktreeError) as exc:
        await m.create(ISSUE, BRANCH, r"C:\wt\w1", BASE_REF, CLONE)
    assert "already exists" in str(exc.value)
    seq = [c[2:4] for c in fake.calls if c[0] == "-C"]
    assert ("worktree", "add") in seq
    rem = next(c for c in fake.calls if c[2:4] == ("worktree", "remove"))
    assert "--force" not in rem
    assert ("worktree", "prune") in seq
    assert ("branch", "-D") in seq
    branch_rm = next(c for c in fake.calls if c[2:4] == ("branch", "-D"))
    assert branch_rm == ("-C", CLONE, "branch", "-D", BRANCH)
    assert await store.list_worktrees(ISSUE) == []
    ev = await store.events("worktree", ISSUE)
    tail = ev[-1]
    assert tail["to_state"] == "failed"
    assert tail["result"] and "already exists" in tail["result"]
    assert await store.lease_holder(f"wt:{ISSUE}") is None


# ---------- S6 路径冲突 ----------

async def test_create_placeholder_dir_conflict(fake, store):
    occ = BASE / "occ_dir"
    os.makedirs(occ, exist_ok=True)
    m = WorktreeManager(store, fake)
    with pytest.raises(PathConflictError):
        await m.create(ISSUE, BRANCH, str(occ), BASE_REF, CLONE)
    assert [c for c in fake.calls if c[2:4] == ("worktree", "add")] == []


async def test_create_junction_conflict(fake, store, monkeypatch):
    junc = str(BASE / "junc")
    def fake_islink(p):
        return str(p) == junc
    monkeypatch.setattr(os.path, "islink", fake_islink)
    m = WorktreeManager(store, fake)
    with pytest.raises(PathConflictError) as exc:
        await m.create(ISSUE, BRANCH, junc, BASE_REF, CLONE)
    msg = str(exc.value).lower()
    assert "junction" in msg or "symlink" in msg


# ---------- S7 remove ----------

async def test_remove_success(fake, store):
    fake.queues = {
        "worktree list": [GitResult(True, 0, _list_result([(CP, "abc123", BRANCH)]), "")],
        "worktree remove": [GitResult(True, 0, "", "")],
    }
    m = WorktreeManager(store, fake)
    # 先建台账记录
    await store.record_worktree(ISSUE, CP, BRANCH, idem_key="t07-t")
    await store.set_worktree_state(ISSUE, CP, "ready", idem_key="t07-t2")
    out = await m.remove(ISSUE, CP, CLONE)
    assert out["state"] == "removed"
    rem = next(c for c in fake.calls if c[2:4] == ("worktree", "remove"))
    assert "--force" not in rem


async def test_remove_dirty_failure_records_cleanup_pending(fake, store):
    fake.queues = {
        "worktree list": [GitResult(True, 0, _list_result([(CP, "abc123", BRANCH)]), "")],
        "worktree remove": [GitResult(False, 1, "", "directory not empty")],
    }
    m = WorktreeManager(store, fake)
    await store.record_worktree(ISSUE, CP, BRANCH, idem_key="t07-r1")
    await store.set_worktree_state(ISSUE, CP, "ready", idem_key="t07-r2")
    with pytest.raises(WorktreeError):
        await m.remove(ISSUE, CP, CLONE)
    rows = await store.list_worktrees(ISSUE)
    got = await store.get_worktree(rows[0]["worktree_id"])
    assert got["state"] == "ready"
    ev = await store.events("worktree", got["worktree_id"])
    pend = [e for e in ev if e["to_state"] == "cleanup-pending"]
    assert pend and pend[-1]["retry_at"]


# ---------- S8 prune 幂等 ----------

async def test_prune_idempotent(fake, store):
    gone = canonicalize_windows_path(r"C:\wt\gone")
    kept = CP
    await store.record_worktree(ISSUE, gone, "factory/gone", idem_key="t07-p1")
    await store.set_worktree_state(ISSUE, gone, "running", idem_key="t07-p2")
    await store.record_worktree(ISSUE, kept, BRANCH, idem_key="t07-p3")
    await store.set_worktree_state(ISSUE, kept, "running", idem_key="t07-p4")
    fake.queues = {
        "worktree list": [
            GitResult(True, 0, _list_result([(kept, "abc123", BRANCH)]), "")] * 4,
        "worktree prune": [GitResult(True, 0, "", "")] * 2,
    }
    m = WorktreeManager(store, fake)
    r1 = await m.prune(CLONE, [ISSUE])
    ev_rows = {r["path"]: r["worktree_id"] for r in await store.list_worktrees(ISSUE)}
    ev_before = 0
    for wid in ev_rows.values():
        ev_before += len(await store.events("worktree", wid))
    r2 = await m.prune(CLONE, [ISSUE])
    ev_after = 0
    for wid in ev_rows.values():
        ev_after += len(await store.events("worktree", wid))
    assert r1 == {"pruned": 1}
    assert r2 == {"pruned": 0}
    assert ev_after == ev_before  # 二次幂等 prune：零状态写
    rows = {r["path"]: r["state"] for r in await store.list_worktrees(ISSUE)}
    assert rows[gone] == "pruned"
    assert rows[kept] == "running"


# ---------- S9 verify ----------

async def test_verify_drifts_missing_path(fake, store):
    fake.queues = {"worktree list": [GitResult(True, 0, _list_result([]), "")]}
    m = WorktreeManager(store, fake)
    await store.record_worktree(ISSUE, CP, BRANCH, idem_key="t07-v1")
    await store.set_worktree_state(ISSUE, CP, "ready", idem_key="t07-v2")
    out = await m.verify(ISSUE, r"C:\wt\w1", CLONE)
    assert out["present"] is False
    assert out["record_state"] == "drifted"


async def test_verify_present_keeps_state(fake, store):
    fake.queues = {
        "worktree list": [GitResult(True, 0, _list_result([(CP, "abc123", BRANCH)]), "")]
    }
    m = WorktreeManager(store, fake)
    await store.record_worktree(ISSUE, CP, BRANCH, idem_key="t07-v3")
    out = await m.verify(ISSUE, CP, CLONE)
    assert out["present"] is True
    assert out["record_state"] == "created"


async def test_verify_no_record_no_error(fake, store):
    fake.queues = {"worktree list": [GitResult(True, 0, _list_result([]), "")]}
    m = WorktreeManager(store, fake)
    out = await m.verify(ISSUE, CP, CLONE)
    assert out["present"] is False
    assert out["record_state"] is None
    assert await store.list_worktrees(ISSUE) == []


# ---------- parse_worktree_list ----------

def test_parse_worktree_list_variants():
    text = (
        "worktree C:/a\nHEAD abc\nbranch refs/heads/main"
        "\n\n"
        "worktree C:/b\nHEAD def\ndetached"
        "\n\n"
        "worktree C:/c\nbare"
    )
    out = parse_worktree_list(text)
    ca = canonicalize_windows_path(r"C:\a")
    assert out[ca]["branch"] == "main"
    assert out[canonicalize_windows_path(r"C:\b")]["branch"] is None
    assert out[canonicalize_windows_path(r"C:\c")]["bare"] == "true"
    assert parse_worktree_list("") == {}


# ---------- SubprocessGitRunner 冒烟 ----------

async def test_subprocess_git_runner_smoke():
    if shutil.which("git") is None:
        pytest.skip("git not on PATH")
    r = await SubprocessGitRunner().run(["--version"], timeout=10.0)
    if not r.ok and r.returncode in (-1, 127):
        pytest.skip(f"git spawn unavailable in this sandbox (rc={r.returncode})")
    assert r.ok
    assert "git version" in r.stdout

