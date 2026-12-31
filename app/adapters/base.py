"""引擎适配器接口（EngineAdapter 抽象 + 执行钩子 + 异常类型 + 政策单点）。

纪律（AGENTS.md）：
- Dispatcher 只依赖本文件的抽象；具体引擎在 codex.py / jarvis.py；
- jarvis.py 只允许 import Jarvis 公开工厂，codex.py 只起 CLI 子进程；
- 引擎永不 os.chdir；工作目录一律显式参数（task["workspace"]）。

政策单点（#80）：跨引擎共享的纯函数落本文件（既有接缝）——_check_profile
（显式非默认 profile → 显式 EngineError）、writes_authorized（写授权规则）、
with_resume_note（resume 备注组装）与 SpawnFn 类型别名；条件/类型在此单点，
引擎专属文案与命令拼装留各 adapter（前后对照见 #80 PR 正文）。
"""
from __future__ import annotations

import abc
import logging
import os
from collections.abc import Awaitable, Callable
from typing import Any, Literal, TypedDict

logger = logging.getLogger(__name__)

#: 心跳 label 诚实文案单点（#169）：纯 heartbeat 只能证明进程还活着，
#: 绝不伪造动作——Dispatcher 心跳任务与 RunHooks.heartbeat 缺省共用本文案。
HEARTBEAT_LABEL = "运行中（无动作细节）"

# 鸭子类型 spawn：spawn(cmd: list[str], cwd: str, env: dict[str, str] | None) -> async proc
# （proc：stdout.read(n) 分块读（自组行缓冲，行长限制免疫） / stderr.read() /
#  stdin.write()+drain()+close() / wait() / kill() / pid）
# 单一定义（#80 自 _runtime.py 迁入）；三 CLI adapter 引本定义，_runtime 不再持有。
SpawnFn = Callable[[list[str], str, dict[str, str] | None], Awaitable[Any]]


class EngineError(Exception):
    """引擎自身故障（CLI 缺席、非零退出、内部错误等）；Run 落 failed，不影响其他 Run。"""


class RunSuspended(Exception):
    """Run 挂起等待审批（Blacklist 命中 / 重启核对无法确认副作用）。

    - pending_op：被挂起的具体操作（kind/path/detail），写 runs.pending_op；
    - approved_paths：已批准的路径（批准恢复后放行，不再二次挂起）；
    - wait_reason：挂起来源（blacklist / restart_reconciliation / ...）。
    """

    def __init__(self, pending_op: dict[str, Any] | None, wait_reason: str,
                 approved_paths: list[str] | None = None) -> None:
        self.pending_op = pending_op
        self.wait_reason = wait_reason
        self.approved_paths = list(approved_paths or [])
        super().__init__(f"run suspended: {wait_reason} {pending_op}")


# ---------- 政策单点（#80）：跨引擎共享纯函数 ----------
# 「条件 / 异常类型」在此单点；引擎专属拒绝文案与命令拼装留各 adapter
# （四引擎文案差异是刻意的——各引擎契约/能力面不同，见 #80 PR 对照表）。


def _check_profile(task: dict[str, Any], *, rejection: str) -> None:
    """显式请求非默认 profile → 显式 EngineError，绝不静默回退 default（政策单点）。

    条件（engine_profile_id 非空且 != "default"）与异常类型（EngineError）只此一处；
    rejection 为引擎专属拒绝文案模板，{pid!r} 占位 profile id（repr 后插入，
    与四 adapter 原 f-string 文案字节级一致）。
    """
    pid = task.get("engine_profile_id")
    if pid and pid != "default":
        raise EngineError(rejection.format(pid=pid))


def writes_authorized(task: dict[str, Any], run: dict[str, Any]) -> bool:
    """写授权规则单点（#80）：任务显式写授权，或已批准的挂起操作。

    三 CLI adapter 原三份复制（codex._sandbox / cline._auto_approve /
    opencode._writes_allowed）语义归一：task.writes_authorized 为真，或
    run.decision == "approved" 且有待恢复操作/已批准路径任一（真值检查）。
    真值门含 #84（#113）扁平列语义：pending_op or approved_paths「有任一
    字段即真」（信封压平前信封 dict 恒真，压平后保持同意图；op=None 且
    paths=[] 的形态更保守=只读，与 #84 票面一致）。
    引擎命令映射留各自 adapter（codex -s workspace-write /
    cline --auto-approve true / opencode --auto），规则本体只此一处。
    """
    return (
        bool(task.get("writes_authorized"))
        or (run.get("decision") == "approved"
            and bool(run.get("pending_op") or run.get("approved_paths")))
    )


