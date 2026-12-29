"""T16 Janitor 测试（worktree/分支清理，默认 dry-run，9 项安全条件）。

对应 .scratch/software-factory/issues/16-janitor.md：
1. 九项安全条件可查（JANITOR_CONDITIONS 常量，unknown-keep 为 fail-closed 元规则）
2. 扫描零副作用（dry-run 零写库、零 git 写命令）
3. 默认 dry-run；confirm=True 才真正清理
4. 全通过 → 非 force 删除（worktree remove/prune；branch -D 仅显式 flag）
5. 各单项 fail-closed 保留：dirty / 进行中标记 / 仅本地提交 / head 未交付 /
   未合并 / 租约 / 同 workspace 运行中任务 / 台账外游离 worktree / 路径越界
6. 删除失败 → cleanup-pending 台账 + retry_at（Windows 锁不 force）
7. 二次运行幂等（already_clean 零 git 调用、零事件写）

接缝：Janitor 对 GitRunner 注入 FakeGitRunner（同 T07 约定），FactoryStore 用
真实 SQLite（tests/tmp_workspace/，禁用 tmp_path）。git 全部 fake，CLONE 为假路径。
"""
from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path

import pytest

from app.factory.store import FactoryStore
from app.factory.worktrees import GitResult, canonicalize_windows_path

BASE = Path(__file__).parent / "tmp_workspace" / "factory_janitor"
CLONE = r"C:\repo\local-dots-factory-test"
REPO = "newkicar/local-dots-factory-test"
WROOT = BASE / "wt"
WT42 = WROOT / "issue-42"
GITDIR = BASE / "clone" / ".git" / "worktrees" / "issue-42"
HEAD_SHA = "f" * 40
BRANCH = "factory/issue-42"
CP42 = canonicalize_windows_path(str(WT42))
WT43 = WROOT / "issue-43"
CP43 = canonicalize_windows_path(str(WT43))
BRANCH43 = "factory/issue-43"
GITDIR43 = BASE / "clone" / ".git" / "worktrees" / "issue-43"


def _list_result(entries):
    """entries: list of (path, head, branch|None|'detached'|'bare') -> porcelain 文本。"""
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
    def __init__(self, queues=None):
        self.queues = queues or {}
        self.calls = []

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


def _ok_queues(*, status_out="", revlist="0", revparse=HEAD_SHA, entries=None):
    """全通过基线：各读命令各备 1 个 ok 结果；写命令默认 ok。"""
    q = {
        "worktree list": [GitResult(True, 0, _list_result(entries or []), "")],
        "status --porcelain": [GitResult(True, 0, status_out, "")],
        "rev-list --count": [GitResult(True, 0, revlist, "")],
        f"rev-parse refs/heads/{BRANCH}": [GitResult(True, 0, revparse, "")],
        "worktree remove": [GitResult(True, 0, "", "")],
        "worktree prune": [GitResult(True, 0, "", "")],
        "branch -D": [GitResult(True, 0, "", "")],
    }
    return FakeGitRunner(q)


def write_calls(runner):
    """git 写命令（worktree remove/prune、branch -D；janitor 只经这些路径写）。"""
    out = []
    for a in runner.calls:
        if a[0] != "-C":
            continue
        if (a[2] == "worktree" and a[3] in ("remove", "prune")) or a[2] == "branch":
            out.append(tuple(a))
    return out


async def _event_count(store) -> int:
    async with store.db.execute("SELECT COUNT(*) FROM factory_event") as cur:
        row = await cur.fetchone()
    return row[0]


class FakeTaskManager:
    """incomplete_tasks 契约：queued/running/waiting-approval/interrupted（reported 不算）。"""

    _ACTIVE = frozenset({"queued", "running", "waiting-approval", "interrupted"})

    def __init__(self, tasks):
        self._tasks = tasks

    async def incomplete_tasks(self):
        return [t for t in self._tasks if t.get("status") in self._ACTIVE]


