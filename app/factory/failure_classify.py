"""#19 失败三分类（瞬时/致命/未知）与 run 级有界重试规则。

分类规则集中在单一函数/表（可单测），不散落 try-catch：
- 瞬时 transient（断流 / 网关抖动 / 可选 MCP 失败 / 临时性）→ run 级有界重试
  （默认上限 3，backoff 30s/2m/10m 可配置），优先同线程 resume（#18 快照兜底）；
  瞬时重试不消耗 issue 级 BLOCKED，耗尽降级 BLOCKED（原因标 retry-exhausted）。
- 致命 fatal（工具 schema / apply_patch fatal / CI 硬失败 / 合并冲突）→ 直接
  BLOCKED，事件写明原因。
- 孤儿 orphan 是「状态」类（重启丢失执行中 run），不是文本类：由
  restart-reconcile 通道（reconcile_on_restart）识别，class=orphan 标记入
  task_retry 事件；孤儿的前置失败文本若为 fatal，核对时直接 BLOCKED。

文本分类 fail-closed：致命模式先判（与瞬时模式重叠时致命胜），其次瞬时，
否则 unknown（None/空文本归 unknown，是否重试由调用方通道决定）。
"""
from __future__ import annotations

import re

__all__ = (
    "DEFAULT_RETRY_BACKOFF_S",
    "DEFAULT_RETRY_CAP",
    "classify_failure",
    "reconcile_action",
)

#: #19 默认重试上限（run 级有界重试，可经 FactoryScheduler(retry_cap=) 覆盖）
DEFAULT_RETRY_CAP = 3

#: #19 默认重试 backoff 秒序列（30s / 2m / 10m；索引越界截到末项，可配置）
DEFAULT_RETRY_BACKOFF_S = (30, 120, 600)

#: 致命模式（工具 schema / apply_patch fatal / CI 硬失败 / 合并冲突）
_FATAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"apply_patch\b|incompatible payload", re.IGNORECASE),
    re.compile(
        r"schema ?(validation|error|mismatch|invalid)"
        r"|invalid schema|unknown tool|unknown argument",
        re.IGNORECASE),
    re.compile(
        r"\bci ?(failed|failure)|checks ?(failed|failure)", re.IGNORECASE),
    re.compile(r"merge conflict", re.IGNORECASE),
)

#: 瞬时模式（断流 / 网关抖动 / 可选 MCP 失败 / 临时性）
_TRANSIENT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"reconnect", re.IGNORECASE),
    re.compile(
        r"stream ?(disconnected|closed|interrupted|lost|dropped|error)",
        re.IGNORECASE),
    re.compile(
        r"connection ?(closed|reset|refused|aborted|lost|dropped)",
        re.IGNORECASE),
    re.compile(r"socket ?(hang|close|error)", re.IGNORECASE),
    re.compile(
        r"gateway ?(error|timeout|unavailable|refused)"
        r"|bad gateway|service unavailable|gateway timeout"
        r"|status code 50[234]",
        re.IGNORECASE),
    re.compile(
        r"\bmcp\b .*?(unavailable|failed|failure|timeout|error)",
        re.IGNORECASE),
    re.compile(r"temporar(y|ily)", re.IGNORECASE),
)


def classify_failure(error: str | None) -> str:
    """把失败文本分类为 transient / fatal / unknown（单一规则表，纯函数）。

    致命先判（fail-closed，重叠时致命胜）；None/空文本返回 unknown。
    """
    if not error:
        return "unknown"
    for pattern in _FATAL_PATTERNS:
        if pattern.search(error):
            return "fatal"
    for pattern in _TRANSIENT_PATTERNS:
        if pattern.search(error):
            return "transient"
    return "unknown"


def reconcile_action(cls: str) -> str:
    """reconcile（含孤儿通道）对分类的动作：fatal → block；否则 retry。

    unknown 维持 T15 遗留行为（reconcile 通道内未知错误仍可重试，安全门
    由重试上限/CAS 保留）；live 通道（on_task_failed）对 unknown 直接 BLOCKED。
    """
    return "block" if cls == "fatal" else "retry"
