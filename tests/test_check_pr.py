"""tests/test_check_pr.py —— #140 证据门禁：验收标准的自动化覆盖。

Issue #140 验收逐条对应（坏/好例子全部自动化，不靠手动演示）：
- 坏例子：无证据 → 失败并说明缺什么（test_missing_evidence_*）；
  revision 与当前 SHA 不符 → 失败（test_full_format_revision_mismatch）；
  前端改动缺截图 → 被拦（test_web_change_without_screenshot_blocked）；
  例外标记格式错误/过期 → 不放行（test_exception_*）。
- 好例子：合格证据（断言全过 + revision 匹配 + 对应 proof）→ 通过
  （test_full_format_good_evidence_passes / test_developer_format_*）；
  后端改动不要求截图（test_backend_change_does_not_require_screenshot）。
- 例外通道：合法标记放行并打印警告、revision 校验跳过
  （test_exception_valid_* / test_exception_inline_*）。
- CLI 调用形态保留：subprocess 冒烟（test_cli_form_preserved_end_to_end）。

被测模块经 importlib 按路径加载：scripts/ 不是包（与 tests/test_check.py
同法）。临时目录一律用 tests/tmp_workspace/（gitignored + norecursedirs，
会话级 fixture 已收口清理），不用 tmp_path / tempfile（本机 WinError 5
中毒，见 AGENTS.md）。
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_CHECK_PR_PATH = ROOT / "scripts" / "check_pr.py"
_spec = importlib.util.spec_from_file_location("check_pr_under_test", _CHECK_PR_PATH)
assert _spec is not None and _spec.loader is not None
check_pr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_pr)

#: scratch 根（tests/tmp_workspace/，gitignored + norecursedirs）
TMP = Path(__file__).resolve().parent / "tmp_workspace"

#: 模拟 scripts/check.py --fast 通过的输出（#139 口径：末尾 [check] PASSED 行）
PASSED_OUTPUT = (
    "[check] ruff: python .engineering-kit/python-style\n"
    "[check] ruff: exit 0\n"
    "[check] architecture-gate: lint-imports\n"
    "[check] architecture-gate: exit 0\n"
    "\n[check] PASSED\n"
)

#: 模拟统一检查失败的输出（无 PASSED 行）
FAILED_OUTPUT = "[check] ruff: exit 1\n\n[check] FAILED: ruff\n"

BACKEND_CHANGED = ["app/main.py", "scripts/check_pr.py", "tests/test_check_pr.py"]
WEB_CHANGED = ["web/index.html", "app/main.py"]


def _evidence_dir(name: str) -> Path:
    directory = TMP / f"check-pr-{name}"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _developer_evidence(directory: Path, *, assertions: list | None = None,
                        check_output: str | None = PASSED_OUTPUT,
                        screenshot: bool = False) -> None:
    """构造开发者形态证据目录（assertions.json + 可选 proof）。"""
    _write_json(directory / "assertions.json", {
        "assertions": assertions if assertions is not None else [
            {"description": "统一检查通过：python scripts/check.py --fast",
             "passed": True},
        ],
    })
    if check_output is not None:
        (directory / "check-output.txt").write_text(check_output, encoding="utf-8")
    if screenshot:
        shots = directory / "screenshots"
        shots.mkdir(exist_ok=True)
        (shots / "final.png").write_bytes(b"\x89PNG\r\n\x1a\n fake-screenshot")


def _full_result(revision: str, *, assertions: list | None = None,
                 status: str = "passed", errors: list | None = None) -> dict:
    return {
        "status": status,
        "assertions": assertions if assertions is not None else [
            {"description": "统一检查通过", "passed": True},
        ],
        "errors": errors if errors is not None else [],
        "revision": revision,
    }


def _full_evidence_dir(name: str, revision: str, **kwargs) -> Path:
    directory = _evidence_dir(name)
    _write_json(directory / "assertion-result.json", _full_result(revision, **kwargs))
    (directory / "check-output.txt").write_text(PASSED_OUTPUT, encoding="utf-8")
    return directory


def _valid_exception(name: str, **overrides) -> Path:
    """写一个合法例外标记（默认到期日 = 明天 UTC）。"""
    payload = {
        "reason": "紧急修复：线上任务派发中断，证据链来不及生成",
        "approver": "orchestrator",
        "expires_at": (datetime.now(UTC) + timedelta(days=1)
                       ).strftime("%Y-%m-%d"),
    }
    payload.update(overrides)
    path = _evidence_dir(f"exception-{name}") / "temporary-exception.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_json(path, payload)
    return path


# ---------- 坏例子 1：无证据 → 门禁失败并说明缺什么 ----------

def test_missing_evidence_fails_and_explains():
    """验收【坏例子：无证据】：空目录 → 失败消息点名缺的证据文件。"""
    directory = _evidence_dir("no-evidence")
    with pytest.raises(ValueError) as excinfo:
        check_pr.verify_evidence(directory, "sha-1")
    message = str(excinfo.value)
    assert "assertion-result.json" in message
    assert "assertions.json" in message


def test_missing_evidence_directory_fails():
    with pytest.raises(ValueError) as excinfo:
        check_pr.verify_evidence(TMP / "check-pr-does-not-exist", "sha-1")
    assert "不存在" in str(excinfo.value)


# ---------- 坏例子 2：revision 与当前 SHA 不符 → 门禁失败 ----------

def test_full_format_revision_mismatch_fails():
    """验收【坏例子：revision 不符】：旧 SHA 的完整证据被当前提交拒绝。"""
    directory = _full_evidence_dir("stale-revision", "old-sha")
    with pytest.raises(ValueError) as excinfo:
        check_pr.verify_evidence(directory, "new-sha")
    message = str(excinfo.value)
    assert "revision" in message
    assert "old-sha" in message and "new-sha" in message


# ---------- 好例子：合格证据通过（完整形态 + 开发者形态） ----------

def test_full_format_good_evidence_passes():
    """验收【好例子】：断言全过 + revision 匹配 + 对应 proof → 通过。"""
    directory = _full_evidence_dir("full-good", "sha-ci", assertions=[
        {"description": "查了任务入队后状态可观察：POST /tasks 返回 201",
         "passed": True},
        {"description": "查了统一检查通过：check.py --fast 末尾 PASSED",
         "passed": True},
    ])
    result = check_pr.verify_evidence(directory, "sha-ci",
                                      changed_files=BACKEND_CHANGED)
    assert result["revision"] == "sha-ci"
    assert len(result["assertions"]) == 2
    assert "check-output.txt" in result["proof"]
    assert "screenshots/final.png" not in result["proof"]


def test_developer_format_passes_and_gate_stamps_revision():
    """开发者形态（CI 现场生成形态）：无 revision 字段，门禁盖印当前 SHA。"""
    directory = _evidence_dir("dev-good")
    _developer_evidence(directory)
    result = check_pr.verify_evidence(directory, "sha-from-github",
                                      changed_files=BACKEND_CHANGED)
    assert result["revision"] == "sha-from-github"
    assert "developer" in result["format"]
    assert result["assertions"][0]["passed"] is True


# ---------- 改动类型判定：web/ 要截图、后端不要 ----------

def test_web_change_without_screenshot_blocked():
    """验收【坏例子：前端改动缺截图被拦】。"""
    directory = _evidence_dir("web-no-screenshot")
    _developer_evidence(directory)
    with pytest.raises(ValueError) as excinfo:
        check_pr.verify_evidence(directory, "sha-1", changed_files=WEB_CHANGED)
    assert "screenshots/final.png" in str(excinfo.value)


def test_web_change_with_screenshot_passes():
    directory = _evidence_dir("web-with-screenshot")
    _developer_evidence(directory, screenshot=True)
    result = check_pr.verify_evidence(directory, "sha-1",
                                      changed_files=WEB_CHANGED)
    assert "screenshots/final.png" in result["proof"]


def test_backend_change_does_not_require_screenshot():
    """验收【好例子：后端改动不要求截图】：无截图仍通过。"""
    directory = _evidence_dir("backend-no-screenshot")
    _developer_evidence(directory)
    result = check_pr.verify_evidence(directory, "sha-1",
                                      changed_files=BACKEND_CHANGED)
    assert result["proof"] == ["check-output.txt"]


def test_web_detection_normalizes_windows_separators():
    """Windows 风格路径（web\\index.html）同样判为前端改动。"""
    directory = _evidence_dir("web-backslash")
    _developer_evidence(directory)
    with pytest.raises(ValueError, match="screenshots"):
        check_pr.verify_evidence(directory, "sha-1",
                                 changed_files=[r"web\index.html"])


def test_legacy_trace_zip_not_required():
    """旧 Web 格式的 trace.zip 降级为可选：不存在也能过。"""
    directory = _full_evidence_dir("legacy-no-trace", "sha-1")
    result = check_pr.verify_evidence(directory, "sha-1",
                                      changed_files=BACKEND_CHANGED)
    assert "trace.zip" not in result["proof"]


# ---------- 断言内容质量（机器可判定部分） ----------

def test_empty_assertions_list_fails():
    directory = _evidence_dir("empty-assertions")
    _developer_evidence(directory, assertions=[])
    with pytest.raises(ValueError, match="非空"):
        check_pr.verify_evidence(directory, "sha-1", changed_files=BACKEND_CHANGED)


def test_assertion_without_description_fails():
    """每条断言必须写清查了什么、结果如何（description 非空）。"""
    directory = _evidence_dir("no-description")
    _developer_evidence(directory, assertions=[{"passed": True}])
    with pytest.raises(ValueError, match="description"):
        check_pr.verify_evidence(directory, "sha-1", changed_files=BACKEND_CHANGED)


def test_assertion_passed_false_fails():
    directory = _evidence_dir("assertion-failed")
    _developer_evidence(directory, assertions=[
        {"description": "查了 X", "passed": False},
    ])
    with pytest.raises(ValueError, match=r"passed"):
        check_pr.verify_evidence(directory, "sha-1", changed_files=BACKEND_CHANGED)


def test_full_format_errors_nonempty_fails():
    directory = _full_evidence_dir("errors-nonempty", "sha-1", errors=["boom"])
    with pytest.raises(ValueError, match="errors"):
        check_pr.verify_evidence(directory, "sha-1", changed_files=BACKEND_CHANGED)


def test_full_format_status_not_passed_fails():
    directory = _full_evidence_dir("status-failed", "sha-1", status="failed")
    with pytest.raises(ValueError, match="status"):
        check_pr.verify_evidence(directory, "sha-1", changed_files=BACKEND_CHANGED)


def test_full_format_non_object_json_raises_type_error():
    """JSON 结构类型错误 → TypeError（ruff TRY004 口径），CLI 仍收口为红。"""
    directory = _evidence_dir("non-object-json")
    (directory / "assertion-result.json").write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(TypeError):
        check_pr.verify_evidence(directory, "sha-1", changed_files=BACKEND_CHANGED)


# ---------- check-output.txt 判定 ----------

def test_check_output_missing_file_fails():
    directory = _evidence_dir("no-check-output")
    _developer_evidence(directory, check_output=None)
    with pytest.raises(ValueError, match="check-output.txt"):
        check_pr.verify_evidence(directory, "sha-1", changed_files=BACKEND_CHANGED)


def test_check_output_without_passed_line_fails():
    """统一检查失败的日志（无 [check] PASSED 行）不放行。"""
    directory = _evidence_dir("check-output-failed")
    _developer_evidence(directory, check_output=FAILED_OUTPUT)
    with pytest.raises(ValueError, match="PASSED"):
        check_pr.verify_evidence(directory, "sha-1", changed_files=BACKEND_CHANGED)


# ---------- revision 解析：--revision > GITHUB_SHA > git rev-parse HEAD ----------

class _FakeRunner:
    """替身 subprocess.run：记录调用并返回预设 CompletedProcess。"""

    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.calls: list[list[str]] = []

    def __call__(self, cmd, **kwargs):
        self.calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, self.returncode,
                                           stdout=self.stdout, stderr=self.stderr)


def _forbid_runner(cmd, **kwargs):
    raise AssertionError("该路径下不应发起子进程调用")


def test_resolve_revision_prefers_cli_then_env_then_git():
    assert check_pr.resolve_revision(
        "cli-sha", env={"GITHUB_SHA": "env-sha"}) == "cli-sha"
    # GITHUB_SHA 存在时不应回退 git
    assert check_pr.resolve_revision(
        None, env={"GITHUB_SHA": "env-sha"}, runner=_forbid_runner) == "env-sha"
    runner = _FakeRunner(stdout="git-sha\n")
    assert check_pr.resolve_revision(None, env={}, runner=runner) == "git-sha"
    assert runner.calls == [["git", "rev-parse", "HEAD"]]


def test_resolve_revision_unavailable_returns_none():
    """取不到 revision → None（调用方明确报错不放行，#140）。"""
    # git 存在但 rev-parse 失败（如非 git 目录 / 无提交）
    assert check_pr.resolve_revision(
        None, env={"GITHUB_SHA": "  "},
        runner=_FakeRunner(returncode=128)) is None

    def _no_git(cmd, **kwargs):
        raise OSError("git not found")

    # git 可执行文件缺失 → OSError → None
    assert check_pr.resolve_revision(None, env={}, runner=_no_git) is None