async def _seed(store, *, gh=42, done=True, merged=True, rec_state="ready",
                wt=CP42, branch=BRANCH):
    """造一条可查的 issue 台账链（+ 合并记录 + worktree 记录），返回 issue 行。"""
    await store.upsert_project(
        REPO, name="factory-test-repo", default_branch="master",
        local_clone_path=CLONE, worktree_root=str(WROOT), base_ref="origin/master")
    issue = await store.register_issue(REPO, None, gh)
    chain = ["READY", "CLAIMED", "DEVELOPING", "PR_OPEN", "WAITING_CI",
             "MERGE_READY", "MERGING", "VERIFYING_BASE", "DONE"]
    for i, st in enumerate(chain):
        if not done and i > 2:
            break
        await store.transition_issue(issue["issue_id"], st, idem_key=f"seed-{gh}-{i}")
    if merged:
        # #76：台账行携带 issue_id（与生产 producer record_merge 同形）——
        # janitor merged-verified 条件已切 facts_for 台账直读
        mg = await store.record_merge(
            REPO, "master", gh, HEAD_SHA, issue_id=issue["issue_id"],
            idem_key=f"seed-{gh}-merge")
        await store.set_merge_state(mg["merge_id"], "merged",
                                    idem_key=f"seed-{gh}-merged")
        await store.append_event(
            "merged", issue["issue_id"], "MERGING", "VERIFYING_BASE",
            idem_key=f"seed-{gh}-merged-event", result=f"sha={HEAD_SHA};pr={gh}")
    await store.record_worktree(issue["issue_id"], wt, branch,
                               idem_key=f"seed-{gh}-wt")
    await store.set_worktree_state(issue["issue_id"], wt, rec_state,
                                   idem_key=f"seed-{gh}-wt-state")
    return issue


@pytest.fixture
async def store():
    shutil.rmtree(BASE, ignore_errors=True)
    GITDIR.mkdir(parents=True)
    WT42.mkdir(parents=True)
    (WT42 / ".git").write_text(f"gitdir: {GITDIR}\n", encoding="utf-8")
    GITDIR43.mkdir(parents=True)
    WT43.mkdir(parents=True)
    (WT43 / ".git").write_text(f"gitdir: {GITDIR43}\n", encoding="utf-8")
    st = FactoryStore(str(BASE / "factory.db"))
    await st.init()
    yield st
    await st.close()


# ---------- S1 九项条件可查 ----------

def test_conditions_nine_queryable_in_module():
    from app.factory.janitor import JANITOR_CONDITIONS
    names = [n for n, _ in JANITOR_CONDITIONS]
    assert names == [
        "ownership", "path-scope", "merged-verified", "no-active-run",
        "clean-workspace", "no-local-only", "head-delivered", "no-external",
        "unknown-keep",
    ]
    assert all(d.strip() for _, d in JANITOR_CONDITIONS)


# ---------- S2 扫描零副作用 ----------

async def test_scan_zero_side_effects(store):
    from app.factory.janitor import Janitor
    issue = await _seed(store)
    runner = _ok_queues(entries=[(str(WT42), HEAD_SHA, BRANCH)])
    j = Janitor(store, runner, task_manager=FakeTaskManager([]))
    before = await _event_count(store)
    report = await j.scan(REPO)
    cand = report["candidates"][0]
    assert cand["verdict"] == "clean-eligible"
    assert len(cand["conditions"]) == 8
    assert all(v["verdict"] == "pass" for v in cand["conditions"].values())
    assert report["would_clean"] == 1
    assert report["inflight"] == 0
    assert report["external"] == []
    assert write_calls(runner) == []
    assert await _event_count(store) == before
    assert (await store.get_issue(issue["issue_id"]))["state"] == "DONE"
    rows = await store.list_worktrees(issue["issue_id"])
    assert rows[0]["state"] == "ready"


