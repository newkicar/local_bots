"""PR 身份复读校验（#7 Part 1）。

find/create_pr 之后用 read_pr 复读 PR 对象，核对 6 项身份：
① 属于预期仓库（base.repo.full_name）② state 为 open ③ head.ref 为
issue 分支（branch_names.issue_branch 构造，#89 单一 owner）④
head.repo.full_name 等于目标仓库（拒 fork）⑤ base.ref
等于项目 base_ref ⑥ head.sha 非空。任一项失败返回非空原因列表——
调用方 fail-closed：记 pr_identity_rejected 阻塞事件，不写 pr_open、
不派发 reviewer、不进入 CI/合并路径。
"""
from __future__ import annotations


def verify_pr_identity(
    pr: dict | None, *, repo: str, head_ref: str, base_ref: str,
) -> list[str]:
    """复读 PR 对象核对 6 项身份；返回原因列表（空 = 全过）。

    pr 为 None 表示 read_pr 404（PR 不存在）——同样 fail-closed。
    """
    if pr is None:
        return [f"PR 复读 404（{repo} head={head_ref} 不存在）"]
    reasons: list[str] = []
    base = pr.get("base") or {}
    head = pr.get("head") or {}
    base_repo = (base.get("repo") or {}).get("full_name")
    head_repo = (head.get("repo") or {}).get("full_name")
    if base_repo != repo:
        reasons.append(f"base.repo.full_name={base_repo}≠{repo}")
    if pr.get("state") != "open":
        reasons.append(f"state={pr.get('state')}≠open")
    if head.get("ref") != head_ref:
        reasons.append(f"head.ref={head.get('ref')}≠{head_ref}")
    if head_repo != repo:
        reasons.append(f"head.repo.full_name={head_repo}≠{repo}（拒 fork）")
    if base.get("ref") != base_ref:
        reasons.append(f"base.ref={base.get('ref')}≠{base_ref}")
    if not head.get("sha"):
        reasons.append("head.sha 为空")
    return reasons
