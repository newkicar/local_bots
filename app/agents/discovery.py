"""Agent Discovery 原语（票 03；#91 收敛）：provider 接缝 + 结果形态 + 不支持数据行 + 注册表。

设计基线：docs/agent-organization/02-agent-catalog-design.md（方案 §5）。
纪律：
- provider 只产 metadata-only 描述符（字段形态同 AgentCatalog.upsert_agent）；
  行为性变更（profile_hash 变化）由来源 reader 计算（票 04+）；
- EngineAdapter.discover_agents(scope) 可选方法、基类安全默认 []（FakeEngine 不动）；
- 无公开清单 API 的引擎压成数据行（UNSUPPORTED_ENGINE_ASKS：engine → 最小 API 诉求），
  通用 UnsupportedDiscoveryProvider 按行如实上报——不为每个引擎设专类、
  绝不 import Jarvis 内部模块、绝不发明参数；catalog 保留内建种子原样；
- 本模块只提供发现原语与 provider 注册表；发现循环单一定义在
  sync.AgentSyncOrchestrator.run_sync（#91 退役旧 discover() 循环）；
- 票 07：同 engine 可注册多个 provider（如 codex user reader + project reader）；
  engine 内按注册顺序执行，同对象重复注册幂等。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

DISCOVERY_OK = "ok"
DISCOVERY_UNSUPPORTED = "discovery_unsupported"
DISCOVERY_ERROR = "error"

# #91：不支持引擎压成数据行（engine → 最小 API 诉求），替代原「3 个专类 + 3 个常量」
# 的数据冒充行为。诉求文本仍只记录（不发明、不实现）：
# jarvis 公开面仅 create_jarvis(workspace, checkpointer)；opencode / cline（#51）
# 接线面无公开清单 API，内建 default 种子即其唯一内建来源。
UNSUPPORTED_ENGINE_ASKS: dict[str, str] = {
    "jarvis": (
        "Jarvis 公开面当前仅 create_jarvis(workspace, checkpointer)；"
        "最小诉求 = 增加一个公开只读的 profile/agent 清单 API"
        "（返回 {profile_id, name, description} 元数据），不改变既有工厂签名"
    ),
    "opencode": (
        "opencode 当前接线面（run headless CLI）不提供公开 agent/profile 清单 API；"
        "最小诉求 = 增加一个公开只读的 agent 清单 API"
        "（返回 {agent_id, name, description} 元数据），在此之前内建 opencode:default 为唯一来源"
    ),
    "cline": (
        "cline 当前无公开稳定的 agent/profile 清单 API；"
        "最小诉求 = 增加一个公开只读的 agent 清单 API"
        "（返回 {agent_id, name, description} 元数据），在此之前内建 cline:default 为唯一来源"
    ),
}


class DiscoveryProvider(Protocol):
    """引擎发现 provider：暴露 engine 属性 + async discover(scope) -> DiscoveryResult。"""

    engine: str

    async def discover(self, scope: str) -> DiscoveryResult: ...


@dataclass(frozen=True)
class DiscoveryResult:
    """provider 单次发现结果（metadata-only，永不含执行语义）。

    status: ok / discovery_unsupported / error；
    agents: upsert_agent 形态描述符列表（非 ok 时恒为空）；
    detail: 失败原因或 API 诉求文本。
    """

    engine: str
    status: str
    agents: list[dict[str, Any]] = field(default_factory=list)
    detail: str = ""
    errors: list[dict[str, str]] = field(default_factory=list)
    # metadata-only reader 声明 "metadata"；含行为（prompt/instructions）hash 的
    # reader 声明 "behavior"（hash 变化 + 原状态可路由 → catalog 拉回 pending_review）
    change_kind: str = "metadata"


class UnsupportedDiscoveryProvider:
    """通用不支持 provider（#91 数据化）：按 (engine, ask) 数据行上报 unsupported。

    一个类服务所有无公开清单 API 的引擎；引擎差异只存在于数据行
    （UNSUPPORTED_ENGINE_ASKS），不为每个引擎设专类、不发明清单调用。
    """

    def __init__(self, engine: str, ask: str) -> None:
        self.engine = engine
        self._ask = ask

    async def discover(self, scope: str) -> DiscoveryResult:
        return DiscoveryResult(self.engine, DISCOVERY_UNSUPPORTED, [], self._ask)


def unsupported_providers() -> list[UnsupportedDiscoveryProvider]:
    """不支持引擎数据行 → provider 实例（每行一个，dict 插入序）。"""
    return [
        UnsupportedDiscoveryProvider(engine, ask)
        for engine, ask in UNSUPPORTED_ENGINE_ASKS.items()
    ]


class AgentDiscoveryService:
    """provider 注册表（#91：发现循环退役，只余注册与查询）。

    - 同 engine 支持多 provider（如 codex user + project reader，票 07）；
      engine 内按注册顺序；同对象重复注册幂等；
    - 唯一执行路径 = sync.AgentSyncOrchestrator.run_sync（本类不再持有发现循环，
      也不再持有 catalog——旧 discover() 的 upsert 属该循环）。
    """

    def __init__(self) -> None:
        self._providers: dict[str, list[DiscoveryProvider]] = {}

    # ---------- provider 注册表 ----------
    def register_provider(self, provider: DiscoveryProvider) -> None:
        bucket = self._providers.setdefault(provider.engine, [])
        if not any(provider is p for p in bucket):
            bucket.append(provider)

    def engines(self) -> list[str]:
        return sorted(self._providers)

    def providers(self) -> list[DiscoveryProvider]:
        """扁平列表：engine 名升序，engine 内注册顺序（票 07 sync 全集断言用）。"""
        out: list[DiscoveryProvider] = []
        for engine in sorted(self._providers):
            out.extend(self._providers[engine])
        return out