async def test_clean_default_is_dry_run(store):
    from app.factory.janitor import Janitor
    await _seed(store)
    runner = _ok_queues(entries=[(str(WT42), HEAD_SHA, BRANCH)])
    j = Janitor(store, runner)
    report = await j.clean(REPO)
    assert report["dry_run"] is True
    assert write_calls(runner) == []


# ---------- S4 确认清理 ----------

async def test_confirm_all_pass_removes(store):
    from app.factory.janitor import Janitor
    issue = await _seed(store)
    runner = _ok_queues(entries=[(str(WT42), HEAD_SHA, BRANCH)])
    j = Janitor(store, runner, task_manager=FakeTaskManager([]))
    report = await j.clean(REPO, confirm=True)
    assert report["cleaned"] == 1
    argv = [tuple(a) for a in runner.calls]
    assert ("-C", CLONE, "worktree", "remove", CP42) in argv
    assert ("-C", CLONE, "worktree", "prune") in argv
    assert not any(a[2] == "branch" for a in argv)
    evs = await store.events("janitor-cleaned", issue["issue_id"])
    assert len(evs) == 1
    assert evs[0]["result"] == f"branch=kept;head={HEAD_SHA}"
    assert (await store.get_issue(issue["issue_id"]))["state"] == "CLEANED"
    rows = await store.list_worktrees(issue["issue_id"])
    assert rows[0]["state"] == "removed"


async def test_confirm_delete_branches_only_with_flag(store):
    from app.factory.janitor import Janitor
    issue = await _seed(store)
    runner = _ok_queues(entries=[(str(WT42), HEAD_SHA, BRANCH)])
    j = Janitor(store, runner, task_manager=FakeTaskManager([]))
    report = await j.clean(REPO, confirm=True, delete_branches=True)
    argv = [tuple(a) for a in runner.calls]
    assert ("-C", CLONE, "branch", "-D", BRANCH) in argv
    evs = await store.events("janitor-branch-deleted", issue["issue_id"])
    assert len(evs) == 1
    assert evs[0]["result"] == BRANCH
    cevs = await store.events("janitor-cleaned", issue["issue_id"])
    assert cevs[0]["result"] == f"branch=deleted;head={HEAD_SHA}"
    assert report["cleaned"] == 1


# ---------- S5 各项 fail-closed ----------

async def test_dirty_workspace_kept(store):
    from app.factory.janitor import Janitor
    await _seed(store)
    runner = _ok_queues(status_out=" M README.md\n",
                        entries=[(str(WT42), HEAD_SHA, BRANCH)])
    j = Janitor(store, runner, task_manager=FakeTaskManager([]))
    report = await j.clean(REPO, confirm=True)
    cand = report["candidates"][0]
    assert cand["verdict"] == "kept"
    assert cand["conditions"]["clean-workspace"]["verdict"] == "fail"
    assert report["cleaned"] == 0


async def test_in_progress_marker_kept(store):
    from app.factory.janitor import Janitor
    await _seed(store)
    (GITDIR / "rebase-merge").write_text("", encoding="utf-8")
    runner = _ok_queues(entries=[(str(WT42), HEAD_SHA, BRANCH)])
    j = Janitor(store, runner, task_manager=FakeTaskManager([]))
    report = await j.scan(REPO)
    cand = report["candidates"][0]
    assert cand["verdict"] == "kept"
    assert cand["conditions"]["clean-workspace"]["verdict"] == "fail"


async def test_local_only_commits_kept(store):
    from app.factory.janitor import Janitor
    await _seed(store)
    runner = _ok_queues(revlist="2", entries=[(str(WT42), HEAD_SHA, BRANCH)])
    j = Janitor(store, runner, task_manager=FakeTaskManager([]))
    report = await j.scan(REPO)
    cand = report["candidates"][0]
    assert cand["verdict"] == "kept"
    assert cand["conditions"]["no-local-only"]["verdict"] == "fail"


