"""T20 票 20：IntakeService——开发任务统一入口（Secretary 对话与 API 共用）。

纪律（票 20 验收 / 用户约束）：
- Secretary 与 /api/factory/intake 共用同一 IntakeService（工厂面板只监控/控制）；
- planner 为只读工厂引擎任务（#50：引擎跟随 LD_FACTORY_ENGINE，缺省 codex）：
  按复杂度选用 skills，
  产出结构化 plan JSON；schema 不合法 → plan_failed（fail-closed）；
- 批量 Issue 创建带账本（issues_created JSON）：校验、去重、中途失败可恢复；
- 不新增运行时/消息中间件：复用 TaskManager 终态事件、store CAS/幂等键、
  调度循环周期补建（retry_pending）；recover() 重启核对。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from hashlib import sha1
from typing import Any

from app.agents.catalog import planner_agent_id, resolve_factory_engine
from app.dispatcher import Dispatcher
from app.factory.github import GhError, GitHubGateway, redact_secrets
from app.factory.store import FactoryStore
from app.submission import SubmissionService
from app.task_manager import TASK_TERMINAL_STATES, InvalidTransition, TaskManager

logger = logging.getLogger(__name__)

_MAX_ISSUES = 12
_MAX_TITLE_LEN = 120
_ISSUE_URL_RE = re.compile(r"https://\S+/issues/(\d+)")


def parse_plan(text: str | None) -> dict[str, Any] | None:
    """从 planner 回复中提取并校验 plan JSON（容忍前后散文包裹）。

    逐个 `{` 尝试 raw_decode；在通过 _validate_plan 的 dict 候选中取
    最后一个（planner 常在结尾给出最终 JSON）；无候选返回 None
    （调用方 fail-closed 转 plan_failed）。
    """
    if not text:
        return None
    s = str(text)
    decoder = json.JSONDecoder()
    candidates: list[dict[str, Any]] = []
    i = 0
    while i < len(s):
        j = s.find("{", i)
        if j < 0:
            break
        try:
            obj, end = decoder.raw_decode(s[j:])
            i = j + max(end, 1)
            if isinstance(obj, dict):
                candidates.append(obj)
        except ValueError:
            i = j + 1
    for cand in reversed(candidates):
        clean = _validate_plan(cand)
        if clean is not None:
            return clean
    return None


def _validate_issue(item: Any, titles: set[str]) -> dict[str, Any] | None:
    """校验单条 issue；合法则登记 title 并返回净化 dict，否则 None。"""
    if not isinstance(item, dict):
        return None
    title = str(item.get("title") or "").strip()
    if not title or len(title) > _MAX_TITLE_LEN or title in titles:
        return None
    titles.add(title)
    body = item.get("body")
    if not isinstance(body, str) or not body.strip():
        return None
    deps = _validate_deps(item.get("depends_on"))
    if deps is None:
        return None
    return {"title": title, "body": body, "depends_on": deps}


def _validate_deps(raw: Any) -> list[Any] | None:
    """depends_on：省略或列表（int>0 / 去空白非空字符串；bool 显式拒绝）。"""
    if raw is None:
        return []
    if not isinstance(raw, list):
        return None
    for dep in raw:
        if isinstance(dep, bool):
            return None
        if isinstance(dep, int) and dep > 0:
            continue
        if isinstance(dep, str) and dep.strip():
            continue
        return None
    return raw


def _validate_plan(raw: dict[str, Any]) -> dict[str, Any] | None:
    """校验 plan 形状，返回净化后的 dict（或 None）。

    规则：issues 1..12 条；每条 dict；title 非空、≤120 字、批内唯一；
    body 非空字符串；depends_on 省略或为列表（int>0 或去空白非空字符串；
    bool 显式拒绝——bool 是 int 子类）；plan_summary / skills_used 可选。
    """
    issues = raw.get("issues")
    if not isinstance(issues, list) or not 1 <= len(issues) <= _MAX_ISSUES:
        return None
    titles: set[str] = set()
    clean_issues: list[dict[str, Any]] = []
    for item in issues:
        issue = _validate_issue(item, titles)
        if issue is None:
            return None
        clean_issues.append(issue)
    plan: dict[str, Any] = {"issues": clean_issues}
    summary = raw.get("plan_summary")
    if summary is not None:
        if not isinstance(summary, str) or not summary.strip():
            return None
        plan["plan_summary"] = summary
    skills = raw.get("skills_used")
    if skills is not None:
        if not isinstance(skills, list) or not all(
                isinstance(x, str) for x in skills):
            return None
        plan["skills_used"] = skills
    return plan


def planner_instruction(*, repo_id: str, request_id: str,
                        description: str, clone_path: str,
                        existing_issues: list[dict] | None = None) -> str:
    """T20 Planner 只读规划任务工作单（Matt Pocock skills 按复杂度分流）。

    产出契约：回复末尾一个 JSON 对象（schema 见下），由 IntakeService.parse_plan
    校验；schema 不合 → 请求转 plan_failed（fail-closed）。

    T23：planner 在只读沙箱运行，无法调用 gh 或任何网络命令；
    existing_issues 非 None 时在工作单末尾追加预取 open issues 快照（intake 时刻取值）；
    为 None 时不追加（向后兼容既有测试）。

    #87：自 scheduler.py 迁入本模块（唯一使用方归位；scheduler 不再持有
    planner 指令构造——工厂指令构造各归其主）。
    """
    lines = [
        f"规划 {repo_id} 的 intake 请求 {request_id}（软件工厂 Planner 工作单）：",
        (f"1. 在 {clone_path} 中只读沙箱里分析需求（无法调用 gh 或任何网络命令；已有 issue 以本工作单末尾的预取快照为准，勿自行查询）："
         "不写文件、不改代码、不 push、不创建 issue / PR。"),
        f"2. 需求描述：{description}",
        ("3. 按任务复杂度选用 skills：简单 bug 修复 → 直接产出单 issue 方案；"
         "复杂功能 → to-spec / to-tickets（推荐粒度拆分）；拿不准 → ask-matt；"
         "需要原型验证 → prototype。只记录实际调用的 skill。"),
        ("4. 回复末尾给出一个 JSON 对象（整段合法 JSON，不要包裹在代码块外再写说明）："),
        ("{\"issues\":[{\"title\": \"...（唯一、≤120字）\",\n"
         "  \"body\": \"...（非空）\",\n"
         "  \"depends_on\": [ \"issue 标题\" 或正整数 gh 号 ]}],\n"
         " \"plan_summary\": \"...\",\n"
         " \"skills_used\": [\"实际调用的 skill 名\"]},"),
        ("   规则：issues 1..12 条；title 在批次内唯一；body 非空；"
         "depends_on 可省略（无依赖），字符串必须是本批内其它 issue 的 title，"
         "整数必须是仓库已存在的 gh issue 号；skills_used 可省略。"),
    ]
    if existing_issues is not None:
        lines.append(
            f"## 预取 open issues 快照（{repo_id}，intake 时刻取值；"
            "引用已有 issue 时 depends_on 直接写下列 gh 号，勿自行查询）：")
        if existing_issues:
            for it in existing_issues:
                lines.append(f"#{it.get('number')} {it.get('title')}")
        else:
            lines.append("（当前无 open issues）")
    return "\n".join(lines)


class IntakeService:
    """T20：intake 请求 → planner 任务 → 批量建 issue（统一入口服务）。"""

    def __init__(self, *, store: FactoryStore, gateway: GitHubGateway,
                 task_manager: TaskManager, dispatcher: Dispatcher,
                 submission: SubmissionService,
                 engine: str | None = None) -> None:
        self._store = store
        self._gateway = gateway
        self._tm = task_manager
        self._dispatcher = dispatcher
        # #87：任务创建唯一走提交接缝（planner 身份显式、只读不授权写；
        # 快照/decision 回填补齐迁移前缺失的可审计性）
        self._submission = submission
        # #50：planner 引擎跟随工厂引擎（显式入参 > LD_FACTORY_ENGINE > codex）
        self._engine = resolve_factory_engine(engine)
        self._lock = asyncio.Lock()       # submit 挂接段串行
        self._create_lock = asyncio.Lock()  # 事件路径/周期补建不并发建同批 issue

    # ---------- 提交（Secretary 工具与 API 共用同一入口） ----------
    async def submit(self, repo_id: str, description: str,
                     *, conversation_id: str | None = None
                     ) -> dict[str, Any]:
        desc = (description or "").strip()
        proj = await self._store.get_project(repo_id)
        if proj is None:
            projects = await self._store.list_projects()
            return {
                "ok": False,
                "error": "repo not registered",
                "registered_repos": [p["repo_id"] for p in projects],
            }
        if not desc:
            return {"ok": False, "error": "description empty"}
        idem_key = f"intake:{repo_id}:{sha1(desc.encode()).hexdigest()[:16]}"
        row = await self._store.create_request(
            repo_id, "intake", spec_ref=desc, idem_key=idem_key,
            conversation_id=conversation_id)
        state = row["state"]
        if state == "planned":
            return self._planned_view(row)
        if state == "plan_failed":
            return await self._plan_failed_view(row)
        # T23：planner 只读沙箱不能调 gh——服务端预取 open issues，
        # 快照随工作单注入；预取失败 fail-closed 转 plan_failed。
        open_issues = await self._prefetch_open_issues(row, repo_id)
        if open_issues is None:
            row = await self._store.get_request(row["request_id"])
            assert row is not None
            return await self._plan_failed_view(row)
        row = await self._ensure_planner_attached(
            row, proj, repo_id, desc, open_issues)
        state = row["state"]
        if state == "planned":
            return self._planned_view(row)
        if state == "plan_failed":
            return await self._plan_failed_view(row)
        return {
            "ok": True,
            "request_id": row["request_id"],
            "state": state,
            "planner_task_id": row["planner_task_id"],
            "repo_id": repo_id,
        }

    async def _prefetch_open_issues(
            self, row: dict[str, Any], repo_id: str
    ) -> list[dict] | None:
        """T23：服务端预取 open issues 快照（planner 只读沙箱不能调 gh）。

        预取失败时把请求标记为 plan_failed（fail-closed）并返回 None，
        由调用方重读 row 并返回 plan_failed 视图。
        """
        try:
            return await self._gateway.list_open_issues(repo_id)
        except GhError as exc:
            await self._fail_plan(
                row, f"issue 清单预取失败（fail-closed）：{exc}",
                via="prefetch")
            return None

    async def _ensure_planner_attached(
            self, row: dict[str, Any], proj: dict[str, Any],
            repo_id: str, desc: str, open_issues: list[dict],
    ) -> dict[str, Any]:
        """T20 幂等挂接：锁内若无 planner 任务则创建只读 planner 任务并挂接
        （并发时取消孤儿任务），返回锁后刷新 row。"""
        async with self._lock:
            if row["planner_task_id"] is None:
                # #87：经提交接缝创建（planner 身份显式、只读；issue_id 无工厂
                # 台账对应——intake 请求尚未产生 issue，以 request_id 作关联
                # 标签，仅用于接缝错误文案）。引擎未挂载 → EngineNotMountedError
                # 上抛（#86 接缝政策：planner 入口同样 fail-closed，迁移前无
                # 此检查——PR 对照表披露）。
                task, _task_engine = await self._submission.submit_for_issue(
                    issue_id=row["request_id"],
                    instruction=planner_instruction(
                        repo_id=repo_id, request_id=row["request_id"],
                        description=desc,
                        clone_path=proj["local_clone_path"],
                        existing_issues=open_issues),
                    workspace=proj["local_clone_path"],
                    sandbox_root=proj["local_clone_path"],
                    writes_authorized=False,
                    agent_id=planner_agent_id(self._engine),
                    engine=self._engine,
                )
                tid = task["task_id"]
                if not await self._store.attach_planner(row["request_id"], tid):
                    # 并发已有其它 planner 挂接：取消刚建的孤儿任务，不留队列残留
                    try:
                        await self._dispatcher.cancel_task(tid)
                    except (KeyError, InvalidTransition):
                        pass
            fresh = await self._store.get_request(row["request_id"])
            assert fresh is not None
            return fresh

    # ---------- planner 终态事件（_notify 转发；无锁、无递归、fail-closed） ----------
    async def on_task_state(self, event: dict[str, Any]) -> None:
        to = event.get("to")
        if to not in ("completed", "failed", "cancelled", "rejected"):
            return
        task_id = event.get("task_id")
        try:
            row = await self._store.request_by_planner_task(task_id)
            if row is None:
                return
            if to == "completed":
                result = event.get("result")
                if result is None:
                    task = await self._tm.get_task(task_id)
                    result = (task or {}).get("result")
                await self._apply_plan(row, result)
            else:
                task = await self._tm.get_task(task_id) or {}
                evidence = (event.get("error") or task.get("error")
                            or task.get("reject_reason") or to)
                await self._fail_plan(row, evidence, via=to)
        except Exception:
            logger.exception("intake: planner 任务终态事件处理失败")

    async def _apply_plan(self, row: dict[str, Any],
                          result: str | None) -> None:
        plan = parse_plan(result)
        if plan is None:
            await self._fail_plan(
                row, "planner plan JSON 无效/缺失："
                     + redact_secrets((result or "").strip())[-200:],
                via="completed")
            return
        if not await self._store.save_request_plan(
                row["request_id"], json.dumps(plan, ensure_ascii=False),
                "planned"):
            return  # CAS 拒绝（已 planned/plan_failed）——去重幂等
        await self.create_issues(row["request_id"])

    async def _fail_plan(self, row: dict[str, Any], evidence: str | None,
                         *, via: str) -> None:
        await self._store.save_request_plan(
            row["request_id"], None, "plan_failed",
            result=f"via={via};{redact_secrets((evidence or '').strip())[-200:]}")

    # ---------- 批量建 issue（两遍：按账本顺序创建 → 登记依赖） ----------
    async def create_issues(self, request_id: str) -> dict[str, Any]:
        """中途失败：落失败事件并停止；已建进账本，重试只补未完成不重复。"""
        async with self._create_lock:
            row = await self._store.get_request(request_id)
            assert row is not None
            plan = json.loads(row["plan_json"] or "{}")
            items: list[dict[str, Any]] = plan.get("issues") or []
            nums: list[int] = json.loads(row["issues_created"] or "[]")
            failed_at: int | None = None
            for i in range(len(nums), len(items)):
                try:
                    url = await self._gateway.create_issue(
                        row["repo_id"], items[i]["title"], items[i]["body"])
                except GhError as exc:
                    await self._store.append_event(
                        "request", request_id, "planned", "planned",
                        idem_key=(f"intake-issue-failed:"
                                  f"{request_id}:{i}:{len(nums)}"),
                        result=redact_secrets(str(exc))[-200:])
                    failed_at = i
                    break
                match = _ISSUE_URL_RE.search(url or "")
                if match is None:
                    await self._store.append_event(
                        "request", request_id, "planned", "planned",
                        idem_key=f"intake-issue-unparsed:{request_id}:{i}",
                        result=str(url)[:200])
                    failed_at = i
                    break
                no = int(match.group(1))
                nums = await self._store.append_issue_created(request_id, no)
                try:
                    await self._store.register_issue(
                        row["repo_id"], request_id, no,
                        idem_key=f"intake-issue:{request_id}:{no}")
                except Exception:
                    logger.exception(
                        "intake: gh 号已入账但 register_issue 失败")
            title_idx = {
                items[k]["title"]: n
                for k, n in enumerate(nums[:len(items)])
            }
            unknown_deps: list[str] = []
            for idx, no in enumerate(nums[:len(items)]):
                for dep in items[idx].get("depends_on") or []:
                    if isinstance(dep, int):
                        await self._store.add_dependency(row["repo_id"], no, dep)
                    elif dep in title_idx:
                        await self._store.add_dependency(
                            row["repo_id"], no, title_idx[dep])
                    else:
                        unknown_deps.append(
                            f"{items[idx]['title']}->{dep}")
            if unknown_deps:
                await self._store.append_event(
                    "request", request_id, "planned", "planned",
                    idem_key=(f"intake-deps-unknown:{request_id}"
                              f":{len(unknown_deps)}"),
                    result=";".join(unknown_deps)[:500])
            return {
                "request_id": request_id,
                "created": len(nums),
                "issues_created": nums,
                "pending": [items[i]["title"]
                            for i in range(len(nums), len(items))],
                "failed_at": failed_at,
                "unknown_deps": unknown_deps,
            }

    # ---------- 重启恢复（不受调度器开关约束、不阻断启动） ----------
    async def recover(self) -> None:
        """核对重启后的 planner 任务：completed → 应用规划；终态 → fail-closed。

        进行中（queued/running）留给事件路径；任务记录消失 → fail-closed。
        """
        for row in await self._store.list_planner_requests():
            if row["state"] in ("planned", "plan_failed"):
                continue
            task = await self._tm.get_task(row["planner_task_id"])
            if task is None:
                await self._fail_plan(
                    row, "planner task vanished (restart reconcile)",
                    via="vanished")
                continue
            status = task.get("status")
            if status in ("completed", "reported"):
                await self._apply_plan(row, task.get("result"))
            elif status in TASK_TERMINAL_STATES:
                await self._fail_plan(
                    row,
                    task.get("error") or task.get("reject_reason") or status,
                    via=status)

    # ---------- 周期补建（工厂循环调用；受调度器开关门控） ----------
    async def retry_pending(self) -> None:
        """补建 planned 请求未完成的批量创建（幂等、不重复建）。"""
        for row in await self._store.list_planner_requests():
            if row["state"] != "planned":
                continue
            try:
                items = (json.loads(row["plan_json"] or "{}")
                         .get("issues") or [])
                nums = json.loads(row["issues_created"] or "[]")
            except (TypeError, ValueError):
                continue
            if len(nums) < len(items):
                try:
                    await self.create_issues(row["request_id"])
                except Exception:
                    logger.exception("intake: 补建未完成 issue 失败")

    # ---------- 响应视图 ----------
    def _planned_view(self, row: dict[str, Any]) -> dict[str, Any]:
        plan = json.loads(row["plan_json"] or "{}")
        items = plan.get("issues") or []
        nums = json.loads(row["issues_created"] or "[]")
        return {
            "ok": True,
            "request_id": row["request_id"],
            "state": "planned",
            "repo_id": row["repo_id"],
            "issues_created": nums,
            "pending_issues": [it["title"] for it in items[len(nums):]],
            "plan_summary": plan.get("plan_summary"),
            "skills_used": plan.get("skills_used"),
        }

    async def _plan_failed_view(self, row: dict[str, Any]) -> dict[str, Any]:
        evidence = ""
        for ev in reversed(
                await self._store.events("request", row["request_id"])):
            if ev.get("to_state") == "plan_failed":
                evidence = ev.get("result") or ""
                break
        return {
            "ok": False,
            "request_id": row["request_id"],
            "state": "plan_failed",
            "error": "规划失败",
            "evidence": evidence[-200:],
        }
