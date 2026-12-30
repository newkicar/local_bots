"""Evidence gate for pull requests (Python counterpart of check-pr.mjs).

Usage:
    python scripts/check_pr.py <evidence-dir> [--expected-scenario NAME]
    python scripts/check_pr.py --exception <marker.json>

#140：证据格式从 TypeScript/Web 时代（trace.zip + screenshots/final.png 硬要求）
适配为本仓库「Python 后端 + 原生 Web UI」的现实，并接进 CI
（.github/workflows/ci.yml「证据门禁」步，仅 pull_request 事件运行）。

证据目录两种形态（两者并存时 assertion-result.json 优先）：

1. 完整形态（旧格式 / 本地严格自验）——含 ``assertion-result.json``：
   - ``status == "passed"``；``errors == []``；
   - ``assertions`` 为非空数组，每项是 ``passed == true`` 且带非空
     ``description``（写清查了什么、结果如何，对应 PR 模板第一栏
     「可观察的通过条件」；纯文档/纯配置 PR 允许一条「统一检查通过」类
     断言，但必须真实跑过）；
   - ``revision`` 等于当前提交 SHA（解析顺序：``--revision`` >
     ``GITHUB_SHA`` 环境变量 > ``git rev-parse HEAD``；取不到时明确报错
     不放行——防拿旧证据糊弄）。

2. 开发者形态（CI 现场生成形态，推荐路径）——含 ``assertions.json``
   （只有 assertions 数组，无 revision 字段）。门禁在校验时把解析出的
   revision 盖印进结果：证据绑定「本次被校验的提交」，CI 取 GITHUB_SHA
   天然不会过期。防糊弄机制 = CI 复跑统一检查现场覆盖生成
   check-output.txt（不信任开发者提交的日志）+ revision 绑定 + PR 评审。

proof 文件（按改动类型判定；判定规则固定在本代码里，不靠提示词自觉）：
- ``check-output.txt``：所有 PR 必需，非空且含 ``scripts/check.py`` 末尾的
  ``[check] PASSED`` 行（#139 统一检查口径：``python scripts/check.py --fast``；
  CI 中该文件由门禁步复跑统一检查现场生成）。
- ``screenshots/final.png``：改动集含 ``web/`` 前端文件时额外必需（真实界面
  验证）；纯后端/纯文档 PR 不要求。
- ``trace.zip``：旧 Web 格式产物，降级为可选（#140），历史用法保留。

例外通道（紧急修复等确需无证据合并）——``--exception <file>`` 或在证据目录
内放 ``temporary-exception.json``。标记必须机器可判定，不接受自由文本：

    {"reason": "...", "approver": "...", "expires_at": "YYYY-MM-DD"}

reason/approver 为非空字符串，expires_at 不早于当天（UTC）；校验通过打印
警告并跳过证据与 revision 校验（例外放行时 revision 校验跳过但警告）；
格式错误或已过期 → 不放行。CI 约定路径 ``evidence/exception.json``。

向后兼容：``python scripts/check_pr.py <evidence-dir>`` 调用形态、
``--expected-scenario`` 与 EVIDENCE_DIR / EVIDENCE_EXPECTED_SCENARIO 环境变量
保留；旧 Web 证据（trace.zip 等）降级为可选。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

#: scripts/check.py 的末尾通过行（#139 统一检查口径）；check-output.txt 必含
CHECK_PASSED_LINE = "[check] PASSED"

#: 前端目录前缀：改动集含此前缀 → 额外要求 screenshots/final.png
WEB_PREFIX = "web/"

#: 例外标记必填字符串字段（机器可判定，不接受自由文本）
EXCEPTION_FIELDS = ("reason", "approver")


def resolve_revision(cli_value: str | None = None,
                     env: dict[str, str] | None = None,
                     runner=subprocess.run) -> str | None:
    """解析要绑定的 revision：--revision > GITHUB_SHA > git rev-parse HEAD。

    全部取不到时返回 None——调用方必须明确报错不放行（#140：杜绝
    「revision 没校验」状态静默放行）。runner 参数仅供测试注入。
    """
    if cli_value and cli_value.strip():
        return cli_value.strip()
    environment = os.environ if env is None else env
    github_sha = (environment.get("GITHUB_SHA") or "").strip()
    if github_sha:
        return github_sha
    try:
        completed = runner(["git", "rev-parse", "HEAD"],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return (completed.stdout or "").strip() or None


def changed_files_from_git(base_ref: str,
                           runner=subprocess.run) -> list[str]:
    """改动集 = git diff --name-only <base_ref>...HEAD（三点 = 相对合并基的
    本分支净改动，即 PR 净改动；CI 传 origin/<base 分支>）。"""
    try:
        completed = runner(["git", "diff", "--name-only", f"{base_ref}...HEAD"],
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError(f"git diff 执行失败（{base_ref}）：{error}") from None
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise ValueError(f"git diff --name-only {base_ref}...HEAD 失败：{detail}")
    return [line.strip() for line in (completed.stdout or "").splitlines()
            if line.strip()]


def changed_files_from_file(path: Path) -> list[str]:
    """--changed-from 的替代：从文件按行读取改动清单（空行忽略）。"""
    return [line.strip() for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _read_json_object(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError(f"缺少证据文件：{path}") from None
    except json.JSONDecodeError as error:
        raise ValueError(f"{path.name} 不是合法 JSON：{error}") from None
    if not isinstance(raw, dict):
        raise TypeError(f"{path.name} 必须是 JSON 对象")
    return raw


def _require_assertions(raw: object) -> list:
    """校验 assertions 数组：非空；每项 passed == true 且 description 非空。

    description 必须写清查了什么、结果如何（对应 PR 模板第一栏「可观察的
    通过条件」）；纯文档/纯配置 PR 允许一条「统一检查通过」类断言。
    """
    if not isinstance(raw, list) or not raw:
        raise ValueError(
            "assertions 必须是非空数组，每项形如 "
            '{"description": "查了什么+结果", "passed": true}'
        )
    for index, item in enumerate(raw):
        if not isinstance(item, dict) or item.get("passed") is not True:
            raise ValueError(f"assertions[{index}]：'passed' 必须为 true")
        description = item.get("description")
        if not isinstance(description, str) or not description.strip():
            raise ValueError(
                f"assertions[{index}]：缺少非空 'description'"
                "（写清查了什么、结果如何，对应 PR 模板第一栏）"
            )
    return raw


def _validate_full_result(output: dict, expected_revision: str,
                          expected_scenario: str | None) -> list[dict]:
    """完整形态校验（assertion-result.json）：status/errors/revision/scenario。"""
    if output.get("status") != "passed":
        raise ValueError('assertion-result.json："status" 必须为 "passed"')
    assertions = _require_assertions(output.get("assertions"))
    if output.get("errors") != []:
        raise ValueError('assertion-result.json："errors" 必须为空数组 []')
    revision = output.get("revision")
    if revision != expected_revision:
        raise ValueError(
            f"assertion-result.json：'revision'（{revision!r}）与当前提交 "
            f"{expected_revision} 不一致（旧证据？证据必须绑定当前提交）"
        )
    if expected_scenario and output.get("scenario") != expected_scenario:
        raise ValueError(
            f"Evidence belongs to a different scenario; expected {expected_scenario}"
        )
    return assertions


def _verify_proof_files(directory: Path,
                        changed_files: list[str] | None) -> list[str]:
    """按改动类型判定 proof 文件（#140，规则见模块 docstring）：

    - check-output.txt：所有 PR 必需，非空且含 check.py 末尾 PASSED 行；
    - 改动集含 web/ → 额外要求 screenshots/final.png（非空，真实界面截图）；
    - trace.zip：旧 Web 格式，降级为可选，不再要求。

    changed_files 为 None（改动集未知）时按后端口径只要求 check-output.txt；
    CI 恒传 --changed-from 显式计算改动集，本地自验链同样（AGENTS.md）。
    """
    checked: list[str] = []
    output_file = directory / "check-output.txt"
    if not output_file.is_file() or output_file.stat().st_size == 0:
        raise ValueError(
            "缺少 proof：check-output.txt（统一检查输出日志；生成："
            "python scripts/check.py --fast > evidence/pr-<n>/check-output.txt 2>&1）"
        )
    text = output_file.read_text(encoding="utf-8", errors="replace")
    pattern = rf"^\s*{re.escape(CHECK_PASSED_LINE)}\s*$"
    if not re.search(pattern, text, re.MULTILINE):
        raise ValueError(
            f"check-output.txt 未包含统一检查通过行 {CHECK_PASSED_LINE!r}"
            "（scripts/check.py 末尾行；失败或过期日志不放行）"
        )
    checked.append("check-output.txt")
    web_changed = changed_files is not None and any(
        path.replace("\\", "/").startswith(WEB_PREFIX) for path in changed_files
    )
    if web_changed:
        screenshot = directory / "screenshots" / "final.png"
        if not screenshot.is_file() or screenshot.stat().st_size == 0:
            raise ValueError(
                "缺少 proof：screenshots/final.png（改动集含 web/ 前端文件，"
                "必须提供真实界面截图）"
            )
        checked.append("screenshots/final.png")
    return checked


def verify_evidence(directory: Path, expected_revision: str | None,
                    expected_scenario: str | None = None,
                    changed_files: list[str] | None = None) -> dict:
    """校验证据目录，返回 {"format", "assertions", "revision", "proof"}。

    任何不合格抛 ValueError（内容/revision/proof 问题）或 TypeError（JSON
    结构类型错误），消息即门禁失败原因，stderr 直出。形态优先级：
    assertion-result.json（完整，revision 必须匹配）> assertions.json
    （开发者形态，revision 由门禁盖印为 expected_revision）。
    """
    if not directory.is_dir():
        raise ValueError(f"证据目录不存在：{directory}")
    if not expected_revision:
        raise ValueError(
            "无法确定当前 revision（--revision / GITHUB_SHA / "
            "git rev-parse HEAD 均不可得），拒绝放行"
        )
    full_file = directory / "assertion-result.json"
    developer_file = directory / "assertions.json"
    if full_file.is_file():
        output = _read_json_object(full_file)
        assertions = _validate_full_result(output, expected_revision,
                                           expected_scenario)
        format_name = "full（assertion-result.json）"
    elif developer_file.is_file():
        payload = _read_json_object(developer_file)
        assertions = _require_assertions(payload.get("assertions"))
        if expected_scenario and payload.get("scenario") != expected_scenario:
            raise ValueError(
                "Evidence belongs to a different scenario; "
                f"expected {expected_scenario}"
            )
        format_name = "developer（assertions.json）"
    else:
        raise ValueError(
            f"缺少证据文件：{full_file}（或开发者形态 {developer_file}）"
        )
    # 开发者形态无 revision 字段：门禁把当前 revision 盖印进结果——证据绑定
    # 「本次被校验的提交」（CI 取 GITHUB_SHA，不会拿旧证据糊弄）。
    revision = expected_revision
    proof = _verify_proof_files(directory, changed_files)
    return {"format": format_name, "assertions": assertions,
            "revision": revision, "proof": proof}


def validate_exception(path: Path) -> dict:
    """校验临时例外标记（#140 例外通道），通过返回解析后的标记。

    机器可判定格式（不接受自由文本）：JSON 对象，reason/approver 为非空
    字符串，expires_at 为 YYYY-MM-DD 且不低于当天（UTC）。任何不合格抛
    ValueError / TypeError，调用方不放行。
    """
    raw = _read_json_object(Path(path))
    for field in EXCEPTION_FIELDS:
        value = raw.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(
                f"例外标记字段 {field!r} 必须为非空字符串"
                "（要求 reason/approver/expires_at 三字段）"
            )
    expires_raw = raw.get("expires_at")
    if not isinstance(expires_raw, str):
        raise TypeError(
            "例外标记字段 'expires_at' 必须为 'YYYY-MM-DD' 日期字符串"
        )
    try:
        expires = datetime.strptime(expires_raw, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError(
            f"例外标记 'expires_at'={expires_raw!r} 不是合法 YYYY-MM-DD 日期"
        ) from None
    today = datetime.now(UTC).date()
    if expires < today:
        raise ValueError(
            f"例外已过期：expires_at={expires_raw} 早于今天 {today}，不放行"
        )
    return {"reason": raw["reason"].strip(),
            "approver": raw["approver"].strip(),
            "expires_at": expires_raw}


def _run_exception(path: Path) -> int:
    """例外通道统一入口：标记合格 → 打印警告并返回 0；不合格 → 1。"""
    try:
        marker = validate_exception(path)
    except (ValueError, TypeError) as error:
        print(f"证据门禁失败：例外标记不合格，不放行：{error}", file=sys.stderr)
        return 1
    warning = (
        "WARNING: 证据例外生效——本次合并无证据！"
        f" reason={marker['reason']} | approver={marker['approver']} | "
        f"expires_at={marker['expires_at']}；revision 绑定与证据校验均跳过，"
        "到期请立即撤掉例外"
    )
    print(warning)
    print(warning, file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify PR evidence")
    parser.add_argument("evidence_dir", nargs="?",
                        default=os.environ.get("EVIDENCE_DIR"))
    parser.add_argument("--expected-scenario",
                        default=os.environ.get("EVIDENCE_EXPECTED_SCENARIO"))
    parser.add_argument("--revision", default=None,
                        help="绑定校验的提交 SHA（缺省取 GITHUB_SHA，"
                             "再次 git rev-parse HEAD）")
    parser.add_argument("--changed-from", default=None,
                        help="改动类型判定的基分支 ref，如 origin/master"
                             "（git diff --name-only <ref>...HEAD；改动集含 "
                             "web/ → 额外要求 screenshots/final.png）")
    parser.add_argument("--changed-files", default=None,
                        help="--changed-from 的替代：从文件按行读改动清单")
    parser.add_argument("--exception", default=None,
                        help="临时例外标记文件（reason/approver/expires_at），"
                             "校验通过打印警告并跳过证据校验")
    args = parser.parse_args(argv)

    # 例外通道：无需证据目录，revision 校验跳过（但打印警告）
    if args.exception:
        return _run_exception(Path(args.exception))

    if not args.evidence_dir:
        print("Provide a generated evidence directory", file=sys.stderr)
        return 1
    directory = Path(args.evidence_dir)

    # 证据目录内的例外标记与 --exception 等价（同一校验器）
    inline_exception = directory / "temporary-exception.json"
    if inline_exception.is_file():
        return _run_exception(inline_exception)

    try:
        revision = resolve_revision(args.revision)
        if revision is None:
            raise ValueError(
                "无法确定当前 revision（--revision / GITHUB_SHA / "
                "git rev-parse HEAD 均不可得），拒绝放行"
            )
        changed: list[str] | None = None
        if args.changed_from:
            changed = changed_files_from_git(args.changed_from)
        elif args.changed_files:
            changed = changed_files_from_file(Path(args.changed_files))
        evidence = verify_evidence(directory, revision, args.expected_scenario,
                                   changed)
    except (ValueError, TypeError, json.JSONDecodeError) as error:
        print(f"证据门禁失败：{error}", file=sys.stderr)
        return 1
    print(
        f"Evidence gate passed: {evidence['format']}，"
        f"{len(evidence['assertions'])} assertions，"
        f"revision {evidence['revision']}，proof: {', '.join(evidence['proof'])}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
