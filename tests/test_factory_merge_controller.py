"""T12 合并控制器核心测试——(repo,base) 串行合并锁 + 合格性重读 + head 锁定。

对应 .scratch/software-factory/issues/12-merge-controller-core.md 五个验收框：
1. 串行锁：同 (repo,base) 第二个合并在第一个验证完成前被拒
2. 合格性重读：任一条件不满足 → 拒绝并记 merge_refused 事件
3. --match-head-commit argv 形状（fake runner 记录；dry-run 不发命令不改状态）
4. auto_merge 默认关闭 → 人工合并路径停在 MERGE_READY 并留事件
5. 评审 verdict 与 head SHA 不匹配 → 拒绝合并
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from pathlib import Path

import pytest

from app.factory.github import GhResult, GitHubGateway
from app.factory.merge_controller import MergeController
from app.factory.store import FactoryStore
from tests.test_factory_scheduler import CLONE, REPO, WTS

REPO2 = "newkicar/local-dots-factory-test2"
HEAD = "abc123"
HEAD2 = "def456"
PR_NUM = 42
PR_NUM2 = 43

# #7 Part 2 来源身份门禁：可信 check run 的来源 app id（GitHub App 维度）。
CI_APP_ID = 20001
OTHER_APP_ID = 20002


def _run(ref: str, conclusion: str | None = "success", name: str = "ci",
         run_id: int = 1, status: str | None = None,
         completed: str = "2026-12-16T00:00:00Z",
         app: int | None = CI_APP_ID) -> dict:
    """#2 P0 check-run 夹具：须带 head_sha/id（判绿门校验 SHA + 重跑取新）。

    app（#7 Part 2 来源身份）：check run 的 GitHub App id（JSON 的 app.id
    字段）；None = 该 run 无来源 app 身份（no-app 反向用例）。
    """
    r: dict = {"id": run_id, "check_run_id": run_id, "name": name,
               "conclusion": conclusion, "head_sha": ref,
               "completed_at": completed}
    if app is not None:
        r["app"] = {"id": app}
    if status is not None:
        r["status"] = status
    return r


GREEN = [_run(HEAD)]
_NO_REVIEW = object()  # 哨兵：默认写“已评审当前 head”事件；显式 None=不写


class FakeMergeGh:
    """合并控制器专用 fake runner：记录 pr merge argv，可模拟失败/复读异常。"""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.merge_calls: list[tuple] = []
        self.merge_fail: bool = False
        self.post_read_none: bool = False
        self.check_runs: list[dict] = []
        self.check_runs_by_ref: dict[str, list[dict]] = {}
        self.prs: dict[int, dict] = {}
        self.pr_404: set[int] = set()
        self.pr_fail: set[int] = set()
        self.post_read_fail: bool = False
        self.gh_missing: bool = False
        self.post_shape: str = "legacy"  # legacy | real-merged | real-unmerged

    def _pr(self, number: int) -> dict:
        base = {"url": "https://github.com/x/y/pull/" + str(number),
                "number": number, "state": "open", "draft": False,
                "mergeable": True, "merge_commit_sha": None,
                "base": {"ref": "main"}, "head": {"sha": HEAD}}
        base.update(self.prs.get(number, {}))
        return base

    async def run(self, args, *, timeout: float = 60.0) -> GhResult:
        a = tuple(args)
        self.calls.append(a)
        if a[0] in ("--version", "auth"):
            return self._simple(a)
        if a[0] == "api":
            if any("check-runs" in x for x in a):
                return self._api_check_runs(a)
            if any("pulls/" in x for x in a):
                return self._api_pulls(a)
            return GhResult(True, 0, "{}", "")
        if a[0] == "pr" and a[1] == "merge":
            return self._pr_merge(a)
        return GhResult(True, 0, "{}", "")

    def _simple(self, a: tuple) -> GhResult:
        if self.gh_missing and a[0] == "--version":
            return GhResult(False, 1, "", "gh: command not found (simulated)")
        if a[0] == "--version":
            return GhResult(True, 0, "gh version 2.60.0\n", "")
        if a[0] == "auth" and a[1] == "status":
            return GhResult(True, 0, "Logged in to github.com as newkicar\n", "")
        return GhResult(True, 0, "{}", "")

    def _api_check_runs(self, a: tuple) -> GhResult:
        ref = ""
        for x in a:
            if "/commits/" in x:
                ref = x.split("/commits/", 1)[1].split("/", 1)[0]
        runs = self.check_runs_by_ref.get(ref, self.check_runs)
        return GhResult(True, 0, json.dumps({"check_runs": runs}), "")

    def _api_pulls(self, a: tuple) -> GhResult:
        num = 0
        for x in a:
            if "pulls/" in x:
                num = int(x.split("pulls/", 1)[1])
        if num in self.pr_404:
            return GhResult(False, 1, "", "gh: Not Found (HTTP 404)")
        if num in self.pr_fail:
            return GhResult(False, 1, "", "gh: API rate limit exceeded (simulated)")
        if self.post_read_fail and self.merge_calls:
            return GhResult(False, 1, "", "gh: network unreachable (simulated)")
        data = self._pr(num)
        if self.post_read_none and not data.get("merge_commit_sha"):
            return GhResult(True, 0, json.dumps(data), "")
        if self.post_read_none:
            data = {k: v for k, v in data.items()
                    if k not in ("state", "merge_commit_sha")}
            data["state"] = "merged"
            return GhResult(True, 0, json.dumps(data), "")
        return GhResult(True, 0, json.dumps(data), "")

    def _pr_merge(self, a: tuple) -> GhResult:
        num = int(a[4])  # argv=[pr, merge, --repo, repo, number, ...]
        self.merge_calls.append(a)
        if self.merge_fail:
            return GhResult(False, 1, "", "gh: merge refused (simulated)")
        pr = self._pr(num)
        if self.post_shape == "legacy":
            pr["state"] = "merged"
            pr["merge_commit_sha"] = "merged-" + pr["head"]["sha"]
        elif self.post_shape == "real-merged":
            pr["state"] = "closed"
            pr["merged"] = True
            pr["merge_commit_sha"] = "merged-" + pr["head"]["sha"]
        else:  # real-unmerged：closed 但未合并，无 merge sha
            pr["state"] = "closed"
            pr["merged"] = False
        self.prs[num] = pr
        return GhResult(True, 0, "", "")


@pytest.fixture
def tmp_dir():
    base = Path(__file__).resolve().parent / "tmp_workspace" / "factory_merge"
    os.makedirs(base, exist_ok=True)
    d = base / uuid.uuid4().hex[:8]
    os.makedirs(d, exist_ok=True)
    return d


@pytest.fixture
async def store(tmp_dir):
    s = FactoryStore(tmp_dir / "factory.db")
    await s.init()
    yield s
    await s.close()


async def _register_project(store, repo, clone, wts, auto_merge=False):
    await store.upsert_project(
        repo, name="factory-test-repo", default_branch="main",
        local_clone_path=clone, worktree_root=wts, base_ref="main")
    await store.set_feature_flags(repo, enabled=True, auto_merge=auto_merge)
    # #2 P0：判绿必需检查集合显式声明（未配置则 fail-closed 拒判绿）；
    # #7 Part 2：条目携带可信来源 app 身份（str 条目 = 未声明 → 拒判绿）
    await store.set_required_checks(
        repo,
        pre_merge=[{"name": "ci", "app_id": CI_APP_ID}],
        post_merge=[{"name": "ci", "app_id": CI_APP_ID}])


async def _advance_to_waiting_ci(store, issue_id):
    for state in ("CLAIMED", "DEVELOPING", "PR_OPEN", "WAITING_CI"):
        await store.transition_issue(issue_id, state)


async def _make_mergeable_issue(store, gh_no, pr_number, head_sha=HEAD,
                                repo=REPO, review_head=_NO_REVIEW):
    """登记 READY issue 并推进到 WAITING_CI + pr_open/review_passed 事件。

    review_head 缺省=已评审当前 head（写 review_passed 事件）；
    显式 None=不写评审事件（no-review-passed 用例）。
    """
    await _register_project(store, repo, CLONE, WTS)
    issue = await store.register_issue(repo, None, gh_no)
    await store.transition_issue(issue["issue_id"], "READY")
    await _advance_to_waiting_ci(store, issue["issue_id"])
    # #76：类型化列与生产 producer 同形（pr_open→pr_number；
    # review_passed→pr_number+head_sha）；reader 已切类型化列读取
    await store.append_event(
        "pr_open", issue["issue_id"], "PR_OPEN", "PR_OPEN",
        idem_key="pr-opened:" + issue["issue_id"],
        result=("pr=https://github.com/x/y/pull/" + str(pr_number)
                + ";number=" + str(pr_number)),
        pr_number=pr_number)
    if review_head is _NO_REVIEW:
        review_head = head_sha
    if review_head is not None:
        await store.append_event(
            "review_passed", issue["issue_id"], "REVIEWING", "WAITING_CI",
            idem_key="review-passed:" + issue["issue_id"],
            result="head_sha=" + review_head + ";diff 完整，测试通过",
            pr_number=pr_number, head_sha=review_head)
    return issue["issue_id"]


def _controller(store, gh):
    return MergeController(store, GitHubGateway(runner=gh))


class TestManualPath:
    """验收框 4：auto_merge 默认关闭 → 人工合并路径停在 MERGE_READY 留事件。"""

    async def test_default_flags_stop_at_merge_ready(self, store):
        i1 = await _make_mergeable_issue(store, gh_no=101, pr_number=PR_NUM)
        gh = FakeMergeGh()
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.check_runs = list(GREEN)
        mc = _controller(store, gh)
        res = await mc.attempt_merge(i1)
        assert res["merged"] is False
        assert res["reason"] == "auto-merge-disabled"
        assert gh.merge_calls == [], "auto_merge 关闭时不得发起合并"
        assert (await store.get_issue(i1))["state"] == "MERGE_READY"
        evs = await store.events("merge_ready", i1)
        assert len(evs) == 1

    async def test_dry_run_records_argv_without_side_effects(self, store):
        i1 = await _make_mergeable_issue(store, gh_no=102, pr_number=PR_NUM)
        gh = FakeMergeGh()
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.check_runs = list(GREEN)
        mc = _controller(store, gh)
        res = await mc.attempt_merge(i1, dry_run=True)
        assert res["merged"] is False
        assert res["reason"] == "dry-run"
        argv = res["argv"]
        assert argv[0:2] == ["pr", "merge"]
        assert argv[2:4] == ["--repo", REPO]
        assert str(PR_NUM) in argv
        assert "--match-head-commit" in argv
        assert HEAD in argv
        assert gh.merge_calls == [], "dry-run 不得向 runner 发合并命令"
        assert (await store.get_issue(i1))["state"] == "WAITING_CI"
        assert len(await store.events("merge_dry_run", i1)) == 1


class TestArgvShape:
    """验收框 3：合并命令 argv 形状（--match-head-commit 锁评审过的 head）。"""

    async def test_merge_argv_shape(self, store):
        i1 = await _make_mergeable_issue(store, gh_no=103, pr_number=PR_NUM)
        gh = FakeMergeGh()
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.check_runs = list(GREEN)
        await store.set_feature_flags(REPO, auto_merge=True)
        mc = _controller(store, gh)
        res = await mc.attempt_merge(i1)
        assert res["merged"] is True
        assert res["head_sha"] == HEAD
        argv = gh.merge_calls[0]
        assert argv[0:2] == ("pr", "merge")
        assert argv[2:4] == ("--repo", REPO)
        assert str(PR_NUM) in argv
        assert "--match-head-commit" in argv
        assert HEAD in argv
        assert (await store.get_issue(i1))["state"] == "VERIFYING_BASE"
        mrg = await store.list_merges(REPO)
        assert len(mrg) == 1 and mrg[0]["head_sha"] == HEAD
        assert mrg[0]["state"] == "merged"
        # #75 Q8：merge 结果唯一 owner——issue_id 归属 + 合并提交 sha 落台账
        assert mrg[0]["issue_id"] == i1
        assert mrg[0]["merged_sha"] == "merged-" + HEAD
        # merged 事件退回纯迁移证据：不带类型化列（ADR-0009 Q8）
        evs = await store.events("merged", i1)
        assert evs[-1]["pr_number"] is None
        assert evs[-1]["head_sha"] is None

    async def test_squash_method_changes_flag(self, store):
        i1 = await _make_mergeable_issue(store, gh_no=104, pr_number=PR_NUM)
        gh = FakeMergeGh()
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.check_runs = list(GREEN)
        await store.set_feature_flags(REPO, auto_merge=True)
        mc = MergeController(store, GitHubGateway(runner=gh),
                             merge_method="squash")
        res = await mc.attempt_merge(i1)
        assert res["merged"] is True
        assert "--squash" in gh.merge_calls[0]


class TestSerialLock:
    """验收框 1：同 (repo,base) 串行合并锁（第二个等第一个验证完成前被拒）。"""

    async def test_second_merge_same_base_refused_then_releases(self, store):
        i1 = await _make_mergeable_issue(store, gh_no=105, pr_number=PR_NUM)
        i2 = await _make_mergeable_issue(
            store, gh_no=106, pr_number=PR_NUM2, head_sha=HEAD2,
            review_head=HEAD2)
        await store.set_feature_flags(REPO, auto_merge=True)
        gh = FakeMergeGh()
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.prs[PR_NUM2] = {"head": {"sha": HEAD2}}
        gh.check_runs = list(GREEN)
        # #2 P0：判绿门校验 run 的 head_sha，各 head 挂各自结论
        gh.check_runs_by_ref[HEAD2] = [_run(HEAD2)]
        mc = _controller(store, gh)
        r1, r2 = await asyncio.gather(mc.attempt_merge(i1),
                                      mc.attempt_merge(i2))
        assert r1["merged"] is True
        assert r2["merged"] is False
        assert r2["reason"] == "prior-base-in-progress"
        assert [c[4] for c in gh.merge_calls] == [str(PR_NUM)]
        assert (await store.get_issue(i2))["state"] == "WAITING_CI"
        # 合并完成后 (repo,base) 仍处验证期 → 依然拒绝
        r2b = await mc.attempt_merge(i2)
        assert r2b["merged"] is False
        assert r2b["reason"] == "prior-base-in-progress"
        # 验证完成钩子（T13 消费）→ 放行
        assert await mc.release_after_verify(i1) is True
        r2c = await mc.attempt_merge(i2)
        assert r2c["merged"] is True
        assert [c[4] for c in gh.merge_calls] == [str(PR_NUM), str(PR_NUM2)]
        assert (await store.get_issue(i2))["state"] == "VERIFYING_BASE"

    async def test_different_repo_merges_independently(self, store):
        i1 = await _make_mergeable_issue(store, gh_no=107, pr_number=PR_NUM)
        i2 = await _make_mergeable_issue(
            store, gh_no=108, pr_number=PR_NUM2, head_sha=HEAD2,
            review_head=HEAD2, repo=REPO2)
        await store.set_feature_flags(REPO, auto_merge=True)
        await store.set_feature_flags(REPO2, auto_merge=True)
        gh = FakeMergeGh()
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.prs[PR_NUM2] = {"head": {"sha": HEAD2}, "base": {"ref": "main"}}
        gh.check_runs = list(GREEN)
        # #2 P0：判绿门校验 run 的 head_sha，各 head 挂各自结论
        gh.check_runs_by_ref[HEAD2] = [_run(HEAD2)]
        mc = _controller(store, gh)
        r1 = await mc.attempt_merge(i1)
        assert r1["merged"] is True
        r2 = await mc.attempt_merge(i2)
        assert r2["merged"] is True, "不同仓库的合并不互相阻塞"
        assert [c[4] for c in gh.merge_calls] == [str(PR_NUM), str(PR_NUM2)]


class TestEligibilityReread:
    """验收框 2：合并前重读合格性（任一条件不满足 → 拒绝 + merge_refused 事件）。"""

    async def test_refusal_codes(self, store):
        cases = [
            ("pr-missing", {"__none__": True}, GREEN, HEAD),
            ("pr-not-open", {"state": "closed"}, GREEN, HEAD),
            ("pr-draft", {"draft": True}, GREEN, HEAD),
            ("base-mismatch", {"base": {"ref": "dev"}}, GREEN, HEAD),
            ("mergeable-not-confirmed", {"mergeable": None}, GREEN, HEAD),
            ("head-missing", {"head": {"sha": ""}}, GREEN, HEAD),
            ("checks-failed", None, [_run(HEAD, "failure")], HEAD),
            ("checks-pending", None,
             [_run(HEAD, conclusion=None, status="in_progress")],
             HEAD),
            ("checks-pending", None, [], HEAD),
            ("checks-pending", None, [_run(HEAD2, "success")], HEAD),
            ("no-review-passed", None, GREEN, None),
        ]
        for n, (code, pr_override, checks, review_head) in enumerate(cases):
            gh_no = 110 + n
            i = await _make_mergeable_issue(
                store, gh_no=gh_no, pr_number=PR_NUM,
                review_head=review_head)
            gh = FakeMergeGh()
            gh.check_runs = list(checks)
            if pr_override is None or "__none__" not in pr_override:
                gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
                if pr_override:
                    gh.prs[PR_NUM].update(pr_override)
            else:
                gh.pr_404.add(PR_NUM)
            res = await _controller(store, gh).attempt_merge(i)
            assert res["merged"] is False, code
            assert res["reason"] == code, (n, res)
            evs = await store.events("merge_refused", i)
            assert any(e["result"] == code
                       or e["result"].startswith(code + ";")
                       for e in evs), code

    async def test_state_not_waiting_ci_refused(self, store):
        i1 = await _make_mergeable_issue(store, gh_no=119, pr_number=PR_NUM)
        await store.transition_issue(i1, "MERGE_READY")
        gh = FakeMergeGh()
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.check_runs = list(GREEN)
        res = await _controller(store, gh).attempt_merge(i1)
        assert res["merged"] is False
        assert res["reason"] == "state-merge_ready"

    async def test_read_pr_failure_refused(self, store):
        i1 = await _make_mergeable_issue(store, gh_no=123, pr_number=PR_NUM)
        gh = FakeMergeGh()
        gh.pr_fail.add(PR_NUM)
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.check_runs = list(GREEN)
        res = await _controller(store, gh).attempt_merge(i1)
        assert res["merged"] is False
        assert res["reason"] == "pr-read-failed"
        assert (await store.get_issue(i1))["state"] == "WAITING_CI"
        evs = await store.events("merge_refused", i1)
        assert any(e["result"].startswith("pr-read-failed") for e in evs)

    async def test_gh_unavailable_refused(self, store):
        i1 = await _make_mergeable_issue(store, gh_no=124, pr_number=PR_NUM)
        gh = FakeMergeGh()
        gh.gh_missing = True
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.check_runs = list(GREEN)
        res = await _controller(store, gh).attempt_merge(i1)
        assert res["merged"] is False
        assert res["reason"] == "pr-read-failed"
        assert (await store.get_issue(i1))["state"] == "WAITING_CI"
        evs = await store.events("merge_refused", i1)
        assert any(e["result"].startswith("pr-read-failed") for e in evs)


class TestVerdictHeadMatch:
    """验收框 5：评审 verdict 与当前 head SHA 不匹配 → 拒绝合并。"""

    async def test_verdict_head_mismatch_refused(self, store):
        i1 = await _make_mergeable_issue(
            store, gh_no=120, pr_number=PR_NUM, head_sha=HEAD2,
            review_head=HEAD)
        gh = FakeMergeGh()
        gh.prs[PR_NUM] = {"head": {"sha": HEAD2}}
        # #2 P0：判绿门先于 verdict 门；run 须匹配当前 head 才放行
        gh.check_runs = [_run(HEAD2)]
        res = await _controller(store, gh).attempt_merge(i1)
        assert res["merged"] is False
        assert res["reason"] == "verdict-head-mismatch"
        evs = await store.events("merge_refused", i1)
        assert any(e["result"].startswith("verdict-head-mismatch;")
                   for e in evs)


class TestChecksGateP0:
    """#2 P0 判绿门禁：必需集合显式、拒未知/缺失/过期/错 SHA、重跑取最新。"""

    async def test_unconfigured_required_refused(self, store):
        i = await _make_mergeable_issue(store, gh_no=160, pr_number=PR_NUM)
        await store.set_required_checks(REPO, pre_merge=[], post_merge=[])
        gh = FakeMergeGh()
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.check_runs = [_run(HEAD)]
        res = await _controller(store, gh).attempt_merge(i)
        assert res == {"merged": False, "reason": "checks-unconfigured"}
        evs = await store.events("merge_refused", i)
        assert any(e["result"].startswith("checks-unconfigured;")
                   for e in evs)

    async def test_rerun_latest_success_wins(self, store):
        i = await _make_mergeable_issue(store, gh_no=161, pr_number=PR_NUM)
        await store.set_feature_flags(REPO, auto_merge=True)
        gh = FakeMergeGh()
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.check_runs = [
            _run(HEAD, "failure", run_id=1, completed="2026-12-15T00:00:00Z"),
            _run(HEAD, "success", run_id=2, completed="2026-12-16T00:00:00Z"),
        ]
        res = await _controller(store, gh).attempt_merge(i)
        assert res["merged"] is True, "重跑取最新：最新 success 放行"

    async def test_rerun_latest_failure_refused(self, store):
        i = await _make_mergeable_issue(store, gh_no=162, pr_number=PR_NUM)
        gh = FakeMergeGh()
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.check_runs = [
            _run(HEAD, "success", run_id=1, completed="2026-12-15T00:00:00Z"),
            _run(HEAD, "failure", run_id=2, completed="2026-12-16T00:00:00Z"),
        ]
        res = await _controller(store, gh).attempt_merge(i)
        assert res["merged"] is False
        assert res["reason"] == "checks-failed", "重跑取最新：最新 failure 终态拒"

    async def test_unknown_conclusion_refused(self, store):
        i = await _make_mergeable_issue(store, gh_no=163, pr_number=PR_NUM)
        gh = FakeMergeGh()
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.check_runs = [_run(HEAD, "no_such_conclusion")]
        res = await _controller(store, gh).attempt_merge(i)
        assert res["reason"] == "checks-pending", "未知 conclusion 不猜 → pending 拒"
        evs = await store.events("merge_refused", i)
        assert any("unknown=ci" in (e["result"] or "") for e in evs)

    async def test_skipped_nonpass_refused(self, store):
        i = await _make_mergeable_issue(store, gh_no=164, pr_number=PR_NUM)
        gh = FakeMergeGh()
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.check_runs = [_run(HEAD, "skipped")]
        res = await _controller(store, gh).attempt_merge(i)
        assert res["reason"] == "checks-pending", "非成功终态 skipped 不采信"

    async def test_cancelled_terminal_failure_refused(self, store):
        i = await _make_mergeable_issue(store, gh_no=165, pr_number=PR_NUM)
        gh = FakeMergeGh()
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.check_runs = [_run(HEAD, "cancelled")]
        res = await _controller(store, gh).attempt_merge(i)
        assert res["reason"] == "checks-failed", "cancelled 属终态失败桶"

    async def test_non_required_failure_does_not_block(self, store):
        i = await _make_mergeable_issue(store, gh_no=166, pr_number=PR_NUM)
        await store.set_feature_flags(REPO, auto_merge=True)
        gh = FakeMergeGh()
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.check_runs = [
            _run(HEAD, "success", run_id=1),
            _run(HEAD, "failure", name="lint", run_id=2),
        ]
        res = await _controller(store, gh).attempt_merge(i)
        assert res["merged"] is True, "仅必需集合参与判定，非必需失败不阻断"