async def test_head_not_delivered_kept(store):
    from app.factory.janitor import Janitor
    await _seed(store)
    runner = _ok_queues(revparse="e" * 40, entries=[(str(WT42), HEAD_SHA, BRANCH)])
    j = Janitor(store, runner, task_manager=FakeTaskManager([]))
    report = await j.scan(REPO)
    cand = report["candidates"][0]
    assert cand["verdict"] == "kept"
    assert cand["conditions"]["head-delivered"]["verdict"] == "fail"


async def test_unmerged_kept(store):
    from app.factory.janitor import Janitor
    await _seed(store, merged=False)
    runner = _ok_queues(entries=[(str(WT42), HEAD_SHA, BRANCH)])
    j = Janitor(store, runner, task_manager=FakeTaskManager([]))
    report = await j.scan(REPO)
    cand = report["candidates"][0]
    assert cand["verdict"] == "kept"
    assert cand["conditions"]["merged-verified"]["verdict"] == "unknown"


async def test_inflight_issue_no_candidates_no_git(store):
    from app.factory.janitor import Janitor
    await _seed(store, done=False, merged=False)
    runner = _ok_queues(entries=[(str(WT42), HEAD_SHA, BRANCH)])
    j = Janitor(store, runner, task_manager=FakeTaskManager([]))
    report = await j.scan(REPO)
    assert report["candidates"] == []
    assert report["inflight"] == 1
    assert runner.calls == []


async def test_lease_held_kept(store):
    from app.factory.janitor import Janitor
    issue = await _seed(store)
    await store.acquire_lease(f"wt:{issue['issue_id']}", "other-holder", 300.0)
    runner = _ok_queues(entries=[(str(WT42), HEAD_SHA, BRANCH)])
    j = Janitor(store, runner, task_manager=FakeTaskManager([]))
    report = await j.scan(REPO)
    cand = report["candidates"][0]
    assert cand["verdict"] == "kept"
    assert cand["conditions"]["no-active-run"]["verdict"] == "fail"


async def test_running_task_same_workspace_kept(store):
    from app.factory.janitor import Janitor
    await _seed(store)
    runner = _ok_queues(entries=[(str(WT42), HEAD_SHA, BRANCH)])
    j = Janitor(store, runner, task_manager=FakeTaskManager(
        [{"task_id": "T-1", "workspace": str(WT42), "status": "running"}]))
    report = await j.scan(REPO)
    cand = report["candidates"][0]
    assert cand["verdict"] == "kept"
    assert cand["conditions"]["no-active-run"]["verdict"] == "fail"


async def test_reported_task_not_incomplete(store):
    from app.factory.janitor import Janitor
    await _seed(store)
    runner = _ok_queues(entries=[(str(WT42), HEAD_SHA, BRANCH)])
    j = Janitor(store, runner, task_manager=FakeTaskManager(
        [{"task_id": "T-1", "workspace": str(WT42), "status": "reported"}]))
    report = await j.scan(REPO)
    cand = report["candidates"][0]
    assert cand["verdict"] == "clean-eligible"
    assert cand["conditions"]["no-active-run"]["verdict"] == "pass"


async def test_no_task_manager_unknown_kept(store):
    from app.factory.janitor import Janitor
    await _seed(store)
    runner = _ok_queues(entries=[(str(WT42), HEAD_SHA, BRANCH)])
    j = Janitor(store, runner)
    report = await j.scan(REPO)
    cand = report["candidates"][0]
    assert cand["verdict"] == "kept"
    assert cand["conditions"]["no-active-run"]["verdict"] == "unknown"