def with_resume_note(instruction: str, resume_note: str | None) -> str:
    """instruction + resume_note 合并 → CLI prompt（resume 备注组装单一 owner）。

    resume_note 非空时以「[恢复备注]」前缀换行追加；instruction 为空则只带备注
    （三 CLI adapter 原样复制的组装形态）。引擎专属校验（如 cline 非空/含空白）
    留在各自 adapter；jarvis 的备注注入形态不同且属 HITL 执行路径（#80 不动）。
    """
    if not resume_note:
        return instruction
    return (f"{instruction}\n[恢复备注] {resume_note}" if instruction
            else f"[恢复备注] {resume_note}")


def activity_relative_path(path: str | None,
                           workspace: str | None) -> str | None:
    """活动上报路径清洗（#169）：活动表只留必要相对路径，绝不存完整绝对路径。

    workspace 下路径 → 相对路径（统一 / 分隔）；workspace 外或不可相对化
    （跨盘等 ValueError）→ 只留文件名（不泄露目录结构）；空/非法 → None。
    relpath/basename 是纯字符串计算（pathlib 无 relpath 对位），非文件 IO。
    """
    p = (path or "").strip()
    if not p:
        return None
    ws = (workspace or "").strip()
    if ws:
        try:
            rel = os.path.relpath(p, ws)
        except ValueError:  # 跨盘符等不可相对化 → 落文件名兜底
            rel = ""
        if rel and not rel.startswith("..") and not os.path.isabs(rel):
            return rel.replace(os.sep, "/")
    return os.path.basename(p) or None


class RunHooks:
    """Dispatcher 注入适配器的单次 Run 回调（副作用台账 / 审批钩子 / Thread 绑定 /
    活动上报）。"""

    def __init__(self, task: dict[str, Any], run: dict[str, Any], dispatcher: Any) -> None:
        self.task = task
        self.run = run
        self._dispatcher = dispatcher
        #: 活动上报失败计数（#169：钩子失败不拖垮任务，但留可诊断计数，不静默）
        self.failures = 0

    async def thread_bound(self, thread_id: str) -> None:
        """引擎建立 Thread 后立即上报（Dispatcher 立刻写库，不等任务结束——票 01 验收项）。"""
        await self._dispatcher.thread_bound(self.task["task_id"], thread_id)

    async def side_effect(self, kind: str, detail: str, path: str | None = None) -> None:
        """副作用台账（追加式，从不静默回滚）：写了什么文件、跑了什么命令/应用。"""
        await self._dispatcher.record_side_effect(self.run["run_id"], kind, detail, path)

    async def activity(self, kind: str, label: str,
                       detail: str | None = None) -> None:
        """上报一条活动（#169）：kind 受控枚举见 TaskManager.ACTIVITY_KINDS。

        失败不得拖垮任务执行：异常只记日志 + 计数（self.failures），绝不外抛、
        不重试（不许无限重试写库）。dispatcher 侧 record_activity 自带 fail-soft
        层，本层再兜一层（含测试替身 dispatcher 缺方法的情形）。
        """
        try:
            await self._dispatcher.record_activity(
                self.task["task_id"], self.run["run_id"], kind, label, detail)
        except Exception as exc:  # noqa: BLE001
            self.failures += 1
            logger.warning("活动上报失败（kind=%s run=%s，计数不外抛）：%s",
                           kind, self.run.get("run_id"), exc)

    async def heartbeat(self, label: str | None = None) -> None:
        """心跳便捷上报：label 缺省为诚实文案 HEARTBEAT_LABEL（#169 纪律：
        纯 heartbeat 只证明进程存活，禁止伪造「正在思考/正在改文件」类动作）。"""
        await self.activity("heartbeat", label or HEARTBEAT_LABEL)


#: profile 启动方式（#94 契约词表）：direct = 可按具名 profile 顶层直接启动；
#: delegated_only = 仅能会话内经 agent 委派调用（顶层直接启动必须显式拒绝）。
ProfileLaunchMode = Literal["direct", "delegated_only"]