class TestAutoMergeFailurePaths:
    """auto_merge 开启时的失败路径：gh 失败/结果不确定 → BLOCKED（fail-closed）。"""

    async def test_merge_command_failure_blocks_issue(self, store):
        i1 = await _make_mergeable_issue(store, gh_no=121, pr_number=PR_NUM)
        gh = FakeMergeGh()
        gh.merge_fail = True
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.check_runs = list(GREEN)
        await store.set_feature_flags(REPO, auto_merge=True)
        res = await _controller(store, gh).attempt_merge(i1)
        assert res["merged"] is False
        assert res["reason"] == "merge-failed"
        assert (await store.get_issue(i1))["state"] == "BLOCKED"
        mrg = await store.list_merges(REPO)
        assert len(mrg) == 1 and mrg[0]["state"] == "failed"
        # 失败后重试被状态门拒绝（BLOCKED 是终态门）
        res2 = await _controller(store, gh).attempt_merge(i1)
        assert res2["merged"] is False
        assert res2["reason"] == "state-blocked"

    async def test_unverifiable_merge_result_blocks_issue(self, store):
        i1 = await _make_mergeable_issue(store, gh_no=122, pr_number=PR_NUM)
        gh = FakeMergeGh()
        gh.post_read_none = True
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.check_runs = list(GREEN)
        await store.set_feature_flags(REPO, auto_merge=True)
        res = await _controller(store, gh).attempt_merge(i1)
        assert res["merged"] is False
        assert res["reason"] == "merge-uncertain"
        assert (await store.get_issue(i1))["state"] == "BLOCKED"
        mrg = await store.list_merges(REPO)
        assert len(mrg) == 1 and mrg[0]["state"] == "uncertain"
        # #75：merge_uncertain 事件写类型化 Fact 列（prose 证据不变）
        evs = await store.events("merge_uncertain", i1)
        assert evs[-1]["pr_number"] == PR_NUM
        assert evs[-1]["head_sha"] == HEAD

    async def test_post_merge_reread_failure_blocks_issue(self, store):
        i1 = await _make_mergeable_issue(store, gh_no=125, pr_number=PR_NUM)
        gh = FakeMergeGh()
        gh.post_read_fail = True
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.check_runs = list(GREEN)
        await store.set_feature_flags(REPO, auto_merge=True)
        res = await _controller(store, gh).attempt_merge(i1)
        assert res["merged"] is False
        assert res["reason"] == "merge-uncertain"
        assert (await store.get_issue(i1))["state"] == "BLOCKED"
        mrg = await store.list_merges(REPO)
        assert len(mrg) == 1 and mrg[0]["state"] == "uncertain"