def test_verify_evidence_without_revision_refuses():
    """验收【取不到 revision 明确报错不放行】：expected_revision=None → 报错。"""
    directory = _evidence_dir("no-revision")
    _developer_evidence(directory)
    with pytest.raises(ValueError, match="revision"):
        check_pr.verify_evidence(directory, None, changed_files=BACKEND_CHANGED)


# ---------- 例外通道 ----------

def test_exception_valid_passes_with_warning(capsys):
    """验收【例外通道：合法标记放行并打印警告】。"""
    marker = _valid_exception("valid")
    assert check_pr.main(["--exception", str(marker)]) == 0
    out = capsys.readouterr().out
    assert "WARNING" in out
    assert "紧急修复" in out and "orchestrator" in out


def test_exception_expired_fails(capsys):
    """例外过期（expires_at 早于今天）→ 不放行。"""
    yesterday = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d")
    marker = _valid_exception("expired", expires_at=yesterday)
    assert check_pr.main(["--exception", str(marker)]) == 1
    assert "过期" in capsys.readouterr().err


def test_exception_missing_approver_fails(capsys):
    """验收【标记格式错误不放行】：缺 approver 字段。"""
    marker = _valid_exception("no-approver")
    payload = json.loads(marker.read_text(encoding="utf-8"))
    del payload["approver"]
    _write_json(marker, payload)
    assert check_pr.main(["--exception", str(marker)]) == 1
    assert "approver" in capsys.readouterr().err


