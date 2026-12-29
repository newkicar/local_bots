"""工厂恢复编排器（Issue #36，子单 B：恢复编排器 + 规则表根因判定）。

设计契约：docs/factory-recovery-design.md §2（受控迁移通道）、§3（恢复编排）、
§8-B（子单 B 契约）；ADR-0008（恢复子状态：机器恢复 = 创建恢复任务，issue 经
主状态机既有边自然前进）、ADR-0007（GitHub 能力 fail-closed：fatal-security 永不恢复）。

根因规则表（classify_root_cause，纯函数、fail-closed，优先级从高到低）：
1. fatal-security：pr_identity_rejected / task_reconcile_fatal 入口，或错误文本
   命中致命模式 → 永不恢复，直接 WAITING_HUMAN
2. retry-exhausted：入口 kind=task_retry_exhausted → #18 快照「接着做」注入 +
   同线程 resume（复用既有重试链）
3. transient-network：错误文本命中瞬时模式 且 GatewayProbe 已恢复 → 重试 + 冷却
4. transient-gateway：错误文本命中瞬时模式但 GatewayProbe 未恢复 → 暂缓
   （等待预算窗口），窗口耗尽 → WAITING_HUMAN
5. restart-orphan：reconcile 通道孤儿（致命/未知除外）→ 既有重试链
6. unknown：无法判定 → 永不机器恢复，WAITING_HUMAN（fail-closed）

预算三维：
- per-issue attempts：默认 3，单一恢复 episode 内 recovery_attempt 事件计数为
  权威（幂等键带 :ev{eid}:n{n} 后缀），不跨 episode 累加
- 全局并发 cap：默认 2，库内 RECOVERING 子状态计数
- 根因冷却：默认 600 秒，同根因短周期内不重复派发

幂等与崩溃安全：machine_transition CAS 先行（状态守本），事件随后，重派最后；
幂等键重放时 machine_transition 返回当前行而不重放应用，故调用后必须后置校验。
gateway 窗口为进程内内存态（重启即失忆，fail-closed 偏向等待），持久化后续 §5。

调度器接线：scheduler 以 duck typing 注入本编排器（避免 scheduler→recovery 顶层
反向 import），并在 poll 锁外调用——恢复链内 retry_dev_task 取同一把 _poll_lock，
持锁调用会自死锁。
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Any

from app.factory import autonomy
from app.factory.checks_gate import evaluate_checks, required_app_map
from app.factory.failure_classify import classify_failure
from app.factory.github import GhError, redact_secrets
from app.factory.pr_verify import verify_pr_identity
from app.factory.scheduler import FactoryScheduler, blocked_recovery_action
from app.factory.store import (
    DEFAULT_AUTONOMY_TIER,
    RECOVERY_FATAL_CAUSES,
    RELEASE_RULES,
    FactoryStore,
    IllegalTransition,
)
from app.factory.triage import TRIAGE_CONFIDENCE, TriageUnavailable
from app.factory.unblock import UnblockService
from app.timeutil import now_iso

logger = logging.getLogger(__name__)

DEFAULT_ATTEMPTS_TOTAL = 3
DEFAULT_CONCURRENCY_CAP = 2
DEFAULT_COOLDOWN_S = 600
DEFAULT_GATEWAY_WINDOW_S = 600

_ENTRY_KINDS = frozenset(
    {
        "worktree_failed",
        "pr_identity_rejected",
        "push_failed",
        "pr_failed",
        "task_failed",
        "review_task_failed",
        "pr_missing",
        "task_retry_exhausted",
        "task_missing",
        "task_reconcile_fatal",
        "restart_recovery_orphan",
    }
)
_FATAL_ENTRY_KINDS = frozenset({"pr_identity_rejected", "task_reconcile_fatal"})

# #71 验证链基础设施类失败前缀（full 档不终止不升级，留 VERIFYING 复核）：
# 读取失败/接线缺失属外部设施问题，issue 自身未坏；其余（身份/CI/续链）
# 为实质失败，full 档自主终止。
_VERIFY_INFRA_TOKENS = frozenset({
    "pr-read-failed", "checks-read-failed", "verify-unavailable",
    "project-missing", "checks-unconfigured",
})


def classify_root_cause(
    *,
    entry_kind: str,
    error_text: str | None,
    gateway_up: bool,
) -> str:
    """规则表根因判定（纯函数、fail-closed，优先级从高到低）。

    1. 致命入口 kind（pr_identity_rejected / task_reconcile_fatal）→ fatal-security
       （ADR-0007：即使错误文本看似瞬时也永不恢复）
    2. task_retry_exhausted → retry-exhausted（#18 快照「接着做」resume）
    3. 错误文本命中致命模式 → fatal-security
    4. 错误文本命中瞬时模式 → gateway 已恢复 transient-network / 未恢复 transient-gateway
    5. restart_recovery_orphan 入口（未命中上述）→ restart-orphan
    6. 其余 → unknown（永不机器恢复，fail-closed）
    """
    if entry_kind in _FATAL_ENTRY_KINDS:
        return "fatal-security"
    if entry_kind == "task_retry_exhausted":
        return "retry-exhausted"
    cls = classify_failure(error_text)
    if cls == "fatal":
        return "fatal-security"
    if cls == "transient":
        return "transient-network" if gateway_up else "transient-gateway"
    if entry_kind == "restart_recovery_orphan":
        return "restart-orphan"
    return "unknown"


class RecoveryOrchestrator:
    """有界恢复循环：扫描 BLOCKED 候选 → 根因判定 → 创建恢复任务。

    机器恢复绝不直接迁移 BLOCKED 到主态（ADR-0008 §2）：只经
    store.machine_transition 写恢复子态（RECOVERING / RECOVERY_VERIFYING /
    WAITING_HUMAN），并复用 unblock 既有重派路由表重新驱动既有开发链；
    issue 经主状态机既有边自然前进。恢复任务与原执行者不并发修改同一现场
    （原任务非终态时等待，见 _episode_gate）。

    #37 验证链（ADR-0008 修订）：RECOVERY_VERIFYING 子态经 _verify_gate
    复读远端事实（PR 身份 6 项 + checks_gate + 合并锁），全过才经
    store.machine_release 受控放行回阻塞前主态续链；任一硬失败升级
    WAITING_HUMAN 并发验证失败报告；CI pending 留 VERIFYING 下轮复核
    （复读不是重试，不耗恢复预算）。
    """

    def __init__(
        self,
        store: FactoryStore,
        scheduler: FactoryScheduler,
        *,
        unblock: UnblockService | None = None,
        gateway_probe: Any = None,
        gateway: Any = None,
        merges: Any = None,
        attempts_total: int = DEFAULT_ATTEMPTS_TOTAL,
        concurrency_cap: int = DEFAULT_CONCURRENCY_CAP,
        cooldown_s: int = DEFAULT_COOLDOWN_S,
        gateway_window_s: int = DEFAULT_GATEWAY_WINDOW_S,
        reporter: Any = None,
        triage: Any = None,
    ) -> None:
        self._store = store
        self._scheduler = scheduler
        self._unblock = unblock or UnblockService(store, scheduler)
        self._gateway_probe = gateway_probe
        self._gateway = gateway
        self._merges = merges
        self._attempts_total = max(1, int(attempts_total))
        self._concurrency_cap = max(1, int(concurrency_cap))
        self._cooldown_s = max(0, int(cooldown_s))
        self._gateway_window_s = max(0, int(gateway_window_s))
        self._reporter = reporter
        # #71：AI 先判分诊客户端（None = 未接入；#99：未接入审计显式标记
        # triage-unavailable，处置仍升级人工——fail-closed 不变）
        self._triage = triage
        self._lock = asyncio.Lock()
        # gateway 窗口：issue_id -> (入口 event_id, 窗口起点 monotonic 秒)
        self._gateway_wait_started: dict[str, tuple[int, float]] = {}

    # ---------- #71 自治档位处置 ----------

    async def _tier(self, repo_id: str) -> str:
        """仓库自治档位（每轮重读热生效；未注册仓库回落全局默认档）。"""
        try:
            cfg = await self._store.get_autonomy_config(repo_id)
        except KeyError:
            return DEFAULT_AUTONOMY_TIER
        return cfg["tier"]

    async def _terminate(self, row: dict[str, Any], *, reason: str,
                         detail: str = "") -> dict[str, Any]:
        """自主终止（全托管 / AI 先判高置信 terminate）：
        CANCELLED + 自主关闭 GitHub issue + 审计 + 交付报告。"""
        issue = await self._store.get_issue(row["issue_id"]) or row
        result = await autonomy.terminate_issue(
            self._store, self._gateway, issue, reason=reason, detail=detail)
        return {"action": "terminated", "reason": reason, **result}

    async def _triage_verdict(self, row: dict[str, Any], *,
                              entry_kind: str, cause: str,
                              context: str):
        """AI 先判分诊（共识 4）：返回校验后的结论或 None（= 无机器处置）。

        #99 可见性：分诊设施不可用（客户端未接入 / 引擎任务创建失败 /
        任务非成功终态 / 超时）→ 审计 action=triage-unavailable 显式标记；
        AI 有产出但解析失败/低置信 → 保持既有 action=triage +
        verdict=unparsed(low-confidence) 标记——两类事件在审计流水可分辨。
        处置行为零变化：一律落人兜底（fail-closed，结论写自主处置审计）。
        """
        if self._triage is None:
            await autonomy.audit(
                self._store, row["issue_id"], row.get("state"),
                "triage-unavailable",
                f"cause={cause};context={context};client-not-connected")
            return None
        proj = await self._store.get_project(row["repo_id"])
        workspace = (proj or {}).get("local_clone_path")
        try:
            verdict = await self._triage.classify(
                repo_id=row["repo_id"],
                gh_issue_number=row.get("gh_issue_number"),
                entry_kind=entry_kind,
                cause=cause,
                error_text=row.get("last_root_cause"),
                workspace=workspace,
                context=context)
        except TriageUnavailable as exc:
            await autonomy.audit(
                self._store, row["issue_id"], row.get("state"),
                "triage-unavailable",
                f"cause={cause};context={context};"
                + redact_secrets(str(exc))[-160:])
            return None
        detail = ("verdict=unparsed(low-confidence)" if verdict is None else
                  f"category={verdict.root_cause};"
                  f"confidence={verdict.confidence};"
                  f"action={verdict.action};reason={verdict.reason}")
        await autonomy.audit(
            self._store, row["issue_id"], row.get("state"), "triage",
            f"cause={cause};context={context};" + detail)
        return verdict

    async def _autonomy_disposition(self, row: dict[str, Any], *,
                                    issue_id: str, event_id: int,
                                    entry_kind: str, cause: str,
                                    reason: str,
                                    allow_retry: bool) -> dict[str, Any] | None:
        """fail-closed 决策点三档分流（共识 3/4/5）；执行完整处置闭环。

        返回处置结果 dict → 调用方直接返回；返回 None → 调用方走原
        WAITING_HUMAN 升级（人决策档 / AI 先判低置信 / 分诊不可用）。
        - full：终止该 issue（记录根因与理由，不停全仓库）；
        - ai-first：高置信 retry（仅 allow_retry 且 AI 改判非致命根因）
          / terminate 自动处置，其余升级人工；
        - human：现状（升级人工）。
        """
        tier = await self._tier(row["repo_id"])
        if tier == "human":
            return None
        if tier == "full":
            return await self._terminate(row, reason=reason,
                                         detail=f"cause={cause}")
        verdict = await self._triage_verdict(
            row, entry_kind=entry_kind, cause=cause, context=reason)
        if verdict is None or verdict.confidence < TRIAGE_CONFIDENCE:
            return None  # 解析失败/低置信 → 人兜底（fail-closed）
        if verdict.action == "terminate":
            return await self._terminate(
                row, reason=f"ai-triage:{reason}", detail=verdict.reason)
        if (verdict.action == "retry" and allow_retry
                and verdict.root_cause not in RECOVERY_FATAL_CAUSES):
            # AI 改判非致命根因 → 按新根因走既有恢复链（预算/冷却门不变）
            return await self._attempt_recovery(issue_id, event_id,
                                                verdict.root_cause)
        return None

    async def run_cycle(self) -> list[dict[str, Any]]:
        """一轮恢复编排（scheduler 在 poll 锁外调用）。"""
        async with self._lock:
            return await self._run_cycle()

    async def _run_cycle(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for issue_id, row in await self._candidates():
            results.append(await self._process_issue(issue_id, row))
        return results

    async def _candidates(self) -> list[tuple[str, dict[str, Any]]]:
        """候选扫描：BLOCKED 且 recovery_state ∈ {NULL, RECOVERING,
        RECOVERY_VERIFYING} 且非致命冻结。

        此处不做台账预算过滤：预算耗尽的 issue 仍须进入编排、由 episode 逻辑
        升级 WAITING_HUMAN；在候选层过滤会让它们永远滞留 BLOCKED。致命根因
        issue 直接跳过（fail-closed，永不机器恢复）。

        #71 档位扩展：全托管档「零人工决策点」——WAITING_HUMAN（历史人工
        决策点）与致命根因行同样纳入候选，由编排器终止处置（不停全仓库）；
        AI 先判/人决策档维持原跳过语义（人兜底）。
        """
        out: list[tuple[str, dict[str, Any]]] = []
        for project in await self._store.list_projects():
            repo_id = project["repo_id"]
            if not await self._store.is_factory_enabled(repo_id):
                continue
            if await self._store.is_repo_paused(repo_id):
                continue
            full_tier = (await self._tier(repo_id)) == "full"
            for issue in await self._store.list_issues(repo_id, state="BLOCKED"):
                rs = issue.get("recovery_state")
                if (rs is not None
                        and rs not in ("RECOVERING", "RECOVERY_VERIFYING")
                        and not (full_tier and rs == "WAITING_HUMAN")):
                    continue
                if issue.get("last_root_cause") in RECOVERY_FATAL_CAUSES \
                        and not full_tier:
                    continue
                out.append((issue["issue_id"], issue))
        return out

    async def _process_issue(
        self, issue_id: str, row: dict[str, Any]
    ) -> dict[str, Any]:
        try:
            return await self._process_locked(issue_id, row)
        except (ValueError, IllegalTransition) as exc:
            return {
                "action": "skipped",
                "reason": "state-conflict",
                "detail": redact_secrets(str(exc))[:120],
            }
        except Exception:
            logger.exception("recovery process failed: issue=%s", issue_id)
            return {"action": "skipped", "reason": "internal-error"}

    async def _process_locked(
        self, issue_id: str, row: dict[str, Any]
    ) -> dict[str, Any]:
        rs = row.get("recovery_state")
        if rs == "RECOVERING":
            return await self._episode_gate(issue_id, row)
        if rs == "RECOVERY_VERIFYING":
            return await self._verify_gate(issue_id, row)
        if rs == "WAITING_HUMAN":
            return await self._resolve_waiting_human(issue_id, row)
        entry = await self._entry_info(issue_id)
        if entry is None:
            return {"action": "skipped", "reason": "no-entry-event"}
        task = await self._scheduler.last_dev_task(issue_id)
        cause = classify_root_cause(
            entry_kind=entry["kind"],
            error_text=self._error_text(task, entry),
            gateway_up=await self._gateway_up(),
        )
        if cause != "transient-gateway":
            self._gateway_wait_started.pop(issue_id, None)
        if cause in RECOVERY_FATAL_CAUSES:
            return await self._escalate_fatal(issue_id, row, entry, cause)
        if cause == "transient-gateway":
            return await self._gateway_wait(issue_id, row, entry["event_id"],
                                            cause)
        return await self._attempt_recovery(
            issue_id, entry["event_id"], cause)

    async def _resolve_waiting_human(self, issue_id: str,
                                     row: dict[str, Any]) -> dict[str, Any]:
        """#71 全托管档：历史 WAITING_HUMAN（人工决策点）→ 自主终止化解。

        AI 先判/人决策档不会进入本分支（候选层已过滤）——人兜底语义保留。
        """
        tier = await self._tier(row["repo_id"])
        if tier != "full":
            return {"action": "skipped", "reason": "human-backstop"}
        cause = row.get("last_root_cause") or "unknown"
        return await self._terminate(
            row, reason="waiting-human-cleared", detail=f"cause={cause}")

    @staticmethod
    def _error_text(
        task: dict[str, Any] | None, entry: dict[str, Any]
    ) -> str | None:
        if task and task.get("error"):
            return str(task["error"])
        if entry.get("result"):
            return str(entry["result"])
        return None

    async def _gateway_up(self) -> bool:
        if self._gateway_probe is None:
            return False
        try:
            out = await self._gateway_probe.check()
        except Exception:
            logger.warning("gateway probe failed", exc_info=True)
            return False
        return bool(out and out.get("up"))

    async def _entry_info(self, issue_id: str) -> dict[str, Any] | None:
        """入口事件：12 类入口 kind 中 to_state==BLOCKED 的 event_id 最大者。"""
        best: dict[str, Any] | None = None
        for kind in _ENTRY_KINDS:
            for ev in await self._store.events(kind, issue_id):
                if ev.get("to_state") != "BLOCKED":
                    continue
                if best is None or (ev.get("event_id") or 0) > (
                        best["event_id"] or 0):
                    best = {"kind": kind, "event_id": ev.get("event_id"),
                            "result": ev.get("result")}
        return best

    async def _episode_count(self, issue_id: str, event_id: int) -> int:
        """恢复 episode 内尝试的权威计数（幂等前缀 recovery-attempt:{iid}:ev{eid}:n）。"""
        evs = await self._store.list_events(
            object_ids=[issue_id], kinds=["recovery_attempt"], limit=500)
        prefix = f"recovery-attempt:{issue_id}:ev{event_id}:n"
        return sum(1 for ev in evs
                   if str(ev.get("idem_key") or "").startswith(prefix))

    async def _cooldown_active(self, issue_id: str, event_id: int) -> bool:
        """根因冷却：同 episode 最近一次 recovery_attempt 在冷却期内则不再派发。"""
        if self._cooldown_s <= 0:
            return False
        evs = await self._store.list_events(
            object_ids=[issue_id], kinds=["recovery_attempt"], limit=50)
        prefix = f"recovery-attempt:{issue_id}:ev{event_id}:n"
        latest = next(
            (ev for ev in evs
             if str(ev.get("idem_key") or "").startswith(prefix)), None)
        if latest is None:
            return False
        try:
            ts = datetime.fromisoformat(str(latest.get("ts")))
        except (TypeError, ValueError):
            return False
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        age = (datetime.now(UTC) - ts).total_seconds()
        return 0 <= age < self._cooldown_s

    async def _recovering_count(self) -> int:
        """全局并发 cap：库内 RECOVERING 子态的 BLOCKED issue 计数（启用且未暂停仓库）。"""
        count = 0
        for project in await self._store.list_projects():
            repo_id = project["repo_id"]
            if not await self._store.is_factory_enabled(repo_id):
                continue
            if await self._store.is_repo_paused(repo_id):
                continue
            for issue in await self._store.list_issues(repo_id,
                                                       state="BLOCKED"):
                if issue.get("recovery_state") == "RECOVERING":
                    count += 1
        return count

    async def _report(self, issue_id: str) -> bool:
        """升级报告（复用 FactoryReporter；fail-soft，不打断编排）。"""
        if self._reporter is None:
            return False
        try:
            return bool(await self._reporter.report_issue(issue_id))
        except Exception:
            logger.warning("recovery report failed: issue=%s", issue_id,
                           exc_info=True)
            return False

    async def _redispatch(self, issue_id: str) -> dict[str, Any]:
        """复用 unblock 既有重派路由表（不造新派发路径）。"""
        pre = await self._unblock._pre_blocked_state(issue_id)
        return await self._unblock._route_redispatch(issue_id, pre, pre)

    async def _escalate_fatal(self, issue_id: str, row: dict[str, Any],
                              entry: dict[str, Any],
                              cause: str) -> dict[str, Any]:
        """#71 致命/未知根因三档处置（共识 3/4/5）。

        full → 终止（跳过并记录，不升级人工）；ai-first → AI 分诊高置信
        自动处置（retry/terminate），低置信/解析失败升级；human/兜底 →
        原 WAITING_HUMAN 升级（fail-closed，ADR-0007）。
        """
        disp = await self._autonomy_disposition(
            row, issue_id=issue_id, event_id=entry["event_id"],
            entry_kind=entry["kind"], cause=cause,
            reason="root-cause-fatal", allow_retry=True)
        if disp is not None:
            return disp
        return await self._freeze_fatal(issue_id, entry["event_id"], cause)

    async def _freeze_fatal(self, issue_id: str, event_id: int,
                            cause: str) -> dict[str, Any]:
        """致命/未知根因：直接 WAITING_HUMAN 升级（fail-closed，ADR-0007）。

        #71：仅人决策档与 AI 先判低置信到达此处（全托管档已在
        _escalate_fatal 分流终止）。
        """
        out = await self._store.machine_transition(
            issue_id, recovery_state="WAITING_HUMAN",
            recovery_fields={"last_root_cause": cause},
            reason_rule="root-cause-fatal",
            idem_key=f"root-cause-fatal:{issue_id}:ev{event_id}")
        reported = await self._report(issue_id)
        return {"action": "escalated", "reason": "root-cause-fatal",
                "cause": cause, "reported": reported,
                "recovery_state": out.get("recovery_state")}

    async def _gateway_wait(self, issue_id: str, row: dict[str, Any],
                            event_id: int,
                            cause: str) -> dict[str, Any]:
        """网关未恢复：等待预算窗口；窗口耗尽 → WAITING_HUMAN（fail-closed）。

        #71 全托管档：网关窗口是基础设施等待（非 issue 自身失败），窗口耗尽
        不升级人工——重置窗口继续等待并审计；网关恢复后下轮按 transient-
        network 正常进恢复链（「不停全仓库」同样覆盖基础设施抖动场景）。
        """
        now = time.monotonic()
        started = self._gateway_wait_started.get(issue_id)
        if started is None or started[0] != event_id:
            self._gateway_wait_started[issue_id] = (event_id, now)
            elapsed = 0.0
        else:
            elapsed = now - started[1]
        if self._gateway_window_s > 0 and elapsed < self._gateway_window_s:
            return {"action": "waiting", "reason": "transient-gateway",
                    "cause": cause, "elapsed_s": round(elapsed, 1)}
        if (await self._tier(row["repo_id"])) == "full":
            self._gateway_wait_started[issue_id] = (event_id, time.monotonic())
            await autonomy.audit(
                self._store, issue_id, row.get("state"),
                "gateway-wait-continued",
                f"cause={cause};window={self._gateway_window_s}s;"
                "tier=full（基础设施等待不升级人工）")
            return {"action": "waiting",
                    "reason": "gateway-window-continued", "cause": cause}
        self._gateway_wait_started.pop(issue_id, None)
        out = await self._store.machine_transition(
            issue_id, recovery_state="WAITING_HUMAN",
            recovery_fields={"last_root_cause": cause},
            reason_rule="budget-exhausted",
            idem_key=f"gateway-window-exhausted:{issue_id}:ev{event_id}")
        reported = await self._report(issue_id)
        return {"action": "escalated", "reason": "gateway-window-exhausted",
                "cause": cause, "reported": reported,
                "recovery_state": out.get("recovery_state")}

    async def _attempt_recovery(self, issue_id: str, event_id: int,
                                cause: str) -> dict[str, Any]:
        """首次进入恢复：冷却/并发门 → RECOVERING CAS → 台账事件 → 重派。"""
        if await self._cooldown_active(issue_id, event_id):
            return {"action": "skipped", "reason": "cooldown", "cause": cause}
        if await self._recovering_count() >= self._concurrency_cap:
            return {"action": "skipped", "reason": "concurrency-cap",
                    "cause": cause}
        n = await self._episode_count(issue_id, event_id) + 1
        idem = f"recovery-attempt:{issue_id}:ev{event_id}:n{n}"
        out = await self._store.machine_transition(
            issue_id, recovery_state="RECOVERING",
            recovery_fields={"attempts_used": n,
                             "attempts_total": self._attempts_total,
                             "last_attempt_ts": now_iso(),
                             "last_root_cause": cause},
            reason_rule="enter-recovering", idem_key=idem)
        await self._store.append_event(
            "recovery_attempt", issue_id, "BLOCKED", "BLOCKED",
            idem_key=idem, result=f"cause={cause};n={n}")
        dispatch = await self._redispatch(issue_id)
        return {"action": "recovering", "cause": cause, "attempt": n,
                "dispatch": dispatch,
                "recovery_state": out.get("recovery_state")}

    async def _episode_gate(self, issue_id: str,
                            row: dict[str, Any]) -> dict[str, Any]:
        """RECOVERING episode 门：恢复任务状态 + 事件计数预算判定（fail-closed）。"""
        self._gateway_wait_started.pop(issue_id, None)
        entry = await self._entry_info(issue_id)
        if entry is None:
            return {"action": "skipped", "reason": "no-entry-event"}
        event_id = entry["event_id"]
        task = await self._scheduler.last_dev_task(issue_id)
        task_id = (task or {}).get("task_id")
        # episode 内预算：recovery_attempt 事件计数为权威
        # （DB attempts_used 在崩溃窗口可能滞后，最终以升级时写库计数为准）
        count = await self._episode_count(issue_id, event_id)
        action = blocked_recovery_action(
            "RECOVERING", (task or {}).get("status"),
            attempts_used=count, attempts_total=self._attempts_total,
            last_root_cause=row.get("last_root_cause"))
        if action == "recovery-verify-advanced":
            out = await self._store.machine_transition(
                issue_id, recovery_state="RECOVERY_VERIFYING",
                reason_rule="recover-verify",
                idem_key=(f"recover-verify:{issue_id}:ev{event_id}"
                          f":t{task_id or 'none'}"))
            return {"action": "verifying", "attempt": count,
                    "recovery_state": out.get("recovery_state")}
        if action == "recovery-orphan-exhausted":
            # #71：预算耗尽三档分流（full 终止 / ai-first 分诊 / human 升级）；
            # allow_retry=False——预算已尽，AI 也不开新重试（不变量不破）
            disp = await self._autonomy_disposition(
                row, issue_id=issue_id, event_id=event_id,
                entry_kind=entry["kind"],
                cause=row.get("last_root_cause") or "unknown",
                reason="budget-exhausted", allow_retry=False)
            if disp is not None:
                return disp
            out = await self._store.machine_transition(
                issue_id, recovery_state="WAITING_HUMAN",
                recovery_fields={"attempts_used": count,
                                 "last_root_cause": row.get("last_root_cause")},
                reason_rule="budget-exhausted",
                idem_key=f"budget-exhausted:{issue_id}:ev{event_id}")
            reported = await self._report(issue_id)
            return {"action": "escalated", "reason": "budget-exhausted",
                    "attempt": count, "reported": reported,
                    "recovery_state": out.get("recovery_state")}
        if action == "recovery-orphan-recorded":
            if await self._cooldown_active(issue_id, event_id):
                return {"action": "skipped", "reason": "cooldown",
                        "attempt": count}
            n = count + 1
            await self._store.append_event(
                "recovery_attempt", issue_id, "BLOCKED", "BLOCKED",
                idem_key=f"recovery-attempt:{issue_id}:ev{event_id}:n{n}",
                result=f"cause={row.get('last_root_cause')};n={n}")
            dispatch = await self._redispatch(issue_id)
            return {"action": "recovering", "attempt": n,
                    "dispatch": dispatch, "recovery_state": "RECOVERING"}
        if action == "recovery-inflight-wait":
            return {"action": "waiting", "reason": "recovery-inflight",
                    "attempt": count}
        if action == "recovery-fatal-frozen":
            # 防御分支：run_cycle 候选已跳过致命行，保留 fail-closed 出口
            # （#71：全托管档候选不再跳过致命行，此处三档分流兜底）
            disp = await self._autonomy_disposition(
                row, issue_id=issue_id, event_id=event_id,
                entry_kind=entry["kind"],
                cause=row.get("last_root_cause") or "unknown",
                reason="root-cause-fatal", allow_retry=True)
            if disp is not None:
                return disp
            out = await self._store.machine_transition(
                issue_id, recovery_state="WAITING_HUMAN",
                recovery_fields={"last_root_cause": row.get("last_root_cause")},
                reason_rule="root-cause-fatal",
                idem_key=f"root-cause-fatal:{issue_id}:ev{event_id}")
            reported = await self._report(issue_id)
            return {"action": "escalated", "reason": "root-cause-fatal",
                    "reported": reported,
                    "recovery_state": out.get("recovery_state")}
        return {"action": "skipped", "reason": action, "attempt": count}

    async def _verify_gate(self, issue_id: str,
                            row: dict[str, Any]) -> dict[str, Any]:
        """RECOVERY_VERIFYING 验证门（#37）：复读远端事实，只信外部。

        分支（ADR-0008 修订 / 设计文档 §4）：
        - 无 pr_open 事件（Case B）：恢复任务已 completed → machine_release
          放行回 DEVELOPING 并经 finish_dev_task 续跑常规收尾链
          （PR_OPEN → 评审派发）；续链失败（fail-closed 路径已自行回
          BLOCKED 并留事件）→ 不再迁移，下轮常规恢复路径按新事故处理。
        - 有 pr_open 事件（Case C）：PR 身份 6 项复读 + checks_gate CI 判定；
          全过 → 归还合并锁（release_after_verify）+ machine_release 放行回
          阻塞前主态 + redispatch 续链；任一硬失败 → WAITING_HUMAN；
          CI pending/missing/nonpass → 留 VERIFYING 下轮复核（不耗预算）。
        验证不写 recovery_attempt、不占恢复预算（复读不是重试）。

        #71：硬失败的档位分流见 _verify_fail（full 终止 / 其余升级人工）。
        """
        entry = await self._entry_info(issue_id)
        if entry is None:
            return {"action": "skipped", "reason": "no-entry-event"}
        event_id = entry["event_id"]
        pre = await self._unblock._pre_blocked_state(issue_id)
        # #76：PR 号经事实快照读取（原跨模块私有调用已退役）
        facts = await self._store.facts_for(issue_id)
        pr_number = facts["pr_number"]
        #71：row 透传验证链（_verify_fail 档位分流需要 repo/状态）
        if pr_number is None:
            return await self._verify_case_b(issue_id, row, event_id, pre)
        return await self._verify_case_c(issue_id, row, event_id, pre,
                                         pr_number)

    async def _verify_case_b(self, issue_id: str, row: dict[str, Any],
                             event_id: int,
                             pre: str) -> dict[str, Any]:
        """Case B（无 PR）：放行回 DEVELOPING 续跑常规收尾链。"""
        if pre not in ("CLAIMED", "DEVELOPING", "NEEDS_FIX"):
            return await self._verify_fail(
                row, issue_id, event_id, f"verify-prestate-unsupported:{pre}")
        task = await self._scheduler.last_dev_task(issue_id)
        if task is None or task.get("status") != "completed":
            return await self._verify_fail(row, issue_id, event_id,
                                           "verify-task-missing")
        try:
            await self._store.machine_release(
                issue_id, to_state="DEVELOPING",
                reason_rule="verify-passed",
                idem_key=f"verify-release:{issue_id}:ev{event_id}")
        except (ValueError, IllegalTransition) as exc:
            return await self._verify_fail(
                row, issue_id, event_id,
                "verify-release-rejected:"
                + redact_secrets(str(exc))[-120:])
        finish = await self._scheduler.finish_dev_task(
            issue_id, str(task["task_id"]))
        if not finish.get("finished"):
            # fail-closed 路径已自行回 BLOCKED 并留事件，不再迁移
            return {"action": "skipped", "reason": "release-chain-failed",
                    "detail": str(finish.get("reason") or "")[:120]}
        return {"action": "released", "reason": "verify-passed",
                "to_state": "DEVELOPING",
                "pr_number": finish.get("pr_number")}

    async def _verify_case_c(self, issue_id: str, row: dict[str, Any],
                             event_id: int, pre: str,
                             pr_number: int) -> dict[str, Any]:
        """Case C（有 PR）：身份复读 + CI 判定 + 合并锁，全过才放行。"""
        if self._gateway is None or self._merges is None:
            return await self._verify_fail(
                row, issue_id, event_id, "verify-unavailable")
        repo = row["repo_id"]
        proj = await self._store.get_project(repo)
        if proj is None:
            return await self._verify_fail(
                row, issue_id, event_id, "project-missing")
        gh_no = row["gh_issue_number"]
        branch = f"factory/issue-{gh_no}"
        try:
            pr = await self._gateway.read_pr(repo, pr_number)
        except GhError as exc:
            return await self._verify_fail(
                row, issue_id, event_id,
                "pr-read-failed:" + redact_secrets(str(exc))[-120:])
        reasons = verify_pr_identity(pr, repo=repo, head_ref=branch,
                                     base_ref=proj["base_ref"])
        if reasons:
            return await self._verify_fail(
                row, issue_id, event_id,
                "identity-rejected:"
                + redact_secrets(";".join(reasons))[-120:])
        app_map = required_app_map(proj["required_checks"]["pre_merge"])
        if not app_map:
            return await self._verify_fail(
                row, issue_id, event_id, "checks-unconfigured")
        head = (pr.get("head") or {}).get("sha")
        try:
            runs = await self._gateway.read_checks(repo, head)
        except GhError:
            return await self._verify_fail(
                row, issue_id, event_id, "checks-read-failed")
        verdict = evaluate_checks(set(app_map), runs, expected_sha=head,
                                  app_ids=app_map)
        if not verdict["ok"]:
            if any(v == "failed" for v in verdict["problems"].values()):
                return await self._verify_fail(
                    row, issue_id, event_id, "checks-failed")
            return {"action": "waiting", "reason": "checks-pending",
                    "detail": str(verdict.get("detail") or "")[:120]}
        if pre not in RELEASE_RULES["verify-passed"]:
            return await self._verify_fail(
                row, issue_id, event_id, f"release-target-unsupported:{pre}")
        await self._merges.release_after_verify(issue_id)
        await self._store.machine_release(
            issue_id, to_state=pre, reason_rule="verify-passed",
            idem_key=f"verify-release:{issue_id}:ev{event_id}")
        dispatch = await self._redispatch(issue_id)
        return {"action": "released", "reason": "verify-passed",
                "to_state": pre, "pr_number": pr_number,
                "dispatch": dispatch}

    async def _verify_fail(self, row: dict[str, Any], issue_id: str,
                           event_id: int, token: str) -> dict[str, Any]:
        """验证硬失败处置（#71 三档分流）。

        full 档：基础设施类失败（读 PR/checks 失败、接线缺失）不升级不终止
        ——留 VERIFYING 下轮复核（issue 自身未坏）；实质失败（身份/CI/
        续链）→ 自主终止（机器不变量不破：绝不放行坏 PR，只终止 issue）。
        其余档：原 WAITING_HUMAN 升级 + 验证失败报告（fail-soft）。
        """
        if (await self._tier(row["repo_id"])) == "full":
            if token.startswith(tuple(_VERIFY_INFRA_TOKENS)):
                await autonomy.audit(
                    self._store, issue_id, row.get("state"),
                    "verify-retry",
                    f"token={token[:80]};tier=full（基础设施等待复核）")
                return {"action": "waiting", "reason": "verify-infra-retry",
                        "detail": redact_secrets(token)[:120]}
            return await self._terminate(row, reason="verify-failed",
                                         detail=redact_secrets(token))
        idem = f"verify-failed:{issue_id}:ev{event_id}:{token}"
        out = await self._store.machine_transition(
            issue_id, recovery_state="WAITING_HUMAN",
            reason_rule="verify-failed", idem_key=idem)
        await self._store.append_event(
            "recovery_verify_failed", issue_id, "BLOCKED", "BLOCKED",
            idem_key=idem, result=redact_secrets(token)[:120])
        reported = await self._report_verify_failed(issue_id, token)
        return {"action": "escalated", "reason": "verify-failed",
                "detail": redact_secrets(token)[:120],
                "reported": reported,
                "recovery_state": out.get("recovery_state")}

    async def _report_verify_failed(self, issue_id: str,
                                    token: str) -> bool:
        """验证失败报告（复用 FactoryReporter；fail-soft，不打断编排）。"""
        if self._reporter is None:
            return False
        try:
            return bool(
                await self._reporter.report_recovery_verify_failed(
                    issue_id, token))
        except Exception:
            logger.warning("recovery verify report failed: issue=%s",
                           issue_id, exc_info=True)
            return False