class TestRealGhMergeShape:
    """T17 run-3：合并后复读须接受真实 gh api 形状（state=closed + merged=true）。"""

    async def test_real_closed_merged_confirms(self, store):
        i1 = await _make_mergeable_issue(store, gh_no=130, pr_number=PR_NUM)
        gh = FakeMergeGh()
        gh.post_shape = "real-merged"
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.check_runs = list(GREEN)
        await store.set_feature_flags(REPO, auto_merge=True)
        res = await _controller(store, gh).attempt_merge(i1)
        assert res["merged"] is True
        assert res["merge_commit_sha"] == "merged-" + HEAD
        assert (await store.get_issue(i1))["state"] == "VERIFYING_BASE"
        mrg = await store.list_merges(REPO)
        assert mrg[0]["state"] == "merged"

    async def test_real_closed_unmerged_blocks(self, store):
        i1 = await _make_mergeable_issue(store, gh_no=131, pr_number=PR_NUM)
        gh = FakeMergeGh()
        gh.post_shape = "real-unmerged"
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.check_runs = list(GREEN)
        await store.set_feature_flags(REPO, auto_merge=True)
        res = await _controller(store, gh).attempt_merge(i1)
        assert res["merged"] is False
        assert res["reason"] == "merge-uncertain"
        assert (await store.get_issue(i1))["state"] == "BLOCKED"
        mrg = await store.list_merges(REPO)
        assert mrg[0]["state"] == "uncertain"
