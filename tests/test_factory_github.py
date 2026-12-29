"""工单 06 GitHub Gateway 测试：fake runner 注入 + 各出口 argv 形状/顺序 + 日志脱敏 + fail-closed。

全部测试不碰真实 GitHub；FakeRunner 记录调用序列，业务调用按序取预置结果，
--version / auth status 自动应答（可用 version= / auth= 覆盖以测 fail-closed）。
"""

from __future__ import annotations

import json
import logging
import shutil

import pytest

from app.factory.github import (
    GhAuthError,
    GhError,
    GhMissingError,
    GhResult,
    GitHubGateway,
    SubprocessGhRunner,
    redact_secrets,
)
from app.settings import Settings

REPO = "newkicar/local-dots-factory-test"


class FakeRunner:
    def __init__(self, *results: GhResult, version: GhResult | None = None,
                 auth: GhResult | None = None) -> None:
        self.calls: list[list[str]] = []
        self.results: list[GhResult] = list(results)
        self._version = version
        self._auth = auth

    async def run(self, args: list[str], *, timeout: float = 60.0) -> GhResult:
        self.calls.append(list(args))
        if args and args[0] == "--version":
            return self._version or GhResult(True, 0, "gh version 2.60", "")
        if args[:2] == ["auth", "status"]:
            return self._auth or GhResult(True, 0, "Logged in to github.com", "")
        if self.results:
            return self.results.pop(0)
        return GhResult(True, 0, "", "")


def _json(value: object) -> GhResult:
    return GhResult(True, 0, json.dumps(value, ensure_ascii=False), "")


# 1. fake runner 记录调用形状与顺序 ------------------------------------------------


async def test_fake_runner_records_call_sequence():
    fake = FakeRunner(_json({"number": 42, "title": "x"}),
                      GhResult(True, 0, "https://github.com/o/r/pull/9\n", ""))
    gw = GitHubGateway(fake)
    await gw.read_issue(REPO, 42)
    await gw.create_pr(REPO, title="t", head="h", base="master")
    assert fake.calls[0] == ["--version"]
    assert fake.calls[1] == ["auth", "status"]
    assert fake.calls[2] == ["api", f"repos/{REPO}/issues/42"]
    assert fake.calls[3][:2] == ["pr", "create"]
    assert fake.calls[3].index("--repo") < fake.calls[3].index("--head")


# 2. 读 issue ---------------------------------------------------------------------


async def test_read_issue_parses_json():
    issue = {"number": 42, "title": "do it", "state": "open"}
    gw = GitHubGateway(FakeRunner(_json(issue)))
    assert await gw.read_issue(REPO, 42) == issue


async def test_read_issue_not_found_returns_none():
    fake = FakeRunner(GhResult(False, 1, "", "gh: Not Found (HTTP 404)"))
    gw = GitHubGateway(fake)
    assert await gw.read_issue(REPO, 404) is None


async def test_read_issue_api_error_raises():
    fake = FakeRunner(GhResult(False, 1, "", "HTTP 500 (internal server)"))
    with pytest.raises(GhError):
        await GitHubGateway(fake).read_issue(REPO, 42)


async def test_read_issue_malformed_json_raises():
    fake = FakeRunner(GhResult(True, 0, "oops not json ghp_ABCDEFGHIJKLMNOPQR", ""))
    with pytest.raises(GhError) as exc:
        await GitHubGateway(fake).read_issue(REPO, 42)
    assert "ghp_ABCDEFGHIJKLMNOPQR" not in str(exc.value)


# 3. 建 issue / 建 PR --------------------------------------------------------------


async def test_create_issue_returns_url():
    gw = GitHubGateway(FakeRunner(GhResult(True, 0,
                                           "https://github.com/o/r/issues/9\n", "")))
    assert await gw.create_issue(REPO, "t", "b") == "https://github.com/o/r/issues/9"