def test_exception_bad_date_format_fails(capsys):
    marker = _valid_exception("bad-date", expires_at="下个月再说")
    assert check_pr.main(["--exception", str(marker)]) == 1
    assert "expires_at" in capsys.readouterr().err


def test_exception_expires_at_wrong_type_fails(capsys):
    """expires_at 非字符串（数字）→ TypeError 收口为不放行。"""
    marker = _valid_exception("wrong-type", expires_at=20991231)
    assert check_pr.main(["--exception", str(marker)]) == 1
    assert "expires_at" in capsys.readouterr().err


def test_exception_free_text_not_json_fails(capsys):
    """验收【标记格式错误不放行】：自由文本糊弄 → JSON 解析失败。"""
    directory = _evidence_dir("exception-freetext")
    marker = directory / "temporary-exception.json"
    marker.write_text("这次来不及做证据，先合了", encoding="utf-8")
    assert check_pr.main(["--exception", str(marker)]) == 1
    assert "JSON" in capsys.readouterr().err


def test_exception_inline_in_evidence_dir_skips_revision(capsys):
    """证据目录内的例外标记等价 --exception：无证据文件也放行（revision 跳过）。"""
    marker = _valid_exception("inline")
    directory = marker.parent  # 目录里只有例外标记，没有任何证据文件
    assert check_pr.main([str(directory)]) == 0
    out = capsys.readouterr().out
    assert "WARNING" in out and "revision" in out