# ============================================================
# T23b：maybe_rebase 合并前 base 预探测闸门（cost/幂等键/prep 迁移）
# ============================================================


class _FakeRebase:
    """probe_cost/run 桩：只验证闸门决策，不执行真实 rebase。"""

    def __init__(self, cost: int | None = None, max_cost: int = 3,
                 run_result: dict | None = None):
        self.cost = cost
        self.max_cost = max_cost
        self.run_result = run_result or {"rebased": True, "reason": "ok"}
        self.run_calls: list[str] = []

    async def probe_cost(self, issue_id: str):
        return self.cost

    async def run(self, issue_id: str):
        self.run_calls.append(issue_id)
        return self.run_result


class TestT23bMaybeRebase:

    async def test_rebase_unwired(self, store):
        i = await _make_mergeable_issue(store, gh_no=140, pr_number=44)
        mc = _controller(store, FakeMergeGh())
        assert await mc.maybe_rebase(i) == {
            "rebased": False, "reason": "rebase-unwired"}
        assert (await store.get_issue(i))["state"] == "WAITING_CI"

    async def test_issue_missing(self, store):
        fake = _FakeRebase(cost=1)
        mc = MergeController(
            store, GitHubGateway(runner=FakeMergeGh()), rebase=fake)
        assert await mc.maybe_rebase("no-such-issue") == {
            "rebased": False, "reason": "issue-missing"}
        assert fake.run_calls == []

    async def test_probe_undeterminable(self, store):
        i = await _make_mergeable_issue(store, gh_no=142, pr_number=44)
        fake = _FakeRebase(cost=None)
        mc = MergeController(
            store, GitHubGateway(runner=FakeMergeGh()), rebase=fake)
        assert await mc.maybe_rebase(i) == {
            "rebased": False, "reason": "probe-undeterminable"}
        assert (await store.get_issue(i))["state"] == "WAITING_CI"
        assert fake.run_calls == []

    async def test_base_unmoved_no_event(self, store):
        i = await _make_mergeable_issue(store, gh_no=143, pr_number=44)
        fake = _FakeRebase(cost=0)
        mc = MergeController(
            store, GitHubGateway(runner=FakeMergeGh()), rebase=fake)
        assert await mc.maybe_rebase(i) == {
            "rebased": False, "reason": "base-unmoved"}
        assert await store.events("rebase_skipped", i) == []
        assert fake.run_calls == []

    async def test_cost_exceeded_skip_idempotent(self, store):
        i = await _make_mergeable_issue(store, gh_no=144, pr_number=44)
        fake = _FakeRebase(cost=5)
        mc = MergeController(
            store, GitHubGateway(runner=FakeMergeGh()), rebase=fake)
        res = await mc.maybe_rebase(i)
        assert res == {"rebased": False, "reason": "cost-exceeded"}
        evs = await store.events("rebase_skipped", i)
        assert len(evs) == 1
        assert evs[0]["idem_key"] == f"rebase-skip:{i}:5"
        assert evs[0]["result"] == "cost-exceeded;cost=5;max=3"
        assert fake.run_calls == []
        await mc.maybe_rebase(i)  # 第二次：幂等键去重，不重复记账
        assert len(await store.events("rebase_skipped", i)) == 1

    async def test_cost_in_range_prep_transition(self, store):
        i = await _make_mergeable_issue(store, gh_no=145, pr_number=44)
        fake = _FakeRebase(cost=1)
        mc = MergeController(
            store, GitHubGateway(runner=FakeMergeGh()), rebase=fake)
        res = await mc.maybe_rebase(i)
        assert res == fake.run_result
        assert fake.run_calls == [i]
        assert (await store.get_issue(i))["state"] == "MERGE_READY"
        evs = [e for e in await store.events("issue", i)
               if e["idem_key"] == f"rebase-prep:{i}:1"]
        assert len(evs) == 1
        assert evs[0]["to_state"] == "MERGE_READY"

    async def test_already_merge_ready_no_prep_event(self, store):
        i = await _make_mergeable_issue(store, gh_no=146, pr_number=44)
        await store.transition_issue(i, "MERGE_READY")
        fake = _FakeRebase(cost=1)
        mc = MergeController(
            store, GitHubGateway(runner=FakeMergeGh()), rebase=fake)
        res = await mc.maybe_rebase(i)
        assert res == fake.run_result
        assert fake.run_calls == [i]
        evs = [e for e in await store.events("issue", i)
               if (e["idem_key"] or "").startswith("rebase-prep:")]
        assert evs == []


