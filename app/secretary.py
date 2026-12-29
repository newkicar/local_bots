"""票 06：Secretary——自然语言派活、只读文件发现、任务工具接线。

纪律（方案文档第七节 / ADR-0001 / 票 06 验收）：
- 秘书是独立 DeepAgents 主代理，模型独立配置（ld_secretary_*，默认 mimo2codex 回环网关）；
- 引擎路由：缺省 jarvis；仅用户明说"用 Codex"才 codex（无 LLM 路由、无公司数据自动判定）；
- 文件发现：仅授权目录内（ld_secretary_authorized_dirs）、只读、带超时与结果数量上限，
  绝不扫全盘；权限由服务端 + Windows 账户强制，不靠 prompt（prompt 注入不能扩权）；
- 任务六件工具：submit_task / start_agent_session / list_tasks / get_task /
  followup_task / cancel_task——委派后本轮即结束，不等待引擎完成（"假异步"根治）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.tools import tool

from app.agents.router import AgentRouter, RoutingError
from app.dispatcher import Dispatcher
from app.memory import MemoryStore
from app.settings import Settings
from app.submission import SubmissionService, TaskSubmissionError
from app.task_manager import InvalidTransition, TaskManager

logger = logging.getLogger(__name__)

#: 发现类操作默认上限（构造函数 caps 可覆盖，测试用极小值）；超时/截断都返回 JSON，绝不失控。
DEFAULT_CAPS: dict[str, Any] = {
    "timeout_s": 30.0,               # 单次发现操作整体超时
    "list_dir_max": 500,            # list_dir 条目上限
    "glob_max_files": 200,          # find_files 结果上限
    "grep_max_matches": 50,         # grep_files 命中上限
    "grep_max_files_scanned": 2000, # grep_files 扫描文件数上限
    "read_max_chars": 20000,        # peek_file 读取字符上限
    "list_tasks_max": 50,           # list_tasks 结果上限
    "delay_s": 0.0,                 # 压测旋钮：>0 时每个发现操作先行睡够该时长（仅用于验证超时路径）
}

_GREP_MAX_FILE_BYTES = 1_000_000    # grep 跳过大文件（避免慢速全盘读取）
_HISTORY_MAX = 40                  # chat 携带的对话历史上限


# 票 22：任务级对话上下文变量（chat() 入口设置，factory_intake 读取透传）：
# 绑定当前 asyncio 任务，并发 chat 互不交叉；退出 reset token 防泄到下一调用。
_intake_conversation: ContextVar[str | None] = ContextVar(
    "intake_conversation", default=None)

SYSTEM_PROMPT = """你是"Local Dots"的秘书：帮用户用自然语言派发后台任务、追问并汇总结果。严格遵守：
1. 派活：一次性任务用 submit_task；长期会话用 start_agent_session（后续用 followup_task 在同一任务内追问）。
   引擎路由：缺省一律 jarvis；仅当用户明说"用 Codex / 交给 Codex"才传 engine="codex"。不要自行猜引擎。
2. 委派后本轮立即结束：不等待任务完成；系统会自动把"任务跟进"消息推送到对话（完成/失败/被拒/取消/待审批），无需你人工跟进；中间态可用 get_task / list_tasks 查询。
3. 文件发现（只读）：用户提到某项目/目录/文件时，先用 list_dir / find_files / grep_files / peek_file
   在本提示词末列出的授权目录列表下定位（不要猜测路径），再把任务派到定位到的目录（workspace 参数）。
   你没有任何写文件/执行命令的权限；不要调用 write_file / edit_file / execute 之类的工具。
4. 追问：用户问此前某个任务时，用 followup_task 在原任务 Thread 内追问（不混其他上下文）；取消用 cancel_task。
5. 汇总结果：用 get_task（含 runs 历史、通知与副作用台账）；若某 Run 处于 waiting-approval，
   告知用户待审批，并说明审批来源（黑名单或重启核对）。