async def test_create_pr_builds_argv_and_parses():
    fake = FakeRunner(GhResult(True, 0, "https://github.com/o/r/pull/9\n", ""))
    gw = GitHubGateway(fake)
    out = await gw.create_pr(REPO, title="t", head="wt/42", base="master", body="b")
    argv = fake.calls[-1]
    assert argv[:2] == ["pr", "create"]
    assert argv[argv.index("--head") + 1] == "wt/42"
    assert argv[argv.index("--base") + 1] == "master"
    assert "--json" not in argv  # gh 2.106.0 的 pr create 无 --json 旗标（T17 实跑发现）
    assert out == {"url": "https://github.com/o/r/pull/9", "number": 9}


async def test_create_pr_no_url_in_stdout_raises():
    fake = FakeRunner(GhResult(True, 0, "some text without url", ""))
    with pytest.raises(GhError) as exc:
        await GitHubGateway(fake).create_pr(REPO, title="t", head="h", base="m")
    assert "无 PR URL" in str(exc.value)


async def test_create_issue_no_url_in_stdout_raises():
    fake = FakeRunner(GhResult(True, 0, "some text without url", ""))
    with pytest.raises(GhError) as exc:
        await GitHubGateway(fake).create_issue(REPO, "t", "b")
    assert "无 issue URL" in str(exc.value)


# 4. 合并（显式方法 + head 锁定，ADR-0007） ----------------------------------------


async def test_merge_pr_argv_shape():
    fake = FakeRunner(GhResult(True, 0, "", ""))
    gw = GitHubGateway(fake)
    await gw.merge_pr(REPO, 7, head_commit="deadbeef")
    argv = fake.calls[-1]
    assert argv[:2] == ["pr", "merge"]
    assert "7" in argv
    assert "--merge" in argv
    assert argv[argv.index("--match-head-commit") + 1] == "deadbeef"
    assert "--delete-branch" in argv


@pytest.mark.parametrize("method", ["squash", "rebase"])
async def test_merge_pr_explicit_methods(method):
    fake = FakeRunner(GhResult(True, 0, "", ""))
    await GitHubGateway(fake).merge_pr(REPO, 7, head_commit="x", method=method)
    assert f"--{method}" in fake.calls[-1]


async def test_merge_pr_rejects_unknown_method():
    with pytest.raises(ValueError):
        await GitHubGateway(FakeRunner()).merge_pr(REPO, 7, head_commit="x", method="auto")


async def test_merge_pr_failure_raises_redacted():
    fake = FakeRunner(GhResult(False, 1, "",
                               "Merge failed: head commit mismatch token ghp_ABCDEFGHIJKLMNOPQR"))
    with pytest.raises(GhError) as exc:
        await GitHubGateway(fake).merge_pr(REPO, 7, head_commit="x")
    assert "ghp_ABCDEFGHIJKLMNOPQR" not in str(exc.value)
    assert "***" in str(exc.value)


async def test_merge_failure_logs_are_redacted(caplog):
    token = "ghp_ABCDEFGHIJKLMNOPQR"
    fake = FakeRunner(GhResult(False, 1, "", f"merge failed: {token}"))
    with caplog.at_level(logging.DEBUG, logger="app.factory.github"), pytest.raises(GhError):
        await GitHubGateway(fake).merge_pr(REPO, 7, head_commit="x")
    assert token not in caplog.text


# 5. 读 checks / 仓库设置 ------------------------------------------------------------


async def test_read_checks_returns_runs():
    runs = [{"status": "completed", "conclusion": "success", "name": "ci"}]
    gw = GitHubGateway(FakeRunner(_json({"total_count": 1, "check_runs": runs})))
    assert await gw.read_checks(REPO, "master") == runs


async def test_read_checks_multi_page_merge():
    doc1 = json.dumps({"total_count": 2, "check_runs": [{"name": "a"}]})
    doc2 = json.dumps({"total_count": 2, "check_runs": [{"name": "b"}]})
    fake = FakeRunner(GhResult(True, 0, doc1 + "\n" + doc2, ""))
    runs = await GitHubGateway(fake).read_checks(REPO, "master")
    assert [r["name"] for r in runs] == ["a", "b"]