class TestChecksGateAppId:
    """#7 Part 2 来源身份门禁：wrong-app / no-app / str 条目 fail-closed。"""

    async def test_wrong_app_refused(self, store):
        i = await _make_mergeable_issue(store, gh_no=301, pr_number=PR_NUM)
        gh = FakeMergeGh()
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.check_runs = [_run(HEAD, app=OTHER_APP_ID)]
        res = await _controller(store, gh).attempt_merge(i)
        assert res == {"merged": False, "reason": "checks-pending"}
        assert gh.merge_calls == []
        assert (await store.get_issue(i))["state"] == "WAITING_CI"
        evs = await store.events("merge_refused", i)
        assert any("wrong-app=ci" in (e["result"] or "") for e in evs)

    async def test_no_app_refused(self, store):
        i = await _make_mergeable_issue(store, gh_no=302, pr_number=PR_NUM)
        gh = FakeMergeGh()
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.check_runs = [_run(HEAD, app=None)]
        res = await _controller(store, gh).attempt_merge(i)
        assert res["reason"] == "checks-pending"
        evs = await store.events("merge_refused", i)
        assert any("no-app=ci" in (e["result"] or "") for e in evs)

    async def test_str_entry_unconfigured_refused(self, store):
        i = await _make_mergeable_issue(store, gh_no=303, pr_number=PR_NUM)
        # str 条目 = 来源身份未声明 → 即使 run 带正确 app 也拒
        await store.set_required_checks(REPO, pre_merge=["ci"],
                                        post_merge=["ci"])
        gh = FakeMergeGh()
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.check_runs = [_run(HEAD)]
        res = await _controller(store, gh).attempt_merge(i)
        assert res["reason"] == "checks-pending"
        evs = await store.events("merge_refused", i)
        assert any("app-unconfigured=ci" in (e["result"] or "")
                   for e in evs)