6. 用简洁中文回复；涉及任务时附 task_id。
"""


def _jerr(msg: str) -> str:
    """统一 JSON 错误体：工具永不向 LLM 抛异常，错误以可读 JSON 文本返回。"""
    return json.dumps({"error": msg}, ensure_ascii=False)


def _safe_json(content: Any) -> Any:
    try:
        return json.loads(content)
    except (ValueError, TypeError):
        return None


def _text_of(content: Any) -> str:
    """从 AIMessage.content 提取展示文本（str 或 block 列表两种形态）。"""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
            elif isinstance(block, str):
                parts.append(block)
        return "".join(parts).strip()
    return str(content).strip() if content else ""


class Secretary:
    """秘书主代理：意图路由 + 只读文件发现 + 任务工具接线。

    - model 可注入（测试用脚本化假模型）；缺省时按 Settings 惰性构建真实模型（mimo2codex 网关）；
    - 发现工具：服务端授权目录强校验 + 只读 + asyncio.timeout 超时 + 结果上限；
    - 任务工具：包 TaskManager/Dispatcher，KeyError/InvalidTransition 一律转 JSON 错误体。
    """

    def __init__(
        self,
        tm: TaskManager,
        dispatcher: Dispatcher,
        settings: Settings,
        *,
        model: BaseChatModel | None = None,
        caps: dict[str, Any] | None = None,
        memory: MemoryStore | None = None,
        router: AgentRouter | None = None,
        default_engine: str = "jarvis",
    ) -> None:
        self._tm = tm
        self._dispatcher = dispatcher
        self._memory = memory
        self._router = router
        # #47: 缺省引擎与 router/submission 消费同一兜底结果（main 解析后注入）；
        # 未注入时保持旧行为（缺省 jarvis）
        self._default_engine = (default_engine or "jarvis").strip().lower()
        self._submission = SubmissionService(
            tm, router, settings, default_engine=self._default_engine)
        self._settings = settings
        self._caps = {**DEFAULT_CAPS, **(caps or {})}
        self._model = model
        self._agent = None
        self._factory_intake = None  # 票 20：工厂 intake（set_factory_intake 注入；None=未接线）
        self._factory_status = None  # #46 子单 E：工厂状态源（set_factory_status 注入；None=未接线）
        # #94：引擎名走 Dispatcher 公共属性 engine_names（不再私入 _engines）；
        # dispatcher 可为 None（仅用发现/摘要能力的测试接线）→ 空集保守拒绝
        self._engine_names: set[str] = (
            set(dispatcher.engine_names) if dispatcher is not None else set()
        )
        # 授权目录根（normcase + resolve；Windows 大小写不敏感的包含判定）
        self._roots: list[Path] = [
            Path(os.path.normcase(str(p))).resolve() for p in settings.authorized_dirs
        ]
        self._roots_display: list[Path] = [
            Path(str(p)).resolve() for p in settings.authorized_dirs
        ]

    def set_factory_intake(self, intake: Any) -> None:
        """票 20：接入工厂 intake 入口（Secretary 与 API 共用同一 IntakeService）；
        下次使用时重建 agent。"""
        self._factory_intake = intake
        self._agent = None

    def set_factory_status(self, source: Any) -> None:
        """#46 子单 E：接入工厂 issue 阻塞/恢复状态源（FactoryDashboard，
        只读聚合 + 脱敏视图）；下次使用时重建 agent。"""
        self._factory_status = source
        self._agent = None

    # ---------- 对话入口 ----------

    async def chat(
        self, message: str, history: list[dict[str, str]] | None = None,
        *, conversation_id: str | None = None
    ) -> dict[str, Any]:
        """自然语言消息 → {"reply", "task_ids"}；本次调用不等待任务完成。

        票 22：conversation_id 为来源对话；该对话内 factory_intake 提交
        绑定此对话，工厂终态结果回推到该对话。
        """
        token = _intake_conversation.set(conversation_id)
        try:
            return await self._chat_impl(message, history)
        finally:
            _intake_conversation.reset(token)

    async def _chat_impl(
            self, message: str,
            history: list[dict[str, str]] | None = None
    ) -> dict[str, Any]:
        """chat 正文（票 22：对话上下文变量由 chat() 入口设置，任务级隔离）。"""
        msgs: list[BaseMessage] = []
        for h in (history or [])[-_HISTORY_MAX:]:
            role = str(h.get("role", ""))
            content = str(h.get("content", ""))
            if role == "user" and content:
                msgs.append(HumanMessage(content=content))
            elif role == "assistant" and content:
                msgs.append(AIMessage(content=content))
        msgs.append(HumanMessage(content=str(message)))
        result = await self._get_agent().ainvoke({"messages": msgs})
        reply = ""
        task_ids: list[str] = []
        for m in result.get("messages", []):
            if isinstance(m, ToolMessage) and m.name in ("submit_task", "start_agent_session"):
                d = _safe_json(m.content)
                if isinstance(d, dict) and d.get("task_id") and not d.get("error"):
                    task_ids.append(str(d["task_id"]))
            elif isinstance(m, AIMessage) and not m.tool_calls:
                txt = _text_of(m.content)
                if txt:
                    reply = txt
        return {"reply": reply, "task_ids": task_ids}

    def _get_agent(self):
        """惰性构建 DeepAgents 主代理（一次）；注入模型优先，否则按 Settings 取。"""
        if self._agent is None:
            from deepagents import create_deep_agent

            model = self._model if self._model is not None else self._default_model()
            self._agent = create_deep_agent(
                model=model,
                tools=self._build_tools(),
                system_prompt=self.system_prompt(),
            )
        return self._agent

    def system_prompt(self) -> str:
        """本实例的完整系统提示词：基础纪律 + 授权目录列表 + 跨对话共享记忆（若配置）。"""
        prompt = SYSTEM_PROMPT + self._authorized_roots_note()
        prompt += self._memory_note()
        if self._factory_intake is not None:
            prompt += (
                "\n【开发任务】用户要求对已登记仓库做开发任务（加功能、修 bug）"
                "时，用 factory_intake 工具异步提交；它返回请求状态 JSON，"
                "进度/结果在工厂面板查看；勿用 submit_task 直接对仓库开发工作建任务。")
        if self._factory_status is not None:
            prompt += (
                "\n【工厂阻塞/恢复状态】用户询问工厂 issue 的阻塞原因、恢复进展、"
                "尝试次数、验证结果或下一步时，用 factory_issue_status 工具查询并"
                "转述脱敏视图，不得编造视图之外的错误原文：\n"
                "- 呈现：根因枚举词、恢复子态、尝试预算（attempts_used/attempts_total）、"
                "验证结论、建议动作（suggested_action）、关联 issue/run/事件；\n"
                "- recovery_state 为 RECOVERING / RECOVERY_VERIFYING 时：机器正在自动恢复，"
                "只汇报进展与下一步；不得要求用户提供解除理由，不得要求用户自行诊断"
                "或执行运维操作；\n"
                "- recovery_state 为 WAITING_HUMAN 时：说明需要人工决策，给出需要的最小"
                "操作与影响，不要求用户填写技术性解除理由；用户是决策者，不是运维工程师；\n"
                "- 用户未指明具体 issue 时，先用 state=\"BLOCKED\" 列出被阻塞的 issue，"
                "再按需细查。")
        return prompt

    def _memory_note(self) -> str:
        """跨对话共享记忆（多对话共享、跨重启持久）；无条目时不注入。"""
        if self._memory is None:
            return ""
        items = self._memory.list()
        if not items:
            return ""
        lines = [f"- {it['content']}" for it in items[-20:]]
        return (
            "\n跨对话共享记忆（之前对话沉淀的长期结论，多个对话共享，可参考但需结合当前上下文核实）：\n"
            + "\n".join(lines)
            + "\n重要且长期有效的结论可用 save_memory 工具存入共享记忆（一两句话，勿存敏感信息）。"
        )

    def _authorized_roots_note(self) -> str:
        lines = [f"- {p}" for p in self._roots_display] or ["-（未配置授权目录：只读发现不可用）"]
        return (
            "\n授权目录（只读；文件发现只能在这些目录下进行，"
            "list_dir / find_files / grep_files / peek_file 的路径必须是它们的绝对路径）：\n"
            + "\n".join(lines)
        )

    def _default_model(self) -> BaseChatModel:
        """秘书模型（OpenAI 兼容网关；默认 Settings 指向 mimo2codex 回环，不出回环）。"""
        from langchain.chat_models import init_chat_model

        s = self._settings
        return init_chat_model(
            f"openai:{s.ld_secretary_model}",
            base_url=s.ld_secretary_base_url,
            api_key=s.ld_secretary_api_key,
        )

    # ---------- 对话摘要（票 13：首轮回复后后台生成，直接调模型不走 agent） ----------

    async def summarize(self, messages: list[dict[str, str]]) -> str | None:
        """把对话尾部消息总结为 ≤50 字中文摘要；失败返回 None（静默，绝不抛）。"""
        try:
            model = self._model if self._model is not None else self._default_model()
            history_msgs: list[BaseMessage] = []
            for h in (messages or [])[-8:]:
                role = str(h.get("role", ""))
                content = str(h.get("content", ""))
                if role == "user" and content:
                    history_msgs.append(HumanMessage(content=content))
                elif role == "assistant" and content:
                    history_msgs.append(AIMessage(content=content))
            if not history_msgs:
                return None
            result = await model.ainvoke(
                [SystemMessage(content="把这段对话总结成一句不超过50字的中文摘要，只输出摘要本身")]
                + history_msgs
            )
            text = _text_of(getattr(result, "content", None))
            return text or None
        except Exception as exc:
            logger.warning("对话摘要生成失败", exc_info=exc)
            return None

    # ---------- 任务工具内核 ----------

    async def _submit(
        self,
        instruction: str,
        engine: str | None,
        workspace: str | None,
        writes_authorized: bool,
        *,
        session: bool,
        agent_id: str | None = None,
    ) -> str:
        eng = (engine or self._default_engine).strip().lower()
        if eng not in self._engine_names:
            return _jerr(f"未知引擎: {engine!r}；可用: {sorted(self._engine_names)}")
        if agent_id is not None and self._router is None:
            return _jerr("agent 路由未接线（router 未接线），拒绝显式 agent 提交")
        if workspace is not None and not os.path.isdir(os.path.normcase(str(workspace))):
            return _jerr(f"workspace 不存在或不是目录: {workspace}")
        try:
            task, task_engine = await self._submission.submit(
                instruction,
                engine=engine,
                workspace=workspace,
                writes_authorized=writes_authorized,
                agent_id=agent_id,
            )
        except RoutingError as exc:
            return _jerr(f"agent 校验失败: {exc.full_detail}")
        except TaskSubmissionError as exc:
            return _jerr(exc.detail)
        hint = (
            "会话已建立；后续用 followup_task(task_id) 在同一 Thread 追问；本轮不等待执行完成。"
            if session
            else "已进入队列；本轮不等待完成；系统会自动把任务结果跟进消息推送到对话，无需人工查询。"
        )
        return json.dumps(
            {"task_id": task["task_id"], "status": task["status"], "engine": task_engine,
             "workspace": task["workspace"], "session": session, "hint": hint},
            ensure_ascii=False,
        )

    # ---------- 发现工具内核（只读 + 授权目录 + 上限；超时由 _with_timeout 包裹） ----------

    def _authorized_path(self, p: str) -> tuple[Path | None, str | None]:
        """服务端授权校验：仅允许授权目录内路径；返回 (路径, None) 或 (None, 错误 JSON)。"""
        try:
            target = Path(os.path.normcase(str(p))).resolve()
        except (OSError, RuntimeError, ValueError):
            return None, _jerr(f"无效路径: {p}")
        for root in self._roots:
            try:
                target.relative_to(root)
                return target, None
            except ValueError:
                continue
        return None, _jerr(f"路径超出授权目录: {p}（只能在授权目录内做只读发现）")

    async def _with_timeout(self, core: Callable, *args: Any) -> str:
        """同步内核放线程池跑，asyncio.timeout 整体封顶；超时返回 JSON 提示（后台线程自行结束）。"""
        try:
            async with asyncio.timeout(self._caps["timeout_s"]):
                return await asyncio.to_thread(core, *args)
        except TimeoutError:
            return _jerr(
                f"操作超时（> {self._caps['timeout_s']}s）；请缩小搜索范围或调低结果上限后重试"
            )

    def _list_dir_core(self, path: str) -> str:
        time.sleep(self._caps.get("delay_s") or 0.0)
        target, err = self._authorized_path(path)
        if err:
            return err
        if not target.is_dir():
            return _jerr(f"不是目录: {path}")
        cap = int(self._caps["list_dir_max"])
        entries: list[dict[str, Any]] = []
        truncated = False
        try:
            for i, e in enumerate(sorted(target.iterdir(), key=lambda x: x.name)):
                if i >= cap:
                    truncated = True
                    break
                is_file = e.is_file()
                entries.append(
                    {"name": e.name, "is_dir": not is_file,
                     "size": (e.stat().st_size if is_file else None)}
                )
        except OSError as exc:
            return _jerr(f"无法读取目录: {exc}")
        out: dict[str, Any] = {"path": str(target), "entries": entries}
        if truncated:
            out["note"] = f"截断：仅显示前 {cap} 项"
        return json.dumps(out, ensure_ascii=False)

    def _find_files_core(self, pattern: str, root: str) -> str:
        time.sleep(self._caps.get("delay_s") or 0.0)
        target, err = self._authorized_path(root)
        if err:
            return err
        g = pattern if "**" in pattern else f"**/{pattern}"
        cap = int(self._caps["glob_max_files"])
        hits: list[dict[str, Any]] = []
        truncated = False
        try:
            n = 0
            for f in sorted(target.glob(g)):
                if f.is_file():
                    if n >= cap:
                        truncated = True
                        break
                    hits.append({"path": str(f), "size": f.stat().st_size})
                    n += 1
        except (OSError, ValueError) as exc:
            return _jerr(f"搜索失败: {exc}")
        out: dict[str, Any] = {"pattern": pattern, "root": str(target), "files": hits}
        if truncated:
            out["note"] = f"截断：仅显示前 {cap} 个文件"
        return json.dumps(out, ensure_ascii=False)

    def _grep_files_core(self, pattern: str, root: str) -> str:  # noqa: C901  多形态入参校验+遍历防护分支，拆分归本模块重构单
        time.sleep(self._caps.get("delay_s") or 0.0)
        target, err = self._authorized_path(root)
        if err:
            return err
        try:
            rx = re.compile(pattern, re.IGNORECASE)
        except re.error as exc:
            return _jerr(f"无效正则: {exc}")
        cap_m = int(self._caps["grep_max_matches"])
        cap_f = int(self._caps["grep_max_files_scanned"])
        matches: list[dict[str, Any]] = []
        scanned, trunc_m, trunc_f = 0, False, False
        for dirpath, _dirnames, filenames in os.walk(target):
            if trunc_m and trunc_f:
                break
            for fn in filenames:
                if trunc_m or trunc_f:
                    break
                fp = Path(dirpath) / fn
                try:
                    st = fp.stat()
                except OSError:
                    continue
                scanned += 1
                if scanned > cap_f:
                    trunc_f = True
                    break
                if st.st_size > _GREP_MAX_FILE_BYTES:
                    continue
                try:
                    with open(fp, "r", encoding="utf-8", errors="replace") as fh:
                        for ln, line in enumerate(fh, 1):
                            if rx.search(line):
                                matches.append(
                                    {"path": str(fp), "line": ln, "text": line.strip()[:300]}
                                )
                                if len(matches) >= cap_m:
                                    trunc_m = True
                                    break
                except OSError:
                    continue
        out: dict[str, Any] = {
            "pattern": pattern, "root": str(target),
            "files_scanned": scanned, "matches": matches,
        }
        notes: list[str] = []
        if trunc_m:
            notes.append(f"仅显示前 {cap_m} 条命中")
        if trunc_f:
            notes.append(f"仅扫描前 {cap_f} 个文件")
        if notes:
            out["note"] = "截断：" + "；".join(notes)
        return json.dumps(out, ensure_ascii=False)

    def _peek_file_core(self, path: str, max_chars: int | None) -> str:
        time.sleep(self._caps.get("delay_s") or 0.0)
        target, err = self._authorized_path(path)
        if err:
            return err
        if not target.is_file():
            return _jerr(f"文件不存在: {path}")
        cap = int(self._caps["read_max_chars"])
        limit = min(int(max_chars), cap) if max_chars else cap
        try:
            with target.open("rb") as fh:
                raw = fh.read(limit + 1)
        except OSError as exc:
            return _jerr(f"无法读取文件: {exc}")
        if b"\x00" in raw[:8192]:
            return _jerr(f"二进制文件（不读取）: {path}")
        truncated = len(raw) > limit
        text = raw[:limit].decode("utf-8", errors="replace")
        return json.dumps(
            {"path": str(target), "chars": len(text), "truncated": truncated, "text": text},
            ensure_ascii=False,
        )

    # ---------- 工具工厂（接 DeepAgents 主代理） ----------

    def _build_tools(self) -> list:  # noqa: C901  工具工厂聚合体（十件+可选追加），拆分归各重构单
        """十件工具：任务六件 + 只读发现四件；按接线可选追加 save_memory /
        factory_intake / factory_issue_status；全部返回 JSON 字符串，
        永不向 LLM 抛异常。"""

        @tool
        async def submit_task(
            instruction: str,
            engine: str | None = None,
            workspace: str | None = None,
            writes_authorized: bool = False,
            agent_id: str | None = None,
        ) -> str:
            """创建一次性后台任务并立即返回（不等待完成）。
            instruction：任务指令（自然语言）。engine："jarvis"（缺省）或 "codex"（仅当用户明说用 Codex）。
            workspace：任务工作目录（必须是已存在的目录；省略则自动建隔离目录）。
            writes_authorized：任务是否被授权写文件（默认 False，保守）。
            agent_id：可选；显式指定 agent（服务端统一校验；省略时按 engine 路由）。
            """
            return await self._submit(instruction, engine, workspace, writes_authorized, session=False, agent_id=agent_id)

        @tool
        async def start_agent_session(
            instruction: str,
            engine: str | None = None,
            workspace: str | None = None,
            writes_authorized: bool = False,
            agent_id: str | None = None,
        ) -> str:
            """开启一个长期 Agent 会话（绑定引擎 + 工作目录；后续追问复用同一 Thread）。
            当用户希望就某事持续追问引擎时使用；之后用 followup_task(task_id) 在同 Thread 内追问。
            参数与 submit_task 相同。
            """
            return await self._submit(instruction, engine, workspace, writes_authorized, session=True, agent_id=agent_id)

        @tool
        async def list_tasks(status: str | None = None, limit: int | None = None) -> str:
            """列出后台任务及状态（queued/running/completed/failed/...）。
            status：可选过滤；limit：最多条数（服务端有上限）。"""
            cap = int(self._caps["list_tasks_max"])
            n = cap
            if limit:
                try:
                    n = min(int(limit), cap)
                except (TypeError, ValueError):
                    n = cap
            rows = await self._tm.list_tasks()
            if status:
                rows = [r for r in rows if r["status"] == status]
            compact = [
                {"task_id": r["task_id"], "status": r["status"], "engine": r["engine"],
                 "instruction": r["instruction"][:80], "updated_at": r["updated_at"]}
                for r in rows[:n]
            ]
            return json.dumps(
                {"tasks": compact, "shown": len(compact), "total": len(rows)},
                ensure_ascii=False,
            )

        @tool
        async def get_task(task_id: str) -> str:
            """查看单个任务详情：状态、结果、错误、runs 历史、通知（含待审批与副作用台账）。"""
            t = await self._tm.get_task(task_id)
            if t is None:
                return _jerr(f"任务不存在: {task_id}")
            t["runs"] = await self._tm.get_runs(task_id)
            t["notifications"] = await self._tm.get_notifications(task_id)
            return json.dumps(t, ensure_ascii=False, default=str)

        @tool
        async def followup_task(task_id: str, instruction: str) -> str:
            """对原任务追问（任务须已终态）：复用同一 Thread 与上下文，不混其他任务。
            若任务仍在进行中会返回错误；先 get_task 查看状态。"""
            try:
                t = await self._tm.followup_task(task_id, instruction)
            except KeyError:
                return _jerr(f"任务不存在: {task_id}")
            except InvalidTransition as exc:
                return _jerr(str(exc))
            return json.dumps(
                {"task_id": t["task_id"], "status": t["status"],
                 "engine_thread_id": t.get("engine_thread_id"),
                 "hint": "追问已入队；将复用原任务 Thread（不混其他上下文）"},
                ensure_ascii=False,
            )

        @tool
        async def cancel_task(task_id: str) -> str:
            """取消整个任务（在飞/排队 Run 停下，返回结局台账）；终态任务不可取消。"""
            try:
                ledger = await self._dispatcher.cancel_task(task_id)
            except KeyError:
                return _jerr(f"任务不存在: {task_id}")
            except InvalidTransition as exc:
                return _jerr(str(exc))
            return json.dumps(
                {"task_id": task_id, "status": "cancelled", "ledger": ledger},
                ensure_ascii=False, default=str,
            )

        @tool
        async def list_dir(path: str = ".") -> str:
            """列出目录直接子项（仅限授权目录内；只读；条目数有上限）。"""
            return await self._with_timeout(self._list_dir_core, path)

        @tool
        async def find_files(pattern: str, root: str = ".") -> str:
            """在授权目录内按 glob 递归查找文件（如 "*.md"；用 "**" 跨级）。结果有上限。"""
            return await self._with_timeout(self._find_files_core, pattern, root)

        @tool
        async def grep_files(pattern: str, root: str = ".") -> str:
            """在授权目录内按正则（忽略大小写）搜文本文件内容；跳过 >1MB 文件。命中与扫描文件数均有上限。"""
            return await self._with_timeout(self._grep_files_core, pattern, root)

        @tool
        async def peek_file(path: str, max_chars: int | None = None) -> str:
            """读取授权目录内文本文件（只读；按上限截断；二进制不读）。"""
            return await self._with_timeout(self._peek_file_core, path, max_chars)

        tools = [
            submit_task, start_agent_session, list_tasks, get_task,
            followup_task, cancel_task, list_dir, find_files, grep_files, peek_file,
        ]
        if self._memory is not None:
            @tool
            async def save_memory(content: str) -> str:
                """把重要且长期有效的结论存入跨对话共享记忆（多对话共享、跨重启持久）。
                content：一两句话的结论（勿存敏感信息，如密钥与口令）。"""
                try:
                    out = self._memory.add(content)
                    return json.dumps(
                        {"saved": not out["deduped"] and out["ok"],
                         "note": "相同内容已存在" if out["deduped"] else ("已保存" if out["ok"] else "内容为空，未保存")},
                        ensure_ascii=False,
                    )
                except Exception as exc:  # noqa: BLE001  工具永不向 LLM 抛异常
                    return _jerr(f"记忆保存失败: {exc}")

            tools.append(save_memory)
        if self._factory_intake is not None:
            @tool
            async def factory_intake(repo_id: str, description: str) -> str:
                """对已登记仓库提交开发任务（软件工厂 intake，异步）。
                repo_id：已登记仓库 id；description：自然语言需求或 bug 描述。"""
                try:
                    out = await self._factory_intake.submit(
                        repo_id, description,
                        conversation_id=_intake_conversation.get())
                    return json.dumps(out, ensure_ascii=False)
                except Exception as exc:  # noqa: BLE001  工具永不向 LLM 抛异常
                    return _jerr(f"工厂任务提交失败: {exc}")

            tools.append(factory_intake)
        if self._factory_status is not None:
            @tool
            async def factory_issue_status(
                    issue_id: str | None = None,
                    repo_id: str | None = None,
                    gh_issue_number: int | None = None,
                    state: str | None = None,
                    limit: int | None = None) -> str:
                """查询工厂 issue 的阻塞/恢复状态（只读；脱敏视图，不含错误原文）。
                issue_id：精确查询单个 issue（优先）；否则用 repo_id /
                gh_issue_number / state 过滤（state 如 "BLOCKED" 只看被阻塞的）。
                BLOCKED 排前；limit：最多返回几个 issue（服务端有上限）。
                每个 issue 返回：主态、恢复子态、尝试预算与尝试历史
                （根因枚举词/验证结论）、建议动作 suggested_action、
                关联 issue（上游依赖）/run/事件。"""
                try:
                    out = await self._factory_status.issue_status(
                        issue_id=issue_id, repo_id=repo_id,
                        gh_issue_number=gh_issue_number, state=state,
                        limit=limit)
                    return json.dumps(out, ensure_ascii=False, default=str)
                except Exception as exc:  # noqa: BLE001  工具永不向 LLM 抛异常
                    return _jerr(f"工厂 issue 状态查询失败: {exc}")

            tools.append(factory_issue_status)
        return tools