async def test_external_stray_path_kept(store):
    from app.factory.janitor import Janitor
    await _seed(store)
    runner = _ok_queues(entries=[(str(WT42), HEAD_SHA, BRANCH),
                                  (str(WROOT / "stray"), HEAD_SHA, "factory/stray")])
    j = Janitor(store, runner, task_manager=FakeTaskManager([]))
    report = await j.scan(REPO)
    assert report["external"]
    cand = report["candidates"][0]
    assert cand["verdict"] == "kept"
    assert cand["conditions"]["no-external"]["verdict"] == "fail"


async def test_path_outside_scope_kept(store):
    from app.factory.janitor import Janitor
    await _seed(store, wt=canonicalize_windows_path(r"C:\elsewhere\w42"))
    runner = _ok_queues(entries=[(r"C:\elsewhere\w42", HEAD_SHA, BRANCH)])
    j = Janitor(store, runner, task_manager=FakeTaskManager([]))
    report = await j.scan(REPO)
    cand = report["candidates"][0]
    assert cand["verdict"] == "kept"
    assert cand["conditions"]["path-scope"]["verdict"] == "fail"


# ---------- S6 删除失败保留 + 重试台账 ----------

async def test_remove_failure_kept_with_retry_event(store):
    from app.factory.janitor import Janitor
    issue = await _seed(store)
    runner = _ok_queues(entries=[(str(WT42), HEAD_SHA, BRANCH)])
    runner.queues["worktree remove"] = [GitResult(False, 1, "", "fatal: lock held")]
    j = Janitor(store, runner, task_manager=FakeTaskManager([]))
    report = await j.clean(REPO, confirm=True)
    cand = report["candidates"][0]
    assert cand["verdict"] == "kept"
    assert cand["note"] == "remove-failed"
    assert report["cleaned"] == 0
    wid = (await store.list_worktrees(issue["issue_id"]))[0]["worktree_id"]
    pend = [e for e in await store.events("worktree", wid)
           if e["to_state"] == "cleanup-pending"]
    assert pend and pend[0]["retry_at"]
    assert (await store.get_issue(issue["issue_id"]))["state"] == "DONE"


# ---------- S7 二次运行幂等 ----------

async def test_rerun_after_clean_is_already_clean(store):
    from app.factory.janitor import Janitor
    await _seed(store)
    j1 = Janitor(store, _ok_queues(entries=[(str(WT42), HEAD_SHA, BRANCH)]),
                 task_manager=FakeTaskManager([]))
    r1 = await j1.clean(REPO, confirm=True)
    assert r1["cleaned"] == 1
    runner2 = FakeGitRunner()
    j2 = Janitor(store, runner2, task_manager=FakeTaskManager([]))
    before = await _event_count(store)
    r2 = await j2.clean(REPO, confirm=True)
    assert r2["already_clean"] == 1
    assert r2["cleaned"] == 0
    assert r2["candidates"][0]["verdict"] == "already_clean"
    assert await _event_count(store) == before
    assert runner2.calls == []


# ---------- S8 Web API（404 / dry-run 契约 / 周期任务不挂死） ----------

class TestJanitorEndpoint:
    def test_janitor_api_404_and_dry_run(self):
        from fastapi.testclient import TestClient

        from app.main import create_app
        from app.settings import Settings
        from tests.fakes import FakeEngine

        base = Path(__file__).parent / "tmp_workspace" / "factory_janitor_api"
        shutil.rmtree(base, ignore_errors=True)
        os.makedirs(base / "data")
        settings = Settings(
            ld_data_dir=str(base / "data"),
            ld_workspace_dir=str(base / "workspace"),
            ld_api_token="test-token",
            _env_file=None,
        )

        async def seed() -> None:
            s = FactoryStore(settings.factory_db_path)
            await s.init()
            await s.upsert_project(
                REPO, name="factory-test-repo", default_branch="master",
                local_clone_path=CLONE, worktree_root=str(base / "wt"),
                base_ref="origin/master")
            await s.close()

        asyncio.run(seed())
        with TestClient(create_app(settings, {"fake": FakeEngine()})) as c:
            h = {"Authorization": "Bearer test-token"}
            assert c.post("/api/factory/janitor",
                         json={"repo_id": "unknown/repo"},
                         headers=h).status_code == 404
            r = c.post("/api/factory/janitor", json={"repo_id": REPO}, headers=h)
            assert r.status_code == 200
            body = r.json()
            assert body["dry_run"] is True
            assert body["candidates"] == []
            assert body["external"] == []
            r2 = c.post("/api/factory/janitor",
                       json={"repo_id": REPO, "confirm": True,
                             "delete_branches": True},
                       headers=h)
            assert r2.status_code == 200
            assert r2.json()["dry_run"] is False