async def test_read_repo_settings():
    cfg = {"private": True, "default_branch": "master", "permissions": {"admin": True}}
    gw = GitHubGateway(FakeRunner(_json(cfg)))
    assert await gw.read_repo_settings(REPO) == cfg


# 6. fail-closed -------------------------------------------------------------------


async def test_fail_closed_missing_gh():
    fake = FakeRunner(version=GhResult(False, 127, "", "gh: command not found"))
    gw = GitHubGateway(fake)
    with pytest.raises(GhMissingError) as exc:
        await gw.read_issue(REPO, 1)
    assert "gh CLI" in str(exc.value)
    assert fake.calls == [["--version"]]  # 未越界继续调用


async def test_fail_closed_not_logged_in():
    fake = FakeRunner(auth=GhResult(False, 1, "", "X (github.com) 1. Not logged in"))
    gw = GitHubGateway(fake)
    with pytest.raises(GhAuthError):
        await gw.ensure_ready()


# 7. 脱敏 --------------------------------------------------------------------------


@pytest.mark.parametrize("raw,masked", [
    ("ghp_ABC123456789012345", "***"),
    ("github_pat_XYZ_0123456789", "***"),
    ("lsv2_ak_abcdefgh123456", "***"),
    ("no secrets here", "no secrets here"),
])
def test_redact_secrets(raw, masked):
    assert redact_secrets(raw) == masked


# 8. 默认 runner 冒烟（本机有 gh 时） ----------------------------------------------


async def test_default_runner_version_smoke():
    if shutil.which("gh") is None:
        pytest.skip("gh CLI 缺席，跳过默认 runner 冒烟")
    from app.factory.github import SubprocessGhRunner
    r = await SubprocessGhRunner().run(["--version"])
    if not r.ok and "gh executable not found" in r.stderr:
        pytest.skip("gh spawn 被沙箱拦截，跳过默认 runner 冒烟")
    assert r.ok and "gh version" in r.stdout


# 8b. gh 二进制解析（#94：LD_FACTORY_GH_BIN 归位 Settings；runner 只认构造注入） ----


def test_subprocess_runner_default_gh_from_path():
    """无注入 → PATH 上的 gh（runner 不再直读环境变量，#94）。"""
    assert SubprocessGhRunner()._gh == "gh"


def test_subprocess_runner_injected_bin():
    """构造注入完整路径 → 钉位生效（优先级高于 PATH）。"""
    assert SubprocessGhRunner(gh_bin="D:/other/gh.exe")._gh == "D:/other/gh.exe"


def test_settings_gh_bin_from_env(monkeypatch):
    """#94：LD_FACTORY_GH_BIN 环境变量 → Settings.ld_factory_gh_bin（.env.example 纪律单点）。"""
    monkeypatch.setenv("LD_FACTORY_GH_BIN", "D:/bin/gh.exe")
    assert Settings(_env_file=None).ld_factory_gh_bin == "D:/bin/gh.exe"


def test_settings_gh_bin_default_empty(monkeypatch):
    """未配置 → 空串（main.py 据此回退 PATH 解析 "gh"）。"""
    monkeypatch.delenv("LD_FACTORY_GH_BIN", raising=False)
    assert Settings(_env_file=None).ld_factory_gh_bin == ""


