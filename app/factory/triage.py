"""#71 AI 先判分诊：一次性结构化工单（复用引擎适配器/TaskManager 管道）。

共识 4：恢复编排器在 fail-closed 决策点（规则表判 fatal/unknown 或预算耗尽）
插入 AI 分类步骤——输出根因类别 + 置信度 + 建议处置；解析失败按低置信处理
（fail-closed，升级人工）。高置信自动处置（retry/terminate），低置信升级
WAITING_HUMAN（人兜底）。

机器不变量不绕过（共识 6）：分诊是只读分析任务（writes_authorized=False，
无 PR/合并/推送能力面），结论只落入恢复编排器既有处置路由；CI/身份门禁、
沙箱、基线保护不因分诊结论改变。

任务管道：提交接缝 submit_for_issue（#87：工厂侧 create_task 绕过点退役；
triage 身份 <engine>:triage 启动播种，快照/decision 回填）→ Dispatcher →
引擎适配器（与开发任务同一运行时，不造新派发路径）；有界等待（超时按设施
不可用 TriageUnavailable，#99），结果 JSON 严格校验（缺字段/类型错/置信度
越界 → None = 低置信）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from app.agents.catalog import resolve_factory_engine, triage_agent_id
from app.submission import SubmissionService

logger = logging.getLogger(__name__)

#: 任务成功终态（completed 为 Dispatcher 直迁态，reported 为其下游迁移态）
_TRIAGE_SUCCESS = frozenset({"completed", "reported"})

#: 任务失败终态
_TRIAGE_FAILURE = frozenset({"failed", "cancelled", "rejected"})

#: 高置信阈值（≥ 才自动处置；低于或解析失败 → 低置信 → 人兜底）
TRIAGE_CONFIDENCE = 0.7

#: 建议处置枚举
TRIAGE_ACTIONS = frozenset({"retry", "terminate", "escalate"})

#: 分诊默认超时（秒）与轮询间隔
DEFAULT_TRIAGE_TIMEOUT_S = 180.0
DEFAULT_TRIAGE_POLL_S = 1.0


class TriageUnavailable(Exception):
    """分诊设施不可用：任务创建失败 / 任务非成功终态 / 有界等待超时（#99）。

    与「解析失败低置信」（AI 有产出但解析/校验失败或置信不足 → classify
    返回 None）显式区分：本异常表示分诊任务根本没有交付结论，调用方应
    审计显式标记 triage-unavailable（处置行为不变——fail-closed 仍升级
    人工）。其余未预期异常仍按低置信 None 处理（fail-closed 纪律不变）。
    """

#: 结果中 JSON 对象提取（围栏/裸文本兜底；取第一个平衡花括号块）
_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


@dataclass(frozen=True)
class TriageVerdict:
    """AI 分诊结论（结构化工单输出，经严格校验）。"""

    root_cause: str
    confidence: float
    action: str
    reason: str


def build_instruction(*, repo_id: str, gh_issue_number: Any,
                      entry_kind: str, cause: str,
                      error_text: str | None,
                      context: str = "") -> str:
    """构造一次性结构化工单（纪律全部写入工单，不靠运行时约束兜底）。"""
    err = (error_text or "（无错误文本）")[:800]
    ctx = f"\n- 决策点上下文：{context}" if context else ""
    return (
        "【工厂 AI 分诊工单 · 一次性 · 只读】\n"
        "你是软件工厂的故障分诊员。根据以下失败现场输出结构化分诊结论。\n\n"
        "## 失败现场\n"
        f"- 仓库：{repo_id}\n"
        f"- issue：#{gh_issue_number}\n"
        f"- 入口事件：{entry_kind}\n"
        f"- 规则表根因：{cause}{ctx}\n"
        f"- 错误摘要：{err}\n\n"
        "## 输出契约（严格遵守）\n"
        "只输出一个 JSON 对象，不得输出其他文本：\n"
        '{"root_cause": "transient-network|transient-gateway|retry-exhausted'
        '|restart-orphan|fatal-security|unknown", '
        '"confidence": 0.0, "action": "retry|terminate|escalate", '
        '"reason": "一句话依据"}\n\n'
        "## 纪律\n"
        "- 只读分析：不修改任何文件、不执行有副作用的命令。\n"
        "- confidence 为 0..1 浮点；拿不准就低置信并 action=escalate。\n"
        "- action=retry 仅当根因属瞬时/可恢复类；fatal-security 只能 "
        "terminate 或 escalate。")


def _extract_json(text: str) -> str | None:
    """从引擎输出提取 JSON 候选：```json 围栏优先，否则首尾花括号切片。"""
    fence = _FENCE_RE.search(text)
    if fence:
        return fence.group(1)
    start = text.find("{")
    end = text.rfind("}")
    if 0 <= start < end:
        return text[start:end + 1]
    return None


def _validate_payload(data: dict) -> TriageVerdict | None:
    """严格校验工单四字段；任何字段非法 → None（低置信）。"""
    cause = data.get("root_cause")
    confidence = data.get("confidence")
    action = data.get("action")
    reason = data.get("reason")
    if not isinstance(cause, str) or not cause.strip():
        return None
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        return None
    if not 0.0 <= float(confidence) <= 1.0:
        return None
    if not isinstance(action, str) or action not in TRIAGE_ACTIONS:
        return None
    if not isinstance(reason, str):
        return None
    return TriageVerdict(root_cause=cause.strip(),
                         confidence=float(confidence),
                         action=action,
                         reason=reason.strip()[:200])


def parse_verdict(result: str | None) -> TriageVerdict | None:
    """解析分诊结果 JSON（严格校验；任何失败 → None = 低置信）。"""
    if not result or not str(result).strip():
        return None
    candidate = _extract_json(str(result))
    if candidate is None:
        return None
    try:
        data = json.loads(candidate)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    return _validate_payload(data)


class EngineTriage:
    """引擎分诊客户端：一次性只读任务 + 有界等待 + 严格解析。

    注入提交接缝 SubmissionService（#87：任务创建唯一走 submit_for_issue，
    triage 身份显式、只读不授权写）与 TaskManager（终态轮询/结果读取，与
    工厂开发任务同一运行面）；engine 缺省跟随 LD_FACTORY_ENGINE（与调度器
    同源解析）。任务创建失败（含引擎未挂载 EngineNotMountedError / 路由
    失败 RoutingError——对位 #99 全部折入 task-create-failed）/ 任务非成功
    终态 / 超时 → TriageUnavailable（调用方审计标记 triage-unavailable）；
    其余异常 / 解析失败 → None（低置信，调用方升级人工——fail-closed）。
    """

    def __init__(self, task_manager: Any, *, submission: SubmissionService,
                 engine: str | None = None,
                 timeout_s: float = DEFAULT_TRIAGE_TIMEOUT_S,
                 poll_s: float = DEFAULT_TRIAGE_POLL_S) -> None:
        self._tm = task_manager
        self._submission = submission
        self._engine = resolve_factory_engine(engine)
        self._timeout_s = max(1.0, float(timeout_s))
        self._poll_s = max(0.05, float(poll_s))

    async def classify(self, *, repo_id: str, gh_issue_number: Any,
                       entry_kind: str, cause: str,
                       error_text: str | None = None,
                       workspace: str | None = None,
                       context: str = "") -> TriageVerdict | None:
        """执行一次 AI 分诊；返回校验后的结论或 None（低置信）。

        #99：分诊设施不可用（任务创建失败 / 任务非成功终态 / 超时）上抛
        TriageUnavailable——调用方审计显式标记 triage-unavailable（与解析
        失败低置信区分）；其余未预期异常仍按低置信 None（fail-closed，
        调用方升级人工）。
        """
        try:
            return await self._classify_locked(
                repo_id=repo_id, gh_issue_number=gh_issue_number,
                entry_kind=entry_kind, cause=cause,
                error_text=error_text, workspace=workspace, context=context)
        except TriageUnavailable:
            raise
        except Exception:
            logger.exception("AI 分诊失败（按低置信处理）: issue=#%s",
                             gh_issue_number)
            return None

    async def _classify_locked(self, *, repo_id: str, gh_issue_number: Any,
                               entry_kind: str, cause: str,
                               error_text: str | None,
                               workspace: str | None,
                               context: str) -> TriageVerdict | None:
        instruction = build_instruction(
            repo_id=repo_id, gh_issue_number=gh_issue_number,
            entry_kind=entry_kind, cause=cause, error_text=error_text,
            context=context)
        try:
            # #87：经提交接缝创建（triage 身份显式、只读不授权写——语义与
            # 迁移前一致；快照/decision 回填补齐迁移前缺失的可审计性）。
            # issue_id 无工厂台账对应（分诊发生在恢复决策点），以
            # triage:<repo>#<gh> 作关联标签——仅用于接缝错误文案。
            # workspace 可能为 None（项目行缺失）——接缝按缺省 workspace
            # 分配兜底（只读分析不依赖克隆存在）。
            task, _task_engine = await self._submission.submit_for_issue(
                issue_id=f"triage:{repo_id}:#{gh_issue_number}",
                instruction=instruction,
                workspace=workspace,
                engine=self._engine,
                agent_id=triage_agent_id(self._engine),
                writes_authorized=False)
        except Exception as exc:
            # #99：引擎任务创建失败 = 分诊设施不可用（显式区别于解析失败低置信；
            # 消息只含异常摘要，脱敏在调用方审计边界执行）。#87 对位：接缝的
            # EngineNotMountedError / RoutingError / TaskSubmissionError 同属
            # 「任务建不出来」，一律折入本异常——recovery 只捕获
            # TriageUnavailable，任何接缝异常不得裸穿破坏审计分流。
            raise TriageUnavailable(f"task-create-failed: {exc}") from exc
        task_id = task["task_id"]
        status = await self._await_terminal(task_id)
        if status not in _TRIAGE_SUCCESS:
            logger.warning("AI 分诊任务未成功完成: task=%s status=%s",
                           task_id, status)
            # #99：非成功终态（failed/cancelled/rejected/missing）与超时
            # （timeout）同为设施不可用——AI 未交付结论，不是「判低置信」
            raise TriageUnavailable(f"task-not-success: {status}")
        task = await self._tm.get_task(task_id)
        return parse_verdict((task or {}).get("result"))

    async def _await_terminal(self, task_id: str) -> str:
        """有界轮询等待任务终态；超时返回 'timeout'（任务留待自然结束）。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._timeout_s
        status = "queued"
        while loop.time() < deadline:
            task = await self._tm.get_task(task_id)
            status = (task or {}).get("status") or "missing"
            if status in _TRIAGE_SUCCESS or status in _TRIAGE_FAILURE:
                return status
            if status == "missing":
                return status
            await asyncio.sleep(self._poll_s)
        return "timeout"
