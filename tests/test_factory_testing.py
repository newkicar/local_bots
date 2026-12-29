"""#70 蜂群测试工作流测试：纯函数（models/gates）+ store 台账 + 编排器集成。

纪律：临时目录一律 os.makedirs 自建（tests/tmp_workspace/，WinError 5 禁
tmp_path/tempfile）；git/gh 全部 fake runner（argv 记录），零真实子进程。
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid

import pytest

from app.factory.github import GhResult, GitHubGateway
from app.factory.janitor import Janitor
from app.factory.store import FactoryStore
from app.factory.testing import campaign as campaign_mod
from app.factory.testing import identities as identities_mod
from app.factory.testing import models as models_mod
from app.factory.testing.campaign import CampaignError, CampaignOrchestrator
from app.factory.testing.gates import (
    build_summary,
    classify_defect,
    defect_dedup_key,
    gate_verdict_from_defects,
    group_defects,
    validate_evidence_argv,
)
from app.factory.testing.identities import (
    build_coordinator_descriptor,
    build_tester_descriptor,
    coordinator_agent_id,
)
from app.factory.testing.models import (
    DEFAULT_TESTING_CONFIG,
    default_testing_config,
    diff_scope_violations,
    extract_test_files,
    is_report_path,
    is_test_path,
    merge_testing_config,
    parse_report,
    severity_rank,
    validate_config_patch,
)
from app.factory.worktrees import GitResult, WorktreeManager

BASE = os.path.join(os.path.dirname(__file__), "tmp_workspace")
REPO = "newkicar/local-dots-test70"
SHA = "abcdef1234567890abcdef1234567890abcdef12"
SHA2 = "1111111111222222222233333333334444444444"


# ============================================================
# Fake gh / git / task manager
# ============================================================

class FakeGh2:
    """记录 argv；issue create / pr create 返回 URL；open issue 清单可注入。"""

    def __init__(self, open_issues: list[dict] | None = None, *,
                 labels_fail: bool = False) -> None:
        self.calls: list[tuple] = []
        self.open_issues = open_issues or []
        self.labels_fail = labels_fail
        self.issue_counter = 100
        self.pr_counter = 10

    async def run(self, args: list[str], *, timeout: float = 60.0) -> GhResult:
        a = tuple(args)
        self.calls.append(a)
        if a[0] == "--version":
            return GhResult(True, 0, "gh version 2.60.0\n", "")
        if a[0] == "auth" and a[1] == "status":
            return GhResult(True, 0, "Logged in to github.com as test\n", "")
        if a[0] == "api" and any("issues?state=open" in x for x in a):
            return GhResult(True, 0, json.dumps(self.open_issues), "")
        if a[0] == "issue" and a[1] == "create":
            if self.labels_fail and "--label" in a:
                return GhResult(False, 1, "",
                                "gh: label not found (simulated)")
            self.issue_counter += 1
            return GhResult(True, 0,
                            f"https://github.com/x/y/issues/{self.issue_counter}",
                            "")
        if a[0] == "pr" and a[1] == "create":
            self.pr_counter += 1
            return GhResult(True, 0,
                            f"https://github.com/x/y/pull/{self.pr_counter}", "")
        return GhResult(True, 0, "{}", "")


class FakeGit2:
    """按动词分发的假 git runner：diff/show 内容可注入，其余恒 ok。"""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.diff_files: list[str] = []
        self.show_contents: dict[str, str] = {}

    async def run(self, args: list[str], *, timeout: float = 120.0) -> GitResult:
        args = tuple(args)
        self.calls.append(args)
        verb = args[2] if len(args) > 2 else ""
        if verb == "diff":
            return GitResult(True, 0, "\n".join(self.diff_files), "")
        if verb == "show":
            content = self.show_contents.get(args[3])
            if content is None:
                return GitResult(False, 1, "", "bad path")
            return GitResult(True, 0, content, "")
        return GitResult(True, 0, "", "")


class FakeTM:
    """假任务面：create_task 记录 kwargs 并分配 queued 任务。"""

    def __init__(self) -> None:
        self.created: list[dict] = []
        self.tasks: dict[str, dict] = {}
        self._n = 0

    async def create_task(self, **kw) -> dict:
        self._n += 1
        tid = f"T-fake-{self._n}"
        self.created.append(kw)
        self.tasks[tid] = {"task_id": tid, "status": "queued"}
        return {"task_id": tid, "runs": [{"run_id": "R-" + tid}]}

    async def get_task(self, tid: str) -> dict | None:
        return self.tasks.get(tid)


def _defect(sev: str = "CRITICAL", root: str = "根因A", **over) -> dict:
    d = {"severity": sev, "title": f"缺陷·{root}", "expected": "预期",
         "actual": "实际", "reproduction": "步骤1：跑 X", "evidence": "cmd → 输出",
         "fix_direction": "修复方向", "root_cause": root,
         "suspected_environment": False}
    d.update(over)
    return d


def _write_report(run: dict, defects: list[dict] | None = None,
                  *, with_file: bool = True) -> None:
    wt = run["worktree_path"]
    dim = run["dimension"]
    if not with_file:
        return
    d = os.path.join(wt, ".swarm-test")
    os.makedirs(d, exist_ok=True)
    report = {
        "dimension": dim, "target_sha": SHA[:12], "mode": "full",
        "coverage": "单测面", "counts": {"total": 3, "passed": 2, "failed": 1,
                                         "skipped": 0},
        "defects": defects if defects is not None else [_defect()],
        "uncovered": [],
        "test_code": {"paths": [f"tests/test_{dim}.py"],
                      "command": "python -m pytest tests/",
                      "command_argv": ["python", "-m", "pytest", "tests/"]},
        "summary": "ok",
    }
    with open(os.path.join(d, f"report-{dim}.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False)


# ============================================================
# 编排器环境 fixture
# ============================================================

@pytest.fixture
async def env():
    d = os.path.join(BASE, "testing_" + uuid.uuid4().hex[:8])
    os.makedirs(d, exist_ok=True)
    store = FactoryStore(os.path.join(d, "factory.db"))
    await store.init()
    clone = os.path.join(d, "clone")
    wts = os.path.join(d, "wts")
    os.makedirs(clone, exist_ok=True)
    os.makedirs(wts, exist_ok=True)
    await store.upsert_project(REPO, name="test70", default_branch="main",
                               local_clone_path=clone, worktree_root=wts,
                               base_ref="main")
    await store.set_feature_flags(REPO, enabled=True)
    gh = FakeGh2()
    git = FakeGit2()
    tm = FakeTM()
    wtm = WorktreeManager(store, git)
    orch = CampaignOrchestrator(store, GitHubGateway(runner=gh), wtm, tm,
                                git_runner=git)
    return {"store": store, "gh": gh, "git": git, "tm": tm, "wtm": wtm,
            "orch": orch, "dir": d, "wts": wts}


async def _complete_all(e, cid: str, *, diff_files: list[str] | None = None,
                        defects: list[dict] | None = None,
                        write: bool = True) -> None:
    """逐个把 running run 推到 completed（触发收集 + 补位泵送）。"""
    for _ in range(30):
        runs = await e["store"].list_campaign_runs(cid)
        running = [r for r in runs if r["state"] == "running"]
        if not running:
            return
        r = running[0]
        dim = r["dimension"]
        e["git"].diff_files = diff_files if diff_files is not None else [
            f"tests/test_{dim}.py", f".swarm-test/report-{dim}.json"]
        if write:
            _write_report(r, defects)
        await e["orch"].on_task_state(
            {"type": "task_state", "task_id": r["task_id"], "to": "completed"})


async def _ok_argv(rc: int = 0, tail: str = "1 passed"):
    async def _run(argv, *, cwd, timeout):
        return rc, tail
    return _run


# ============================================================
# A. 纯函数：models
# ============================================================

def test_default_config_shape():
    cfg = default_testing_config()
    assert cfg == DEFAULT_TESTING_CONFIG
    assert cfg["post_merge_audit"] is True
    assert cfg["pre_merge_gate"] is False
    assert cfg["externalize"] is True
    assert cfg["concurrency"] == 2
    # 默认 4 开 3 关
    on = {k for k, v in cfg["dimensions"].items() if v}
    assert on == {"functional", "boundary", "exception", "regression"}
    # 深拷贝独立
    cfg["dimensions"]["functional"] = False
    assert DEFAULT_TESTING_CONFIG["dimensions"]["functional"] is True


def test_merge_testing_config_overrides_and_clamps():
    merged = merge_testing_config(
        {"post_merge_audit": False, "concurrency": 99,
         "dimensions": {"performance": True}, "case_budget": 0})
    assert merged["post_merge_audit"] is False
    assert merged["concurrency"] == 8          # 钳制上限
    assert merged["dimensions"]["performance"] is True
    assert merged["case_budget"] == 1          # 钳制下限
    assert merged["dimensions"]["functional"] is True  # 未提及维度保留缺省


def test_validate_config_patch_rejects_unknown():
    ok = validate_config_patch({"post_merge_audit": False,
                                "dimensions": {"boundary": False},
                                "concurrency": 3})
    assert ok == {"post_merge_audit": False,
                  "dimensions": {"boundary": False}, "concurrency": 3}
    with pytest.raises(ValueError):
        validate_config_patch({"nope": 1})
    with pytest.raises(ValueError):
        validate_config_patch({"dimensions": {"nope": True}})
    with pytest.raises(ValueError):
        validate_config_patch({"concurrency": 0})
    with pytest.raises(ValueError):
        validate_config_patch({"post_merge_audit": "yes"})
    with pytest.raises(TypeError):
        validate_config_patch({"dimensions": {"functional": "yes"}})
    with pytest.raises(TypeError):
        validate_config_patch({"dimensions": "nope"})
    with pytest.raises(TypeError):
        validate_config_patch({"concurrency": "3"})
    with pytest.raises(TypeError):
        validate_config_patch(["not", "a", "dict"])


def test_test_path_classification():
    assert is_test_path("tests/test_a.py")
    assert is_test_path("test/unit/test_b.py")
    assert is_test_path("tests/conftest.py")
    assert is_test_path("app/foo_test.py")
    assert is_test_path("test_x.py")
    assert not is_test_path("app/main.py")
    assert not is_test_path("docs/guide.md")
    assert not is_test_path("")
    assert is_report_path(".swarm-test/report-functional.json")
    assert not is_report_path("tests/test_a.py")


def test_diff_scope_and_extraction():
    files = ["tests/test_a.py", ".swarm-test/report-functional.json",
             "app/main.py", "tests\\test_b.py"]
    assert diff_scope_violations(files) == ["app/main.py"]
    assert diff_scope_violations(["tests/a.py", ".swarm-test/x.json"]) == []
    extracted = extract_test_files(files)
    assert "tests/test_a.py" in extracted
    assert "app/main.py" not in extracted
    assert not any(x.startswith(".swarm-test") for x in extracted)


def test_parse_report_validation():
    bad_json, err = parse_report("{not json")
    assert bad_json is None and err
    missing, err2 = parse_report(json.dumps({"dimension": "x"}))
    assert missing is None and "counts" in err2
    good, err3 = parse_report(json.dumps(
        {"dimension": "x", "counts": {}, "defects": []}))
    assert good is not None and err3 is None
    empty, err4 = parse_report(None)
    assert empty is None and err4


def test_severity_rank_unknown_last():
    assert severity_rank("CRITICAL") < severity_rank("HIGH")
    assert severity_rank("MEDIUM") < severity_rank("LOW")
    assert severity_rank("WEIRD") > severity_rank("LOW")
    assert severity_rank(None) > severity_rank("LOW")


def test_test_instruction_content():
    text = models_mod.test_instruction(
        repo_id=REPO, campaign_id="CAM-x", run_id="CR-x", dimension="boundary",
        sha=SHA, worktree_path=r"D:\wt\x", branch="factory/test/x-boundary",
        mode="full", budget=25, report_rel_path=".swarm-test/report-boundary.json")
    assert "边界条件" in text          # 对抗性维度标签
    assert "对抗性思维" in text        # 边界/异常维度专属提示
    assert "严禁修改业务源码" in text  # 纪律入工作单
    assert "25" in text               # 用例预算
    assert SHA[:12] in text           # 钉死目标
    plain = models_mod.test_instruction(
        repo_id=REPO, campaign_id="C", run_id="R", dimension="functional",
        sha=SHA, worktree_path="w", branch="b", mode="full", budget=10,
        report_rel_path="r")
    assert "对抗性思维" not in plain


# ============================================================
# B. 纯函数：gates
# ============================================================

def test_validate_evidence_argv_whitelist():
    assert validate_evidence_argv(["python", "-m", "pytest", "tests/a.py"]) \
        == ["python", "-m", "pytest", "tests/a.py"]
    assert validate_evidence_argv(
        ["pytest", "-x", "--timeout=60", "tests/"]) is not None
    # 非白名单命令 / shell 形态 / 路径逃逸 → None
    assert validate_evidence_argv(["bash", "-c", "rm -rf /"]) is None
    assert validate_evidence_argv(["python", "-m", "pytest", "../secrets"]) is None
    assert validate_evidence_argv(["python", "-m", "pytest", "-c;whoami"]) is None
    assert validate_evidence_argv(["python", "-m", "pytest", "C:\\x"]) is None
    assert validate_evidence_argv("python -m pytest") is None
    assert validate_evidence_argv([]) is None


def test_classify_defect_rules():
    d = _defect()
    assert classify_defect(d, "functional", evidence_verified=True) \
        == ("confirmed", None)
    # 无复现材料 → risk
    assert classify_defect(_defect(reproduction=""), "functional",
                           evidence_verified=True)[0] == "risk"
    # 证据未复跑验证 → risk
    assert classify_defect(d, "functional", evidence_verified=False)[0] == "risk"
    # 性能/并发维度恒 risk（共识 13）
    assert classify_defect(d, "performance", evidence_verified=True)[0] == "risk"
    assert classify_defect(d, "concurrency", evidence_verified=True)[0] == "risk"
    # 环境嫌疑 → environment
    assert classify_defect(_defect(suspected_environment=True), "functional",
                           evidence_verified=True)[0] == "environment"


def test_dedup_key_stable_and_distinct():
    k1 = defect_dedup_key(REPO, "根因A", "标题一")
    k2 = defect_dedup_key(REPO, "根因A", "标题二")  # 根因相同 → 同键
    assert k1 == k2
    assert defect_dedup_key(REPO, "根因B", "标题一") != k1
    assert defect_dedup_key("other/repo", "根因A", "x") != k1
    # 根因缺失回落标题；标题空白折叠归一（"同一  标题" == "同一 标题"）
    assert defect_dedup_key(REPO, None, "同一 标题") \
        == defect_dedup_key(REPO, "", "同一  标题")
    assert defect_dedup_key(REPO, None, "甲标题") \
        != defect_dedup_key(REPO, None, "乙标题")


def test_group_defects_merges_same_root():
    rows = [
        {"dedup_key": "k1", "severity": "HIGH", "title": "一", "classification": "risk",
         "run_id": "CR-1", "dimension": "functional", "root_cause": "r"},
        {"dedup_key": "k1", "severity": "CRITICAL", "title": "一", "classification": "confirmed",
         "run_id": "CR-2", "dimension": "boundary", "root_cause": "r"},
    ]
    groups = group_defects(REPO, rows)
    assert len(groups) == 1
    g = groups[0]
    assert g["severity"] == "CRITICAL"            # 取最高
    assert g["classification"] == "confirmed"     # confirmed 优先
    assert len(g["discoverers"]) == 2             # 保留所有发现者


def test_build_summary_blocking_and_blind_spots():
    campaign = {"campaign_id": "CAM-x", "repo_id": REPO, "target_sha": SHA,
                "mode": "full", "trigger": "manual"}
    runs = [{"run_id": "CR-1", "dimension": "functional", "state": "reported",
             "verdict": "valid"},
            {"run_id": "CR-2", "dimension": "boundary", "state": "invalid",
             "verdict": "invalid-scope"}]
    defects = [{"classification": "confirmed", "severity": "CRITICAL",
                "title": "阻断", "dedup_key": "k"}]
    summary = build_summary(
        campaign=campaign, runs=runs, defects=defects,
        reports={"CR-1": {"uncovered": [{"area": "X", "reason": "Y"}]}},
        evidence_ok={"CR-1": False})
    assert summary["conclusion"] == "release-blocked"
    assert summary["blocking"][0]["title"] == "阻断"
    kinds = {b["kind"] for b in summary["blind_spots"]}
    assert "run-invalid" in kinds and "evidence-unverified" in kinds


def test_build_summary_ready():
    summary = build_summary(
        campaign={"campaign_id": "C", "repo_id": REPO, "target_sha": SHA,
                  "mode": "full", "trigger": "manual"},
        runs=[], defects=[], reports={}, evidence_ok={})
    assert summary["conclusion"] == "release-ready"


def test_gate_verdict_from_defects():
    rows = [
        {"defect_id": "DF-1", "title": "a", "severity": "CRITICAL",
         "classification": "confirmed"},
        {"defect_id": "DF-2", "title": "b", "severity": "HIGH",
         "classification": "confirmed"},
        {"defect_id": "DF-3", "title": "c", "severity": "CRITICAL",
         "classification": "risk"},  # 风险不定罪
    ]
    v = gate_verdict_from_defects(rows)
    assert [x["defect_id"] for x in v["blocking"]] == ["DF-1"]
    assert [x["defect_id"] for x in v["warning"]] == ["DF-2"]


# ============================================================
# C. 身份
# ============================================================

def test_identity_ids_and_descriptors():
    assert identities_mod.tester_agent_id("codex", "boundary") == "codex:tester:boundary"
    assert coordinator_agent_id("codex") == "codex:coordinator"
    assert coordinator_agent_id("") == "codex:coordinator"  # 空值回落
    desc = build_tester_descriptor("codex", "boundary")
    assert desc["agent_id"] == "codex:tester:boundary"
    assert desc["source_id"] == "tester:boundary"
    assert desc["source_scope"] == "builtin"
    assert desc["metadata"]["role"] == "tester:boundary"
    coord = build_coordinator_descriptor("codex")
    assert coord["agent_id"] == "codex:coordinator"
    assert coord["source_id"] == "coordinator"


# ============================================================
# D. store 台账
# ============================================================

async def test_store_testing_config_crud(env):
    store = env["store"]
    cfg = await store.get_testing_config(REPO)
    assert cfg == DEFAULT_TESTING_CONFIG
    merged = await store.set_testing_config(REPO, {"concurrency": 4,
                                                   "dimensions": {"performance": True}})
    assert merged["concurrency"] == 4
    assert merged["dimensions"]["performance"] is True
    again = await store.get_testing_config(REPO)
    assert again["concurrency"] == 4  # 持久化
    with pytest.raises(ValueError):
        await store.set_testing_config(REPO, {"bogus": 1})
    with pytest.raises(KeyError):
        await store.get_testing_config("no/such-repo")


async def test_store_campaign_run_defect_crud(env):
    store = env["store"]
    camp = await store.create_campaign(REPO, SHA, "full", "manual")
    assert camp["state"] == "running"
    run = await store.create_campaign_run(camp["campaign_id"], REPO, "functional")
    assert run["state"] == "pending"
    with pytest.raises(ValueError):
        await store.update_campaign_run(run["run_id"], bogus=1)
    await store.update_campaign_run(run["run_id"], state="running",
                                    task_id="T-1", branch="b",
                                    worktree_path="w")
    got = await store.find_run_by_task("T-1")
    assert got is not None and got["run_id"] == run["run_id"]
    # 缺陷 upsert：同 (campaign, dedup_key) 单行；gh 链接不被汇总重写
    d1 = await store.record_defect(
        camp["campaign_id"], REPO, dedup_key="k1", severity="HIGH",
        classification="confirmed", title="t", run_id=run["run_id"],
        dimension="functional")
    await store.set_defect_issue(d1["defect_id"], 7, "https://x/7")
    d2 = await store.record_defect(
        camp["campaign_id"], REPO, dedup_key="k1", severity="CRITICAL",
        classification="confirmed", title="t2")
    assert d2["defect_id"] == d1["defect_id"]
    assert d2["gh_issue_number"] == 7  # 链接保留
    assert d2["severity"] == "CRITICAL"  # 其余字段取最新
    rows = await store.list_defects(campaign_id=camp["campaign_id"])
    assert len(rows) == 1
    found = await store.find_defect_by_dedup(REPO, "k1")
    assert found is not None and found["gh_issue_url"] == "https://x/7"
    assert await store.find_defect_by_dedup(REPO, "k-other") is None
    # campaign 状态与 PR 字段
    done = await store.set_campaign_state(
        camp["campaign_id"], "done", pr_number=3, pr_url="https://x/pr/3")
    assert done["state"] == "done" and done["pr_number"] == 3


# ============================================================
# E. 编排器集成
# ============================================================

async def test_campaign_rolling_cap_and_dispatch(env):
    e = env
    res = await e["orch"].start_campaign(REPO, SHA)
    assert res["skipped"] is None
    cid = res["campaign"]["campaign_id"]
    runs = await e["store"].list_campaign_runs(cid)
    assert len(runs) == 4  # 默认 4 维度
    assert sum(1 for r in runs if r["state"] == "running") == 2  # 缺省并发 2
    assert sum(1 for r in runs if r["state"] == "pending") == 2
    # tester 身份 + 写授权 + 工作单
    for kw in e["tm"].created:
        assert ":tester:" in kw["agent_id"]
        assert kw["writes_authorized"] is True
        assert "Tester" in kw["instruction"]
    # 终态一个 → 补位一个
    running = [r for r in runs if r["state"] == "running"]
    r0 = running[0]
    e["git"].diff_files = []
    await e["orch"].on_task_state(
        {"type": "task_state", "task_id": r0["task_id"], "to": "failed"})
    assert len(e["tm"].created) == 3  # 补位派发


async def test_campaign_duplicate_and_validation(env):
    e = env
    await e["orch"].start_campaign(REPO, SHA)
    res2 = await e["orch"].start_campaign(REPO, SHA)
    assert res2["skipped"] == "duplicate"  # 同 repo+sha 去重
    with pytest.raises(CampaignError):
        await e["orch"].start_campaign(REPO, "not-a-sha")
    # 工厂开关关闭 → fail-closed
    await e["store"].set_feature_flags(REPO, enabled=False)
    with pytest.raises(CampaignError):
        await e["orch"].start_campaign(REPO, SHA2)


async def test_campaign_full_chain_happy(env, monkeypatch):
    e = env
    monkeypatch.setattr(campaign_mod, "_run_argv", await _ok_argv(0))
    res = await e["orch"].start_campaign(REPO, SHA)
    cid = res["campaign"]["campaign_id"]
    await _complete_all(e, cid)
    camp = await e["store"].get_campaign(cid)
    assert camp["state"] == "done"
    # 4 run 同根因 → 缺陷台账去重为 1 行且已外化
    defects = await e["store"].list_defects(campaign_id=cid)
    assert len(defects) == 1
    d = defects[0]
    assert d["classification"] == "confirmed" and d["severity"] == "CRITICAL"
    assert d["gh_issue_number"] == 101
    # 外化带严重度标签；标签失败回落路径另测
    issue_calls = [c for c in e["gh"].calls if c[:2] == ("issue", "create")]
    assert len(issue_calls) == 1
    assert "--label" in issue_calls[0]
    # tests-only PR：只含测试代码（报告目录不入 PR）
    assert camp["pr_number"] == 11
    pr_calls = [c for c in e["gh"].calls if c[:2] == ("pr", "create")]
    assert len(pr_calls) == 1
    assert "--head" in pr_calls[0]
    # 汇总：确认 CRITICAL → release-blocked；盲区含无（全部有效 run）
    summary = json.loads(camp["summary_json"])
    assert summary["conclusion"] == "release-blocked"
    assert summary["defect_counts"]["confirmed"] == 1
    # run 台账：全部 reported + 证据已验证
    runs = await e["store"].list_campaign_runs(cid)
    for r in runs:
        assert r["state"] == "reported" and r["verdict"] == "valid"
        wrapper = json.loads(r["report_json"])
        assert wrapper["evidence_verified"] is True
    # 验证 worktree 已回收（removed 终态），run worktree 保留待 janitor
    all_wt = await e["store"].list_all_worktrees()
    states = {(r["issue_id"], r["state"]) for r in all_wt}
    assert any(k[0].startswith("verify-") and k[1] == "removed" for k in states)
    assert any(k[0].startswith("CR-") and k[1] == "ready" for k in states)


async def test_campaign_invalid_scope_and_no_commit(env, monkeypatch):
    e = env
    monkeypatch.setattr(campaign_mod, "_run_argv", await _ok_argv(0))
    res = await e["orch"].start_campaign(REPO, SHA)
    cid = res["campaign"]["campaign_id"]
    runs = await e["store"].list_campaign_runs(cid)
    r0 = next(r for r in runs if r["state"] == "running")
    # 越界改动 → invalid-scope
    e["git"].diff_files = ["app/main.py", "tests/test_x.py"]
    await e["orch"].on_task_state(
        {"type": "task_state", "task_id": r0["task_id"], "to": "completed"})
    got = await e["store"].get_campaign_run(r0["run_id"])
    assert got["state"] == "invalid" and got["verdict"] == "invalid-scope"
    # 无提交 → invalid
    r1 = next(r for r in await e["store"].list_campaign_runs(cid)
              if r["state"] == "running")
    e["git"].diff_files = []
    await e["orch"].on_task_state(
        {"type": "task_state", "task_id": r1["task_id"], "to": "completed"})
    got = await e["store"].get_campaign_run(r1["run_id"])
    assert got["state"] == "invalid" and got["verdict"] == "invalid"


async def test_campaign_invalid_report(env, monkeypatch):
    e = env
    monkeypatch.setattr(campaign_mod, "_run_argv", await _ok_argv(0))
    res = await e["orch"].start_campaign(REPO, SHA)
    cid = res["campaign"]["campaign_id"]
    runs = await e["store"].list_campaign_runs(cid)
    r0 = next(r for r in runs if r["state"] == "running")
    e["git"].diff_files = [f"tests/test_{r0['dimension']}.py"]
    # diff 合规但报告文件缺失 → invalid-report
    await e["orch"].on_task_state(
        {"type": "task_state", "task_id": r0["task_id"], "to": "completed"})
    got = await e["store"].get_campaign_run(r0["run_id"])
    assert got["state"] == "invalid" and got["verdict"] == "invalid-report"


async def test_campaign_evidence_fail_demotes(env, monkeypatch):
    e = env
    monkeypatch.setattr(campaign_mod, "_run_argv", await _ok_argv(2, "boom"))
    res = await e["orch"].start_campaign(REPO, SHA)
    cid = res["campaign"]["campaign_id"]
    await _complete_all(e, cid)
    defects = await e["store"].list_defects(campaign_id=cid)
    # 同根因去重 1 行；复跑失败 → confirmed 降级 risk
    assert len(defects) == 1
    assert defects[0]["classification"] == "risk"
    camp = await e["store"].get_campaign(cid)
    summary = json.loads(camp["summary_json"])
    assert summary["conclusion"] == "release-ready"  # 无确认缺陷
    kinds = {b["kind"] for b in summary["blind_spots"]}
    assert "evidence-unverified" in kinds
    # 无确认缺陷 → 不外化
    assert not [c for c in e["gh"].calls if c[:2] == ("issue", "create")]


async def test_campaign_environment_defect_not_externalized(env, monkeypatch):
    e = env
    monkeypatch.setattr(campaign_mod, "_run_argv", await _ok_argv(0))
    res = await e["orch"].start_campaign(REPO, SHA)
    cid = res["campaign"]["campaign_id"]
    await _complete_all(e, cid, defects=[_defect(suspected_environment=True)])
    defects = await e["store"].list_defects(campaign_id=cid)
    assert len(defects) == 1
    assert defects[0]["classification"] == "environment"
    assert defects[0]["gh_issue_number"] is None  # 环境项不外化
    camp = await e["store"].get_campaign(cid)
    summary = json.loads(camp["summary_json"])
    assert summary["conclusion"] == "release-ready"
    assert len(summary["environments"]) == 1


async def test_campaign_externalize_dedup_by_marker(env, monkeypatch):
    e = env
    monkeypatch.setattr(campaign_mod, "_run_argv", await _ok_argv(0))
    # 先算出去重标记：同根因缺陷的 issue 已存在（正文带标记）
    key = defect_dedup_key(REPO, "根因A", None)
    e["gh"].open_issues = [
        {"number": 42, "title": "既有", "state": "open",
         "body": f"<!-- swarm-test-dedup: {key} -->\n旧内容",
         "html_url": "https://github.com/x/y/issues/42"},
    ]
    res = await e["orch"].start_campaign(REPO, SHA)
    cid = res["campaign"]["campaign_id"]
    await _complete_all(e, cid)
    defects = await e["store"].list_defects(campaign_id=cid)
    assert defects[0]["gh_issue_number"] == 42  # 复用既有 issue
    assert not [c for c in e["gh"].calls if c[:2] == ("issue", "create")]


async def test_campaign_label_fallback(env, monkeypatch):
    e = env
    e["gh"].labels_fail = True  # 带标签建单失败 → 无标签重试
    monkeypatch.setattr(campaign_mod, "_run_argv", await _ok_argv(0))
    res = await e["orch"].start_campaign(REPO, SHA)
    cid = res["campaign"]["campaign_id"]
    await _complete_all(e, cid)
    defects = await e["store"].list_defects(campaign_id=cid)
    assert defects[0]["gh_issue_number"] == 101
    issue_calls = [c for c in e["gh"].calls if c[:2] == ("issue", "create")]
    assert len(issue_calls) == 2  # 失败一次 + 回落重试一次
    assert "--label" in issue_calls[0] and "--label" not in issue_calls[1]


async def test_campaign_gate_verdict(env, monkeypatch):
    e = env
    monkeypatch.setattr(campaign_mod, "_run_argv", await _ok_argv(0))
    res = await e["orch"].start_campaign(REPO, SHA)
    cid = res["campaign"]["campaign_id"]
    await _complete_all(e, cid)  # 确认 CRITICAL 战役
    # 门禁默认关 → 放行
    assert await e["orch"].gate_verdict(REPO, SHA) is None
    await e["store"].set_testing_config(REPO, {"pre_merge_gate": True})
    v = await e["orch"].gate_verdict(REPO, SHA)
    assert v is not None and v["campaign_id"] == cid
    assert len(v["blocking"]) == 1  # 确认 CRITICAL → 阻断
    # 无战役的 SHA → 放行（门不因缺失而阻断）
    assert await e["orch"].gate_verdict(REPO, SHA2) is None


async def test_post_merge_trigger(env, monkeypatch):
    e = env
    calls: list[tuple] = []

    async def recorder(repo_id, sha, **kw):
        calls.append((repo_id, sha))
        return {"campaign": {}, "runs": [], "skipped": None}

    monkeypatch.setattr(e["orch"], "start_campaign", recorder)
    await e["orch"].maybe_start_post_merge(REPO, SHA)
    await asyncio.sleep(0.02)  # 后台任务派发
    assert calls == [(REPO, SHA)]
    # 同 sha 已有战役 → 去重跳过
    await e["store"].create_campaign(REPO, SHA, "full", "post-merge")
    await e["orch"].maybe_start_post_merge(REPO, SHA)
    await asyncio.sleep(0.02)
    assert len(calls) == 1
    # 配置关闭 → 不触发
    await e["store"].set_testing_config(REPO, {"post_merge_audit": False})
    await e["orch"].maybe_start_post_merge(REPO, SHA2)
    await asyncio.sleep(0.02)
    assert len(calls) == 1


async def test_recover_on_startup_reconciles(env, monkeypatch):
    e = env
    monkeypatch.setattr(campaign_mod, "_run_argv", await _ok_argv(0))
    res = await e["orch"].start_campaign(REPO, SHA)
    cid = res["campaign"]["campaign_id"]
    runs = await e["store"].list_campaign_runs(cid)
    running = [r for r in runs if r["state"] == "running"]
    # 模拟重启：其中一个任务实际已 completed
    r0 = running[0]
    dim = r0["dimension"]
    e["git"].diff_files = [f"tests/test_{dim}.py",
                           f".swarm-test/report-{dim}.json"]
    _write_report(r0)
    e["tm"].tasks[r0["task_id"]]["status"] = "completed"
    orch2 = CampaignOrchestrator(
        e["store"], GitHubGateway(runner=e["gh"]), e["wtm"], e["tm"],
        git_runner=e["git"])
    await orch2.recover_on_startup()
    got = await e["store"].get_campaign_run(r0["run_id"])
    assert got["state"] == "reported"  # 对账收集完成


async def test_task_failed_marks_run_failed(env):
    e = env
    res = await e["orch"].start_campaign(REPO, SHA)
    cid = res["campaign"]["campaign_id"]
    runs = await e["store"].list_campaign_runs(cid)
    r0 = next(r for r in runs if r["state"] == "running")
    await e["orch"].on_task_state(
        {"type": "task_state", "task_id": r0["task_id"], "to": "cancelled"})
    got = await e["store"].get_campaign_run(r0["run_id"])
    assert got["state"] == "failed" and got["verdict"] == "failed"


async def test_reported_state_routes_as_success(env, monkeypatch):
    """fix：reported（completed 的下游迁移，GET /api/tasks/{id} 读取触发）
    必须同 completed 一样走成功收集，否则 view-first 读取后对账漏跑。"""
    e = env
    monkeypatch.setattr(campaign_mod, "_run_argv", await _ok_argv(0))
    res = await e["orch"].start_campaign(REPO, SHA)
    cid = res["campaign"]["campaign_id"]
    runs = await e["store"].list_campaign_runs(cid)
    r0 = next(r for r in runs if r["state"] == "running")
    dim = r0["dimension"]
    e["git"].diff_files = [f"tests/test_{dim}.py",
                           f".swarm-test/report-{dim}.json"]
    _write_report(r0)
    await e["orch"].on_task_state(
        {"type": "task_state", "task_id": r0["task_id"], "to": "reported"})
    got = await e["store"].get_campaign_run(r0["run_id"])
    assert got["state"] == "reported" and got["verdict"] == "valid"


async def test_recover_on_startup_handles_reported(env, monkeypatch):
    """fix：重启对账时任务已被下游迁移为 reported → 同样收集收尾。"""
    e = env
    monkeypatch.setattr(campaign_mod, "_run_argv", await _ok_argv(0))
    res = await e["orch"].start_campaign(REPO, SHA)
    cid = res["campaign"]["campaign_id"]
    runs = await e["store"].list_campaign_runs(cid)
    r0 = next(r for r in runs if r["state"] == "running")
    dim = r0["dimension"]
    e["git"].diff_files = [f"tests/test_{dim}.py",
                           f".swarm-test/report-{dim}.json"]
    _write_report(r0)
    e["tm"].tasks[r0["task_id"]]["status"] = "reported"
    orch2 = CampaignOrchestrator(
        e["store"], GitHubGateway(runner=e["gh"]), e["wtm"], e["tm"],
        git_runner=e["git"])
    await orch2.recover_on_startup()
    got = await e["store"].get_campaign_run(r0["run_id"])
    assert got["state"] == "reported"


# ============================================================
# F. janitor 战役清理
# ============================================================

async def test_janitor_clean_campaigns(env, monkeypatch):
    e = env
    monkeypatch.setattr(campaign_mod, "_run_argv", await _ok_argv(0))
    res = await e["orch"].start_campaign(REPO, SHA)
    cid = res["campaign"]["campaign_id"]
    await _complete_all(e, cid)
    janitor = Janitor(e["store"], e["git"])
    # dry-run：零写库零删除
    report = await janitor.clean_campaigns(REPO, confirm=False)
    assert report["campaigns"] == 1
    assert report["would_remove"] >= 4  # 4 个 run worktree + PR worktree
    # 实删 + 分支删除（campaign-done 门已满足）
    report2 = await janitor.clean_campaigns(REPO, confirm=True,
                                            delete_branches=True)
    assert report2["worktrees_removed"] >= 4
    assert report2["branches_deleted"] >= 4  # run 分支 + verify 分支 + PR 分支
    removed = [c for c in e["git"].calls if c[2] == "worktree" and c[3] == "remove"]
    assert removed
    branch_dels = [c for c in e["git"].calls
                   if c[2] == "branch" and c[3] == "-D"]
    assert branch_dels
    for c in branch_dels:
        assert c[4].startswith("factory/test/") or c[4].startswith("factory/test-pr/")
    # 台账终态：run worktree removed
    all_wt = await e["store"].list_all_worktrees()
    assert all(r["state"] in ("removed", "pruned") for r in all_wt
               if r["issue_id"].startswith(("CR-", "verify-", "pr-")))


async def test_janitor_clean_campaigns_skips_active(env):
    e = env
    await e["orch"].start_campaign(REPO, SHA)  # running，非 done
    janitor = Janitor(e["store"], e["git"])
    report = await janitor.clean_campaigns(REPO, confirm=True,
                                           delete_branches=True)
    assert report["campaigns"] == 0  # campaign-done 门：活动战役不清理
    assert not [c for c in e["git"].calls if c[2] == "branch"]
