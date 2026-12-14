"""T09 issue 依赖 DAG 校验：显式依赖边 + fail-closed 闸门。

依赖可信来源只有 factory_issue_dependency 显式边（工单 09 框 3：
issue/PR 正文手写 Closes #N 不构成依赖边）；依赖"已解锁" ⇔ 依赖 issue
处于已交付态（DELIVERED_STATES，对齐工单 08 §6.2：DONE /
CLEANUP_ELIGIBLE / CLEANED）。

任何读取故障、自依赖、未知依赖、环都拒绝（fail-closed，无默认放行路径）；
校验失败由调度器捕获并记 dispatch_refused 事件流水（工单 09 框 4）。
"""
from __future__ import annotations

from app.factory.store import FactoryStore

#: 已交付态：依赖 issue 处于这些状态时视为已解锁（§6.2）
DELIVERED_STATES: frozenset[str] = frozenset({"DONE", "CLEANUP_ELIGIBLE", "CLEANED"})


class DependencyError(RuntimeError):
    """依赖 DAG 校验错误：reason 码 + detail（str(exc) = "reason: detail"）。

    reason 码：self-dependency / unknown-dependency / cycle / incomplete-read。
    """

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


def _has_cycle(edges: list[tuple[int, int]]) -> bool:
    """迭代三色 DFS 环检测（确定性顺序，无递归深度限制）。"""
    adj: dict[int, set[int]] = {}
    nodes: set[int] = set()
    for src, dst in edges:
        adj.setdefault(src, set()).add(dst)
        nodes.add(src)
        nodes.add(dst)
    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[int, int] = {n: WHITE for n in nodes}
    for start in sorted(nodes):
        if color[start] != WHITE:
            continue
        color[start] = GRAY
        stack: list[tuple[int, int]] = [(start, 0)]
        while stack:
            node, idx = stack.pop()
            nbrs = sorted(adj.get(node, ()))
            if idx < len(nbrs):
                stack.append((node, idx + 1))
                nxt = nbrs[idx]
                if color.get(nxt, WHITE) == GRAY:
                    return True
                if color.get(nxt, WHITE) == WHITE:
                    color[nxt] = GRAY
                    stack.append((nxt, 0))
            else:
                color[node] = BLACK
    return False


def validate_dag(edges: list[tuple[int, int]], known_numbers: set[int]) -> None:
    """纯函数校验：自依赖 → 未知目标/源 → 环；非法即抛 DependencyError，合法返回 None。"""
    for src, dst in edges:
        if src == dst:
            raise DependencyError("self-dependency", f"issue #{src} depends on itself")
        if dst not in known_numbers:
            raise DependencyError(
                "unknown-dependency",
                f"issue #{src} depends on unregistered issue #{dst}")
        if src not in known_numbers:
            raise DependencyError(
                "unknown-dependency",
                f"dependency source #{src} is not a registered issue")
    if _has_cycle(edges):
        raise DependencyError("cycle", "dependency graph contains a cycle")


class DependencyGate:
    """依赖闸门：读全量显式边 + issue 状态，返回某 issue 未交付的直接依赖。

    签名与调度器 DependencyCheck（async callable）匹配，可直接传入
    FactoryScheduler(dependency_check=gate.unresolved)。任何读故障或结构
    错误都抛 DependencyError（fail-closed，绝不默认返回 []）。
    """

    def __init__(self, store: FactoryStore) -> None:
        self._store = store

    async def unresolved(self, repo: str, gh_no: int) -> list[int]:
        try:
            issues = await self._store.list_issues(repo)
            edges = await self._store.dependency_edges(repo)
        except Exception as exc:
            raise DependencyError(
                "incomplete-read",
                f"dependency read incomplete: {str(exc)[:120]}") from exc
        by_gh = {i["gh_issue_number"]: i for i in issues}
        validate_dag(edges, set(by_gh))
        direct = sorted({dst for src, dst in edges if src == gh_no})
        return [dst for dst in direct if by_gh[dst]["state"] not in DELIVERED_STATES]