# ---------- T21 auto_clean：按仓库授权（默认关、fail-closed） ----------


async def test_store_auto_clean_default_off_and_roundtrip(store):
    """auto_clean 缺省 False（fail-closed）；开/关往返不动其他 flag。"""
    from app.factory.store import DEFAULT_FLAGS
    assert DEFAULT_FLAGS["auto_clean"] is False
    assert (await store.get_feature_flags("no/such-repo"))["auto_clean"] is False
    await store.upsert_project(
        REPO, name="factory-test-repo", default_branch="master",
        local_clone_path=CLONE, worktree_root=str(WROOT), base_ref="origin/master")
    assert (await store.get_feature_flags(REPO))["auto_clean"] is False
    opened = await store.set_feature_flags(REPO, auto_clean=True)
    assert opened["auto_clean"] is True
    assert opened["enabled"] is False and opened["auto_merge"] is False
    closed = await store.set_feature_flags(REPO, auto_clean=False)
    assert closed["auto_clean"] is False


class _RecJanitor:
    """记录 scan/clean/clean_campaigns 调用形态（janitor_cycle 接线验收）。"""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def scan(self, repo_id: str) -> dict:
        self.calls.append(("scan", repo_id))
        return {"would_clean": 0, "kept": 0, "external": [], "candidates": []}

    async def clean(self, repo_id: str, *, confirm: bool = False,
                    delete_branches: bool = False) -> dict:
        self.calls.append(("clean", repo_id, confirm, delete_branches))
        return {"cleaned": 0, "kept": 0, "external": [], "candidates": []}

    async def clean_campaigns(self, repo_id: str, *, confirm: bool = False,
                              delete_branches: bool = False) -> dict:
        # #70：战役清理同周期跟进（接线验收）
        self.calls.append(("clean_campaigns", repo_id, confirm,
                           delete_branches))
        return {"campaigns": 0}


async def test_janitor_cycle_dry_run_when_flag_off(store):
    from app.main import janitor_cycle
    j = _RecJanitor()
    report = await janitor_cycle(j, store, REPO)
    assert report["mode"] == "dry-run"
    assert j.calls == [("scan", REPO),
                       ("clean_campaigns", REPO, False, False)]


async def test_janitor_cycle_auto_clean_when_flag_on(store):
    from app.main import janitor_cycle
    await store.upsert_project(
        REPO, name="factory-test-repo", default_branch="master",
        local_clone_path=CLONE, worktree_root=str(WROOT), base_ref="origin/master")
    await store.set_feature_flags(REPO, auto_clean=True)
    j = _RecJanitor()
    report = await janitor_cycle(j, store, REPO)
    assert report["mode"] == "auto-clean"
    assert j.calls == [("clean", REPO, True, True),
                       ("clean_campaigns", REPO, True, True)]