def test_exception_invalid_inline_in_evidence_dir_fails(capsys):
    directory = _evidence_dir("exception-inline-bad")
    _write_json(directory / "temporary-exception.json", {"reason": "x"})
    assert check_pr.main([str(directory)]) == 1
    assert "不放行" in capsys.readouterr().err


# ---------- 改动集来源 ----------

def test_changed_files_from_file_reads_lines():
    source = _evidence_dir("changed-files-source") / "changed.txt"
    source.write_text("web/index.html\n\napp/main.py\n", encoding="utf-8")
    assert check_pr.changed_files_from_file(source) == ["web/index.html",
                                                        "app/main.py"]


def test_changed_files_from_git_parses_stdout():
    runner = _FakeRunner(stdout="app/main.py\nweb/index.html\n")
    files = check_pr.changed_files_from_git("origin/master", runner=runner)
    assert files == ["app/main.py", "web/index.html"]
    assert runner.calls == [["git", "diff", "--name-only",
                             "origin/master...HEAD"]]


def test_changed_files_from_git_failure_raises():
    runner = _FakeRunner(returncode=128, stderr="fatal: bad ref")
    with pytest.raises(ValueError, match="bad ref"):
        check_pr.changed_files_from_git("origin/nope", runner=runner)


# ---------- 本 PR 证据目录定位（累积缺陷修复：按改动集，不 glob 工作树） ----------
#
# 缺陷背景：旧 ci.yml 用全工作树 glob evidence/pr-*/assertions.json + 唯一性
# 断言——本 PR 合并后 master 永久累积 evidence/pr-140/，之后每个后续 PR 的
# 工作树都含旧目录+新目录 → 门禁常红且无指引化解。修复：证据目录 = 本 PR
# 改动集（git diff --name-only <base>...HEAD）中出现的 evidence/pr-*/ 前缀。

