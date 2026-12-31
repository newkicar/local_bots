"""外部代理受鉴权上报（#170）：OpenCode/Qwen 等外部会话进入同一监控台。

外部代理经 ``POST /api/factory/external-agents/report`` 主动上报（复用既有
Bearer 鉴权，不新增免鉴权入口）。本模块是上报写路径的唯一入口：严格字段
校验 → FactoryStore.external_agent_sessions 台账 UPSERT（幂等键
session_id，同会话重复上报只保留一行）。

红线（Issue #170「不要做」）：

- 上报只写外部会话自身状态：不推进工厂 Issue 状态机、不触发合并/审批/
  命令执行（dashboard 只读消费；回归测试钉住工厂台账零变化）；
- 不做进程扫描、不读外部代理私有数据库、不抓会话全文——只接收代理
  自愿上报的短动作文本；
- token 只经 Authorization 头传输，不落 URL/日志/文档示例；响应只回
  session_id/status/last_heartbeat_at/expires_at，不回显敏感输入。

时间纪律：last_heartbeat_at 一律取服务端时间（权威值），不信任客户端时钟；
started_at 为客户端自报的会话开始时间（仅校验 ISO-8601 可解析，原样留存，
dashboard 据此算运行时长）。

dashboard 语义（#170 决策，测试钉住）：

- 外部行合并进 snapshot agents 同屏显示，source = 上报来源原值
  （opencode/codex/manual，≠ factory——前端 #168 fdash-src 徽章如实渲染）；
- 关注原因词表复用 #169 的 stalled/failed，不新增词：外部
  last_heartbeat_at 为服务端时间恒在 → no_heartbeat 不可达；仅 running
  会话判停跳（waiting/blocked 是代理自报的安静状态，不算需要关注）；
- 外部会话无对话归属：只出现在全量视图，conversation 圈定视图不混入。
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

#: 受控来源词表（main.py 请求模型经动态 Literal 同源引用，防手抄漂移）。
EXTERNAL_AGENT_SOURCES: tuple[str, ...] = ("opencode", "codex", "manual")

#: 受控状态词表（运行/等待/阻塞/三终态；终态后保留可配置时长再过期清理）。
EXTERNAL_AGENT_STATUSES: tuple[str, ...] = (
    "running", "waiting", "blocked", "completed", "failed", "cancelled",
)

#: 终态集（finished_at/expires_at 起算点；过期后读时惰性清理）。
EXTERNAL_AGENT_TERMINAL_STATES: frozenset[str] = frozenset(
    {"completed", "failed", "cancelled"})

#: 非终态集（运行/等待/阻塞；仅 running 判心跳停跳，见模块 docstring）。
EXTERNAL_AGENT_ACTIVE_STATES: frozenset[str] = frozenset(
    {"running", "waiting", "blocked"})

# 字段长度上限（超长拒绝；短动作/短名称纪律——不报 prompt/密钥/完整工具参数）
EXTERNAL_AGENT_SESSION_ID_MAX = 128   # 幂等键（稳定会话 ID）
EXTERNAL_AGENT_TEXT_MAX = 120         # name / role / current_action
EXTERNAL_AGENT_REPO_ID_MAX = 256      # repo_id（owner/repo 全名量级）

#: 终态会话默认保留时长（分钟；Settings 可配，过期后不再出现在全量视图）。
EXTERNAL_AGENT_DEFAULT_RETENTION_MIN: float = 1440.0

#: 状态 → 中文标签（dashboard 外部行 status_label；表外回退原值）。
EXTERNAL_AGENT_STATUS_LABELS: dict[str, str] = {
    "running": "运行中",
    "waiting": "等待中",
    "blocked": "已阻塞",
    "completed": "已完成",
    "failed": "失败",
    "cancelled": "已取消",
}

#: 上报体允许字段全集（未知字段一律拒绝——token 塞 body 等形态同拒）。
EXTERNAL_AGENT_REPORT_FIELDS: frozenset[str] = frozenset({
    "session_id", "source", "status", "name", "role", "repo_id",
    "issue_number", "pr_number", "current_action", "started_at",
})


class ExternalAgentReportError(ValueError):
    """上报字段校验失败（调用方缺陷；HTTP 层经 pydantic 先行拦截，
    本异常是服务层的纵深防御，任何调用方都不得绕过校验落库）。"""


def external_status_label(status: str | None) -> str:
    """外部会话状态 → 中文标签；未知态回退原值，缺失回退「未知」。"""
    if status is None:
        return "未知"
    return EXTERNAL_AGENT_STATUS_LABELS.get(status, status)


def _parse_iso(text: str) -> datetime | None:
    """解析 ISO-8601（尾 Z 视为 UTC；naive 接受，呈现层按 UTC 解读）。"""
    try:
        parsed = datetime.fromisoformat(text[:-1] + "+00:00"
                                    if text.endswith("Z") else text)
    except ValueError:
        return None
    return parsed


class ExternalAgentService:
    """外部代理上报写路径（#170）：校验 → 台账 UPSERT → 最小响应。

    只依赖 store 的 upsert_external_agent_session（鸭子类型，测试可注入
    替身）；不触工厂状态机/调度器/合并链——外部上报对工厂执行面零影响。
    """

    def __init__(self, store: Any, *,
                 retention_min: float =
                 EXTERNAL_AGENT_DEFAULT_RETENTION_MIN,
                 clock: Callable[[], datetime] | None = None) -> None:
        self._store = store
        self._retention_min = float(retention_min)
        # clock 注入仅供测试确定化心跳时序（TaskManager 同范式）；
        # 生产路径恒服务端当前 UTC 时间（权威值，不信任客户端时钟）。
        self._clock = clock

    async def report(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """处理一次外部上报；返回 {session_id, status, last_heartbeat_at,
        expires_at}（不回显敏感输入）。校验失败抛
        ExternalAgentReportError，且不落库（UPSERT 在校验之后）。"""
        fields = self._validate(payload)
        now = self._clock() if self._clock is not None else datetime.now(UTC)
        row = await self._store.upsert_external_agent_session(
            now=now, retention_min=self._retention_min, **fields)
        return {
            "session_id": row["session_id"],
            "status": row["status"],
            "last_heartbeat_at": row["last_heartbeat_at"],
            "expires_at": row["expires_at"],
        }

    # ---------- 严格校验（类型/枚举/长度；纵深防御） ----------
    def _validate(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, Mapping):
            raise ExternalAgentReportError("payload 须为映射")
        unknown = set(payload) - EXTERNAL_AGENT_REPORT_FIELDS
        if unknown:
            raise ExternalAgentReportError(
                "未知字段（不接受 body 传 token 等）: "
                + ",".join(sorted(str(k) for k in unknown)))
        session_id = self._require_text(
            payload.get("session_id"), "session_id",
            EXTERNAL_AGENT_SESSION_ID_MAX, blank=False)
        source = payload.get("source")
        if source not in EXTERNAL_AGENT_SOURCES:
            raise ExternalAgentReportError(
                f"source 须为 {'|'.join(EXTERNAL_AGENT_SOURCES)} 之一")
        status = payload.get("status")
        if status not in EXTERNAL_AGENT_STATUSES:
            raise ExternalAgentReportError(
                f"status 须为 {'|'.join(EXTERNAL_AGENT_STATUSES)} 之一")
        out: dict[str, Any] = {
            "session_id": session_id,
            "source": source,
            "status": status,
            "name": self._optional_text(payload.get("name"), "name",
                                        EXTERNAL_AGENT_TEXT_MAX),
            "role": self._optional_text(payload.get("role"), "role",
                                        EXTERNAL_AGENT_TEXT_MAX),
            "repo_id": self._optional_text(payload.get("repo_id"), "repo_id",
                                           EXTERNAL_AGENT_REPO_ID_MAX),
            "issue_number": self._optional_number(
                payload.get("issue_number"), "issue_number"),
            "pr_number": self._optional_number(
                payload.get("pr_number"), "pr_number"),
            "current_action": self._optional_text(
                payload.get("current_action"), "current_action",
                EXTERNAL_AGENT_TEXT_MAX),
            "started_at": self._optional_started_at(
                payload.get("started_at")),
        }
        return out

    @staticmethod
    def _require_text(value: Any, field: str, limit: int, *,
                      blank: bool) -> str:
        """必填短文本：str 类型严格（bool/int 拒收）、非空（可配 blank）、
        不超上限。"""
        if not isinstance(value, str):
            raise ExternalAgentReportError(f"{field} 须为字符串")
        if not blank and not value.strip():
            raise ExternalAgentReportError(f"{field} 不得为空")
        if len(value) > limit:
            raise ExternalAgentReportError(f"{field} 超长（上限 {limit}）")
        return value

    @classmethod
    def _optional_text(cls, value: Any, field: str, limit: int) -> str | None:
        if value is None:
            return None
        return cls._require_text(value, field, limit, blank=True)

    @staticmethod
    def _optional_number(value: Any, field: str) -> int | None:
        """可选正整数：type is int 严格判定（bool 是 int 子类 → 显式拒收；
        字符串/浮点一律拒绝，不 coercion）。"""
        if value is None:
            return None
        if type(value) is not int or value <= 0:
            raise ExternalAgentReportError(f"{field} 须为正整数")
        return value

    @staticmethod
    def _optional_started_at(value: Any) -> str | None:
        """可选会话开始时间：字符串且 ISO-8601 可解析（原样留存，
        服务端不以客户端时钟改判心跳）。"""
        if value is None:
            return None
        if not isinstance(value, str) or _parse_iso(value) is None:
            raise ExternalAgentReportError(
                "started_at 须为可解析的 ISO-8601 时间字符串")
        return value
