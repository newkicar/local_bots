"""状态词表清单（#92）：后端拥有的分类表唯一发布点——前端只渲染，不再手工镜像。

发布面 = GET /api/vocabulary（挂既有 Bearer 鉴权，只读）：

- ``task_terminal_states``：任务终态集（task_manager.TASK_TERMINAL_STATES 同源）；
- ``task_display``：展示策略分组（settled / active）。settled = 终态 + completed：
  completed 为瞬态（→reported/追问 queued），结果面板按已了结项显示，保证
  「查看结果」定位必达——这是展示策略而非状态机语义，故终态集与展示分组
  分开发布（#92）；
- ``factory_stoppable_states``：可被「停止工厂跟进」暂停的 issue 状态 =
  _ISSUE_TRANSITIONS 迁出集合含 PAUSED 的状态（与 repo_config 的可暂停判定
  同源；迁移表变化自动同步，不再靠前端注释人肉对齐）；
- ``wait_reason_labels``：等待原因码 → 中文标签。新增挂起来源（RunSuspended
  生产者）在此登记，端点即自动发布、前端自动有标签，不再渲染「来源：未知」；
- ``recovery_labels``：恢复呈现枚举词 → 中文标签（outcome / action，
  对应 recovery_view 输出的枚举词；呈现层只输出规则表枚举词，见脱敏纪律 §6）；
- ``agent_status_labels``：Agent 目录状态码 → 中文标签（#112）。状态集单一
  来源 = app/agents/catalog.py 的 AGENT_STATUSES（catalog 只读引用，本模块
  只登记文案）；键集一致性由测试锁定——新增状态未登记标签 → 红。前端
  agentStatusLabel() 经清单字段消费（#93 机制，后端发布即自动生效）。

纪律：issue/task 状态标签复用 factory.dashboard 的服务端表，本模块不重抄
（重抄 = 把镜像从 JS 搬到 Python，#92 反对的就是这个）。
"""
from __future__ import annotations

from typing import Any

# _ISSUE_TRANSITIONS 为私有迁移表，跨模块只读引用沿用 repo_config.py 既有先例
# （可暂停判定与 repo_config._pausable 同源：迁出集合含 PAUSED）
from app.factory.store import _ISSUE_TRANSITIONS
from app.task_manager import TASK_ACTIVE_STATES, TASK_TERMINAL_STATES

# 等待原因码 → 中文标签（RunSuspended.wait_reason 已知生产者登记处；
# 生产者：permissions.coarse_task_policy / reconcile / adapters.jarvis）。
# 新码在此登记 → /api/vocabulary 自动发布 → 前端自动有标签（#92 验收项）。
WAIT_REASON_LABELS: dict[str, str] = {
    "blacklist": "黑名单拦截",
    "restart_reconciliation": "重启核对",
    "jarvis_interrupt": "Jarvis HITL 审批点",
}

# 可被「停止工厂跟进」暂停的 issue 状态（随迁移表自动同步）
FACTORY_STOPPABLE_STATES: frozenset[str] = frozenset(
    state for state, targets in _ISSUE_TRANSITIONS.items()
    if "PAUSED" in targets
)

# 恢复呈现枚举词 → 中文标签（键对齐 recovery_view 输出：
# attempt.outcome 与 _suggested_action 的枚举词）
_RECOVERY_OUTCOME_LABELS: dict[str, str] = {
    "in-flight": "进行中",
    "released": "已放行",
    "escalated": "已升级人工",
}
_RECOVERY_ACTION_LABELS: dict[str, str] = {
    "none": "无需动作",
    "machine-working": "机器恢复中，等待",
    "human-intervention": "需人工处置",
}

# Agent 目录状态 → 中文标签（#112 登记处；文案 = issue #112 建议值）。
# 状态集单一来源 = app/agents/catalog.py AGENT_STATUSES（本模块不重抄状态集）；
# 键集一致性由测试锁定：新增状态未登记标签 → 红（防手抄漂移）。
# 消费方：web/app.js agentStatusLabel() ← 清单字段 agent_status_labels（#93）。
AGENT_STATUS_LABELS: dict[str, str] = {
    "discovered": "已发现",
    "pending_review": "待审批",
    "available": "可用",
    "disabled": "已停用",
    "stale": "已过期",
    "unavailable": "不可用",
    "rejected": "已拒绝",
}

# completed 为瞬态（→reported/追问 queued）：不进状态机终态集，
# 但结果面板按已了结项显示（展示策略，#92）
_DISPLAY_SETTLED_EXTRA = ("completed",)


def vocabulary_manifest() -> dict[str, Any]:
    """状态词表清单全量（纯函数、只读；每次调用现读，登记即时生效）。"""
    return {
        "task_terminal_states": sorted(TASK_TERMINAL_STATES),
        "task_display": {
            "settled": sorted(TASK_TERMINAL_STATES | set(_DISPLAY_SETTLED_EXTRA)),
            "active": sorted(TASK_ACTIVE_STATES),
        },
        "factory_stoppable_states": sorted(FACTORY_STOPPABLE_STATES),
        "wait_reason_labels": dict(WAIT_REASON_LABELS),
        "recovery_labels": {
            "outcome": dict(_RECOVERY_OUTCOME_LABELS),
            "action": dict(_RECOVERY_ACTION_LABELS),
        },
        "agent_status_labels": dict(AGENT_STATUS_LABELS),
    }
