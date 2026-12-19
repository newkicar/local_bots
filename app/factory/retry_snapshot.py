"""#18：重试注入的 worktree 进度快照（内容层幂等）。

dev 任务重试前生成只读 worktree 进度快照（未 push 提交 / 未提交变更 /
PR 状态 / 上一 run 错误尾部），按「接着做」框架注入重试指令。三层纪律：
- 快照生成对 worktree 只读（复用 GitRunner argv 数组 + -C 定位，绝不写 worktree）；
- 各 section 独立 fail-soft：单节失败记入 unavailable（脱敏原因），
  仅三节 git 全部失败才返回 None，调用方降级为普通重试；
- engine_thread_id 创建即写库（#17 STAGE-1）：线程可 resume 时优先
  resume，快照注入作为内容层兜底。
"""
from __future__ import annotations

import logging
from typing import Any

from app.factory.github import redact_secrets
from app.factory.worktrees import GitRunner

logger = logging.getLogger(__name__)

#: 快照 section -> (git argv 模板, 保留行数上限)；{base} 由调用方填充
_SECTIONS: tuple[tuple[str, tuple[str, ...], int], ...] = (
    ("commits", ("log", "{base}..HEAD", "--oneline"), 30),
    ("dirty", ("status", "--porcelain"), 40),
    ("diff_stat", ("diff", "HEAD", "--stat"), 15),
)


def _tail(text: str, limit: int) -> str:
    """保留最近 limit 行（最新 commit / 最近改动在尾部；行内前导空格原样保留）。"""
    lines = text.splitlines()
    if len(lines) <= limit:
        return "\n".join(lines)
    return "\n".join(lines[-limit:])


async def _run_section(git: GitRunner, argv: list[str], cap: int) -> str | None:
    """跑一个只读 section；成功返回内容，失败（异常/rc!=0）返回 None。"""
    try:
        res = await git.run(argv)
    except Exception as exc:  # noqa: BLE001  fail-soft：runner 异常等同该节失败
        logger.warning("retry snapshot section %s 异常: %s", argv[2], exc)
        return None
    if not res.ok:
        logger.warning("retry snapshot section %s rc=%d", argv[2], res.returncode)
        return None
    return _tail(res.stdout, cap)


async def build_worktree_snapshot(
    *,
    git: GitRunner,
    worktree_path: str,
    base_ref: str,
    pr_state: str | None = None,
    prev_error: str | None = None,
) -> dict[str, Any] | None:
    """生成只读 worktree 进度快照；三节 git 全失败才返回 None。"""
    sections: dict[str, str] = {}
    unavailable: dict[str, str] = {}
    for name, argv_tpl, cap in _SECTIONS:
        argv = ["-C", worktree_path, *[t.format(base=base_ref) for t in argv_tpl]]
        text = await _run_section(git, argv, cap)
        if text is None:
            reason = f"git {' '.join(argv[2:])} 失败（rc 非 0 或 runner 异常）"
            unavailable[name] = redact_secrets(reason)[:80]
        else:
            sections[name] = text
    if not sections:
        return None
    return {
        "commits": sections.get("commits", ""),
        "dirty": sections.get("dirty", ""),
        "diff_stat": sections.get("diff_stat", ""),
        "pr": pr_state,
        "prev_error": prev_error,
        "unavailable": unavailable,
    }


def snapshot_status(snapshot: dict[str, Any] | None) -> str:
    """快照状态（写入 run side_effects 台账 / task_retry 事件）：
    ok / partial:<失败 section> / unavailable。"""
    if snapshot is None:
        return "unavailable"
    missing = sorted(snapshot.get("unavailable") or {})
    return "ok" if not missing else "partial:" + ",".join(missing)


def render_retry_instruction(
    snapshot: dict[str, Any] | None,
    *,
    base_instruction: str,
) -> str:
    """把快照注入重试指令（「接着做」框架 + 内容层幂等纪律）。

    snapshot=None（生成失败）→ 原样返回 base_instruction（降级形态 =
    既有 captain_instruction 行为，不在此重复其内容）。
    """
    if snapshot is None:
        return base_instruction
    unavail = snapshot.get("unavailable") or {}
    lines = [base_instruction.rstrip(), ""]
    lines.append("## 上一轮进度快照（接着做，不要重做已完成部分）：")
    commits = (snapshot.get("commits") or "").strip()
    lines.append("未 push 的提交（最新在上）：" if commits else "无未 push 提交")
    if commits:
        lines.append(commits)
    dirty = (snapshot.get("dirty") or "").strip()
    lines.append("未提交变更（git status --porcelain）：" if dirty else "无未提交变更")
    if dirty:
        lines.append(dirty)
    diff = (snapshot.get("diff_stat") or "").strip()
    if diff:
        lines.append("未提交变更 diff 摘要：")
        lines.append(diff)
    lines.append(f"PR 状态：{snapshot.get('pr') or 'unknown'}")
    err = (snapshot.get("prev_error") or "").strip()
    if err:
        lines.append("上一 run 错误尾部（已脱敏）：")
        lines.append(err)
    if unavail:
        detail = "；".join(f"{k}（{v}）" for k, v in sorted(unavail.items()))
        lines.append(f"以下快照 section 生成失败（以可得信息为准）：{detail}")
    lines.append("")
    lines.append("内容层幂等纪律：")
    lines.append("- 已 push / 已 commit 的内容不要重复 push、重复 commit 或重建；只补缺失部分。")
    lines.append("- 该 issue 已有 PR 时不再新建；在既有 PR 分支上继续。")
    lines.append("- 先核对上述快照中未 push 提交与未提交文件的现状，再决定继续或返工。")
    return "\n".join(lines)