def test_locate_evidence_dirs_single_new_dir():
    """累积场景核心回归（单元面）：改动集只含本 PR 新增目录；
    历史已合并目录不在改动集（base 已有、文件未动），天然不干扰。"""
    changed = ["app/main.py", "scripts/check_pr.py",
               "evidence/pr-141/assertions.json"]
    assert check_pr.locate_evidence_dirs(changed) == ["evidence/pr-141"]


def test_locate_evidence_dirs_windows_separators():
    """Windows 反斜杠路径归一化为 / 后定位。"""
    changed = [r"evidence\pr-141\screenshots\final.png"]
    assert check_pr.locate_evidence_dirs(changed) == ["evidence/pr-141"]


def test_locate_evidence_dirs_ignores_legacy_evidence_dirs():
    """仓库存量 evidence/e2e-02/、evidence/issue-46-e2e/ 非 pr-* 约定，不计入。"""
    changed = ["evidence/e2e-02/INDEX.md", "evidence/issue-46-e2e/INDEX.md",
               "evidence/pr-141/assertions.json"]
    assert check_pr.locate_evidence_dirs(changed) == ["evidence/pr-141"]


def test_locate_evidence_dirs_multiple_dirs_for_caller_to_reject():
    """改动集触及两个证据目录 → 全部返回，由调用方判歧义报错。"""
    changed = ["evidence/pr-141/assertions.json",
               "evidence/pr-142/assertions.json"]
    assert check_pr.locate_evidence_dirs(changed) == ["evidence/pr-141",
                                                      "evidence/pr-142"]


def test_locate_evidence_dirs_same_dir_multiple_files_dedup():
    """同目录多个文件（含嵌套截图）去重为单个目录。"""
    changed = ["evidence/pr-141/assertions.json",
               "evidence/pr-141/check-output.txt",
               "evidence/pr-141/screenshots/final.png"]
    assert check_pr.locate_evidence_dirs(changed) == ["evidence/pr-141"]


def test_locate_evidence_dirs_file_named_like_pr_dir_not_counted():
    """evidence/pr-140 本身作为文件（无下层文件）不算证据目录成员。"""
    assert check_pr.locate_evidence_dirs(["evidence/pr-140"]) == []


def test_locate_cli_missing_evidence_error(capsys):
    """验收【本 PR 未改动任何证据 → 缺证据报错，消息口径不变】。"""
    source = _evidence_dir("locate-missing") / "changed.txt"
    source.write_text("app/main.py\ndocs/RULES.md\n", encoding="utf-8")
    assert check_pr.main(["--locate-evidence-dir",
                          "--changed-files", str(source)]) == 1
    err = capsys.readouterr().err
    assert "PR 证据缺失" in err
    assert "evidence/pr-<编号>/assertions.json" in err
    assert "evidence/exception.json" in err