class EngineCapabilities(TypedDict, total=False):
    """capabilities() 类型契约（#94 卫生批）：键全部可选，读取方必须
    .get(key, 保守缺省)——未声明 = 保守为假/拒绝（如工厂重试链 can_resume
    按 .get("thread_resume", False) 判定，未声明回退新建任务，绝不盲目 resume）。

    值类型诚实、不得混装：
    - agent_discovery：bool，是否提供 user 级 agent/profile 发现来源；
    - direct_profile_invocation：bool（具名 profile 能否全部直接启动）或
      "default_only"（仅 default profile 可顶层启动，其余见 invocation_modes）；
    - thread_resume：bool，能否在既有 engine_thread_id 上续行；
    - invocation_modes：profile id → ProfileLaunchMode 启动方式；
    - non_default_profile_policy：非默认 profile 政策（当前唯一合法值
      "explicit_failure"：显式 EngineError，绝不静默回退 default）；
    - action_reporting：bool，是否有真实事件源上报工具/文件/测试动作（#169）；
      False/未声明 = 不支持动作上报，dashboard 显示「暂无动作上报」，
      绝不以定时器伪造动作。
    """

    agent_discovery: bool
    direct_profile_invocation: bool | Literal["default_only"]
    thread_resume: bool
    invocation_modes: dict[str, ProfileLaunchMode]
    non_default_profile_policy: Literal["explicit_failure"]
    action_reporting: bool


class EngineAdapter(abc.ABC):
    """引擎唯一接口。task/run 为 TaskManager 返回的 dict（snake_case）。"""

    name: str = "abstract"

    @abc.abstractmethod
    async def ensure_thread(self, task: dict[str, Any], run: dict[str, Any],
                            hooks: RunHooks) -> str | None:
        """返回确定的 thread id；若 Thread 由引擎在执行时才产生（如 Codex 生成
        session id），返回 None，执行中经 hooks.thread_bound(...) 上报。"""

    @abc.abstractmethod
    async def execute(self, task: dict[str, Any], run: dict[str, Any], thread: str | None,
                      hooks: RunHooks, *, resume_note: str | None = None) -> str:
        """执行本次 Run（首次执行或带 resume_note 的恢复执行），返回结果文本。
        必须尊重 asyncio.CancelledError（取消/关停时终止底层进程）。"""

    # 重启核对默认判词（safe=False 语义单点；引擎以类属性钩子给出更具体诊断，#80）
    reconcile_unsafe_detail: str = "adapter 未实现 reconcile"

    async def reconcile_running(self, task: dict[str, Any], run: dict[str, Any],
                                thread: str | None) -> dict[str, Any]:
        """重启核对（票 04）：判断被中断的 Run 可否安全恢复。
        返回 {"safe": bool, "result": str|None（已知最终结果）, "detail": str}。
        默认无法确认 → 不安全（转 waiting-approval 请用户核实，绝不盲目重试）；
        判词经 reconcile_unsafe_detail 钩子定制（#80：safe=False 语义单点）。"""
        return {"safe": False, "result": None, "detail": self.reconcile_unsafe_detail}

    def capabilities(self) -> EngineCapabilities:
        """引擎能力面（票 09）：子类如实声明自身能力；基类安全默认全为 False。

        返回类型契约 = EngineCapabilities（#94）：键集与值类型单点定义，
        子类不得超出契约键集混装类型；读取方按 .get(key, 保守缺省) 判定。

        - agent_discovery：是否提供 user 级 agent/profile 发现来源（discover_agents）；
        - direct_profile_invocation：能否按 engine_profile_id 直接以具名 profile
          启动引擎执行；
        - thread_resume（#50）：能否在既有 engine_thread_id 上继续执行
          （resume/followup 复用同一会话/线程）。基类不声明该键 = 保守缺省：
          读取方按 .get("thread_resume", False) 判定（如工厂重试链的 can_resume），
          未声明时回退新建任务，绝不盲目 resume。
        路由/调用方依此能力面判断显式 profile/agent 请求能否在本引擎执行；
        无法执行的非默认 profile 必须显式失败（EngineError），绝不静默回退 default。
        FakeEngine 等无 profile API 的引擎继承基类默认即可，无需改动。
        """
        return {"agent_discovery": False, "direct_profile_invocation": False,
                "action_reporting": False}

    async def discover_agents(self, scope: str = "user") -> list[dict[str, Any]]:
        """可选（票 03 发现框架）：枚举本引擎可暴露的 agent/profile 元数据描述符。

        基类安全默认 []（FakeEngine 及无 profile API 的引擎保持默认，
        tests/fakes.py 不动）；discovery provider 可调用本方法，或直接读
        引擎自己的来源（如票 04 codex 读 $CODEX_HOME/agents）。"""
        return []