def test_env_example_documents_gh_bin():
    """.env.example 同步收录 LD_FACTORY_GH_BIN（#94 验收）。"""
    from pathlib import Path
    text = (Path(__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8")
    assert "LD_FACTORY_GH_BIN=" in text


async def test_subprocess_runner_injected_bin_spawn_failure_reported():
    """钉到不存在的完整路径 → 127 not found（证明 runner 真的用了注入路径而非 PATH）。"""
    r = await SubprocessGhRunner(gh_bin="Z:/definitely/missing/gh.exe").run(
        ["--version"], timeout=10.0)
    assert not r.ok and r.exit_code == 127
    assert "gh executable not found" in r.stderr

# 9. 读 PR（T11 独立评审：head SHA 绑定）-----------------------------------------


async def test_read_pr_parses_json():
    pr = {"number": 42, "head": {"sha": "abc123"}, "state": "open"}
    gw = GitHubGateway(FakeRunner(_json(pr)))
    assert await gw.read_pr(REPO, 42) == pr
    argv = gw._runner.calls[-1]
    assert argv == ["api", f"repos/{REPO}/pulls/42"]


async def test_read_pr_not_found_returns_none():
    fake = FakeRunner(GhResult(False, 1, "", "gh: Not Found (HTTP 404)"))
    gw = GitHubGateway(fake)
    assert await gw.read_pr(REPO, 404) is None


async def test_read_pr_api_error_raises():
    fake = FakeRunner(GhResult(False, 1, "", "HTTP 500 (internal server)"))
    with pytest.raises(GhError):
        await GitHubGateway(fake).read_pr(REPO, 42)


async def test_read_pr_malformed_json_raises_redacted():
    fake = FakeRunner(GhResult(True, 0, "oops not json ghp_ABCDEFGHIJKLMNOPQR", ""))
    with pytest.raises(GhError) as exc:
        await GitHubGateway(fake).read_pr(REPO, 42)
    assert "ghp_ABCDEFGHIJKLMNOPQR" not in str(exc.value)


# 9b. find_open_pr（#54：owner:branch 查询格式 + 客户端双重复核）--------------------


def _pr_item(number: int, head_ref: str, repo_full: str = REPO) -> dict:
    """GitHub pulls 列表项的最小形状（find_open_pr 只消费 number/head）。"""
    return {"number": number,
            "head": {"ref": head_ref, "repo": {"full_name": repo_full}}}


async def test_find_open_pr_queries_owner_branch_format():
    """#54 根因回归：head 参数必须是 owner:branch（裸分支名被 GitHub 忽略过滤）。"""
    fake = FakeRunner(_json([_pr_item(21, "factory/issue-46")]))
    got = await GitHubGateway(fake).find_open_pr(REPO, "factory/issue-46")
    assert got == {"url": f"https://github.com/{REPO}/pull/21", "number": 21}
    argv = fake.calls[-1]
    assert argv == ["api", "repos/{repo}/pulls?head={q}"
                    "&state=open&per_page=30".format(
                        repo=REPO, q="newkicar%3Afactory%2Fissue-46")]


async def test_find_open_pr_ignores_unrelated_pr_when_filter_drifts():
    """#54 双保险：GitHub 过滤语义漂移返回无关 PR 时 fail-closed 返回 None。

    复现真实故障：head=factory%2Fissue-46 误返回陈旧 PR#14
    （head.ref=factory/issue-13）——客户端复核必须拒绝，宁走 create_pr。
    """
    fake = FakeRunner(_json([_pr_item(14, "factory/issue-13")]))
    assert await GitHubGateway(fake).find_open_pr(
        REPO, "factory/issue-46") is None


async def test_find_open_pr_rejects_fork_pr_even_if_ref_matches():
    """head.ref 相同但 head.repo 异仓（fork）也不算命中，防跨仓误配。"""
    fake = FakeRunner(_json(
        [_pr_item(9, "factory/issue-46", repo_full="someoneelse/fork")]))
    assert await GitHubGateway(fake).find_open_pr(
        REPO, "factory/issue-46") is None


async def test_find_open_pr_picks_max_number_among_matches():
    """多候选（含无关项混入）时取命中项中 number 最大者，语义同旧实现。"""
    docs = [_pr_item(7, "factory/issue-46"),
            _pr_item(14, "factory/issue-13"),
            _pr_item(21, "factory/issue-46")]
    fake = FakeRunner(_json(docs))
    got = await GitHubGateway(fake).find_open_pr(REPO, "factory/issue-46")
    assert got == {"url": f"https://github.com/{REPO}/pull/21", "number": 21}


async def test_find_open_pr_empty_list_returns_none():
    fake = FakeRunner(_json([]))
    assert await GitHubGateway(fake).find_open_pr(
        REPO, "factory/issue-46") is None