def test_locate_cli_ambiguous_error(capsys):
    """验收【本 PR 改动两个证据目录 → 歧义报错】。"""
    source = _evidence_dir("locate-ambiguous") / "changed.txt"
    source.write_text("evidence/pr-141/assertions.json\n"
                      "evidence/pr-142/assertions.json\n", encoding="utf-8")
    assert check_pr.main(["--locate-evidence-dir",
                          "--changed-files", str(source)]) == 1
    err = capsys.readouterr().err
    assert "证据目录不唯一" in err
    assert "evidence/pr-141" in err and "evidence/pr-142" in err


def test_locate_cli_requires_changed_set(capsys):
    """定位模式缺少改动集来源 → 明确报错（拒绝不静默）。"""
    assert check_pr.main(["--locate-evidence-dir"]) == 1
    assert "--changed-from" in capsys.readouterr().err


def test_locate_cli_mutually_exclusive_with_explicit_dir(capsys):
    """定位模式与显式目录参数互斥（错误组合大声失败）。"""
    assert check_pr.main(["--locate-evidence-dir", "evidence/pr-140"]) == 1
    assert "互斥" in capsys.readouterr().err


def test_locate_cli_cumulative_scenario_end_to_end(capsys):
    """验收【累积场景核心回归（端到端）】：工作树含旧已合并目录 + 本 PR 新增
    一个目录 → 定位只命中新目录，且新目录合格证据完整校验通过。"""
    repo = TMP / "check-pr-cumulative"
    old_dir = repo / "evidence" / "pr-140"   # base 已存在（历史已合并）
    new_dir = repo / "evidence" / "pr-141"   # 本 PR 新增
    old_dir.mkdir(parents=True, exist_ok=True)
    new_dir.mkdir(parents=True, exist_ok=True)
    _write_json(old_dir / "assertions.json",
                {"assertions": [{"description": "历史 PR 的断言",
                                 "passed": True}]})
    (old_dir / "check-output.txt").write_text(PASSED_OUTPUT, encoding="utf-8")
    _developer_evidence(new_dir)
    # 本 PR 改动集：只含新目录文件 + 代码；旧目录文件在 base，不出现在 diff
    changed = repo / "changed.txt"
    changed.write_text("app/main.py\n"
                       "evidence/pr-141/assertions.json\n"
                       "evidence/pr-141/check-output.txt\n", encoding="utf-8")
    # ① 定位（ci.yml 第一步薄调用）：stdout 恰为新目录路径
    assert check_pr.main(["--locate-evidence-dir",
                          "--changed-files", str(changed)]) == 0
    assert capsys.readouterr().out.strip() == "evidence/pr-141"
    # ② 完整校验（ci.yml 第三步）：定位到的目录合格 → 通过
    assert check_pr.main([str(new_dir), "--changed-files",
                          str(changed)]) == 0
    assert "Evidence gate passed" in capsys.readouterr().out


# ---------- CLI 调用形态保留（subprocess 冒烟） ----------

def test_cli_form_preserved_end_to_end():
    """验收【本地模拟 CI 步】：python scripts/check_pr.py <目录> 形态不变。"""
    good = _evidence_dir("cli-good")
    _developer_evidence(good)
    bad = _evidence_dir("cli-bad")  # 空目录 = 无证据 PR
    cmd = [sys.executable, str(_CHECK_PR_PATH)]
    good_result = subprocess.run([*cmd, str(good), "--revision", "sha-x"],
                                 check=False, capture_output=True, text=True,
                                 timeout=120)
    assert good_result.returncode == 0, good_result.stderr
    assert "Evidence gate passed" in good_result.stdout
    bad_result = subprocess.run([*cmd, str(bad), "--revision", "sha-x"],
                                check=False, capture_output=True, text=True,
                                timeout=120)
    assert bad_result.returncode == 1
    assert "证据门禁失败" in bad_result.stderr
    assert "assertions.json" in bad_result.stderr