class TestLeaseRestart:
    """#7 Part 2 合并租约持久化（跨重启）：DB 租约保持 (repo, base) 串行。"""

    async def test_db_lease_refuses_new_attempt(self, store):
        i = await _make_mergeable_issue(store, gh_no=304, pr_number=PR_NUM)
        gh = FakeMergeGh()
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.check_runs = list(GREEN)
        await store.acquire_lease(f"merge:{REPO}:main", "factory", 3600)
        res = await _controller(store, gh).attempt_merge(i)
        assert res == {"merged": False,
                       "reason": "prior-base-in-progress"}
        assert gh.merge_calls == []
        evs = await store.events("merge_refused", i)
        assert any(e["result"] ==
                   "prior-base-in-progress;lease-holder=factory"
                   for e in evs)

    async def test_lease_scoped_per_repo_base(self, store):
        # REPO 上的租约不影响 REPO2 的合并
        i2 = await _make_mergeable_issue(
            store, gh_no=305, pr_number=PR_NUM2,
            head_sha=HEAD2, review_head=HEAD2, repo=REPO2)
        await store.set_feature_flags(REPO2, auto_merge=True)
        gh = FakeMergeGh()
        gh.prs[PR_NUM2] = {"head": {"sha": HEAD2}}
        gh.check_runs_by_ref[HEAD2] = [_run(HEAD2)]
        await store.acquire_lease(f"merge:{REPO}:main", "factory", 3600)
        res = await _controller(store, gh).attempt_merge(i2)
        assert res["merged"] is True
        assert (await store.get_issue(i2))["state"] == "VERIFYING_BASE"
        assert await store.lease_holder(f"merge:{REPO2}:main") == "factory"
        assert await store.lease_holder(f"merge:{REPO}:main") == "factory"

    async def test_lease_per_repo_base_reverse(self, store):
        # REPO2 上的租约不挡 REPO；REPO 合并后两把租约并存
        i1 = await _make_mergeable_issue(store, gh_no=306, pr_number=PR_NUM)
        gh = FakeMergeGh()
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.check_runs = list(GREEN)
        await store.set_feature_flags(REPO, auto_merge=True)
        await store.acquire_lease(f"merge:{REPO2}:main", "factory", 3600)
        res = await _controller(store, gh).attempt_merge(i1)
        assert res["merged"] is True
        assert await store.lease_holder(f"merge:{REPO2}:main") == "factory"
        assert await store.lease_holder(f"merge:{REPO}:main") == "factory"

    async def test_restart_blocks_second_issue_via_db_lease(self, store):
        i1 = await _make_mergeable_issue(store, gh_no=307,
                                         pr_number=PR_NUM)
        i2 = await _make_mergeable_issue(store, gh_no=308,
                                         pr_number=PR_NUM2)
        gh = FakeMergeGh()
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.prs[PR_NUM2] = {"head": {"sha": HEAD}}
        gh.check_runs = list(GREEN)
        await store.set_feature_flags(REPO, auto_merge=True)
        mc_a = _controller(store, gh)
        assert (await mc_a.attempt_merge(i1))["merged"] is True
        # 重启模拟：新控制器内存层为空，DB 租约仍挡同 (repo, base)
        mc_b = _controller(store, gh)
        res2 = await mc_b.attempt_merge(i2)
        assert res2 == {"merged": False,
                        "reason": "prior-base-in-progress"}
        assert await store.lease_holder(f"merge:{REPO}:main") == "factory"
        evs = await store.events("merge_refused", i2)
        assert any(e["result"] ==
                   "prior-base-in-progress;lease-holder=factory"
                   for e in evs)

    async def test_release_after_verify_across_instances(self, store):
        i1 = await _make_mergeable_issue(store, gh_no=308,
                                         pr_number=PR_NUM)
        i2 = await _make_mergeable_issue(store, gh_no=309,
                                         pr_number=PR_NUM2)
        gh = FakeMergeGh()
        gh.prs[PR_NUM] = {"head": {"sha": HEAD}}
        gh.prs[PR_NUM2] = {"head": {"sha": HEAD}}
        gh.check_runs = list(GREEN)
        await store.set_feature_flags(REPO, auto_merge=True)
        mc_a = _controller(store, gh)
        assert (await mc_a.attempt_merge(i1))["merged"] is True
        mc_b = _controller(store, gh)
        assert (await mc_b.attempt_merge(i2))["reason"] == \
            "prior-base-in-progress"
        # 新实例可释放 DB 租约（内存 discard 无命中 + DB 释放成功）
        assert await mc_b.release_after_verify(i1) is True
        assert await store.lease_holder(f"merge:{REPO}:main") is None
        res = await mc_b.attempt_merge(i2)
        assert res["merged"] is True
        assert (await store.get_issue(i2))["state"] == "VERIFYING_BASE"