def _matrix_queues(with_43: bool = True) -> FakeGitRunner:
    """42 全通过基线；43 的读命令同样备好（实删只作用于 clean-eligible）。"""
    entries = [(str(WT42), HEAD_SHA, BRANCH)]
    if with_43:
        entries.append((str(WT43), HEAD_SHA, BRANCH43))
    q: dict[str, list] = {
        "worktree list": [GitResult(True, 0, _list_result(entries), "")],
        "status --porcelain": [GitResult(True, 0, "", "")] * 2,
        "rev-list --count": [GitResult(True, 0, "0", "")] * 2,
        f"rev-parse refs/heads/{BRANCH}": [GitResult(True, 0, HEAD_SHA, "")],
        f"rev-parse refs/heads/{BRANCH43}": [GitResult(True, 0, HEAD_SHA, "")],
        "worktree remove": [GitResult(True, 0, "", "")] * 2,
        "worktree prune": [GitResult(True, 0, "", "")] * 2,
        "branch -D": [GitResult(True, 0, "", "")] * 2,
    }
    return FakeGitRunner(q)


async def test_auto_clean_matrix_flag_on(store):
    """flag 开：42 全门禁通过实删（含分支）；43 因运行中任务保留；重跑幂等。"""
    from app.factory.janitor import Janitor
    i42 = await _seed(store, gh=42)
    await _seed(store, gh=43, wt=CP43, branch=BRANCH43)
    task = {"task_id": "T-43", "workspace": str(WT43), "status": "running"}
    runner = _matrix_queues()
    j = Janitor(store, runner, task_manager=FakeTaskManager([task]))
    report = await j.clean(REPO, confirm=True, delete_branches=True)
    assert report["cleaned"] == 1
    assert report["kept"] == 1
    assert report["already_clean"] == 0
    argv = [tuple(a) for a in runner.calls]
    assert ("-C", CLONE, "worktree", "remove", CP42) in argv
    assert ("-C", CLONE, "branch", "-D", BRANCH) in argv
    assert not any(a == ("-C", CLONE, "branch", "-D", BRANCH43) for a in argv)
    cands = {c["gh_issue"]: c for c in report["candidates"]}
    assert cands[42]["verdict"] == "cleaned"
    assert cands[43]["verdict"] == "kept"
    assert cands[43]["conditions"]["no-active-run"]["verdict"] == "fail"
    evs = await store.events("janitor-cleaned", i42["issue_id"])
    assert len(evs) == 1
    assert (await store.get_issue(i42["issue_id"]))["state"] == "CLEANED"

    runner2 = _matrix_queues()
    j2 = Janitor(store, runner2, task_manager=FakeTaskManager([task]))
    report2 = await j2.clean(REPO, confirm=True, delete_branches=True)
    assert report2["cleaned"] == 0
    assert report2["kept"] == 1
    assert report2["already_clean"] == 1
    assert write_calls(runner2) == []
    assert len(await store.events("janitor-cleaned", i42["issue_id"])) == 1


async def test_stray_worktree_blocks_repo_clean(store):
    """台账外游离 worktree → no-external 仓库级 fail：整仓无实删。"""
    from app.factory.janitor import Janitor
    await _seed(store, gh=42)
    entries = [(str(WT42), HEAD_SHA, BRANCH),
               (str(WROOT / "stray"), HEAD_SHA, "factory/stray")]
    q = {
        "worktree list": [GitResult(True, 0, _list_result(entries), "")],
        "status --porcelain": [GitResult(True, 0, "", "")],
        "rev-list --count": [GitResult(True, 0, "0", "")],
        f"rev-parse refs/heads/{BRANCH}": [GitResult(True, 0, HEAD_SHA, "")],
        "worktree remove": [GitResult(True, 0, "", "")],
        "worktree prune": [GitResult(True, 0, "", "")],
        "branch -D": [GitResult(True, 0, "", "")],
    }
    runner = FakeGitRunner(q)
    j = Janitor(store, runner, task_manager=FakeTaskManager([]))
    report = await j.clean(REPO, confirm=True, delete_branches=True)
    assert report["cleaned"] == 0
    assert report["kept"] == 1
    assert report["external"]
    cand = report["candidates"][0]
    assert cand["verdict"] == "kept"
    assert cand["conditions"]["no-external"]["verdict"] == "fail"
    assert write_calls(runner) == []
