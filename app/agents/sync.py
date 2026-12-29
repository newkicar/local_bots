"""Agent Sync 编排器（票 07；#91 收敛：provider 发现循环单一定义）。

一趟 sync 完成 discover + upsert + missing 降级 + runs 记录。
设计基线：docs/agent-organization/02-agent-catalog-design.md（方案 §6）。
纪律：
- sync 只动 catalog 快照行 + sync_runs；override（票 02 的 alias/路由等）永不覆盖；
- provider 失败隔离：异常只令该 engine 放弃 missing 断言（failed_engines），
  同 engine 其余 provider 照常执行；
- unsupported 不弃 engine 的 missing 断言：full set 下 reader 对该 scope 报
  unsupported（如 user scope 的 codex project reader）是正常情形，
  engine 级 missing 判定必须保留；
- missing 只降级不删行：mark_missing 将 available/pending_review/disabled 降为
  stale，unavailable 保持，rejected 不迁移（非法迁移守卫）；
- project scope：票 06 撤销信任降级 stale 的行永不升级 unavailable
  （重新信任后可恢复）；
- #91：旧 discovery.discover() 循环退役，run_sync 是 provider 循环的单一定义；
  不支持引擎为数据行（discovery.UNSUPPORTED_ENGINE_ASKS），由通用 provider 驱动。
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.agents.catalog import AgentCatalog
from app.agents.codex_discovery import (
    CodexProjectDiscoveryProvider,
    CodexUserDiscoveryProvider,
)
from app.agents.discovery import (
    DISCOVERY_OK,
    DISCOVERY_UNSUPPORTED,
    AgentDiscoveryService,
    DiscoveryProvider,
    DiscoveryResult,
    unsupported_providers,
)

logger = logging.getLogger(__name__)

VALID_SYNC_SCOPES = ("user", "project")

# 变更判定用的快照字段（不含 updated_at：其随每次 upsert 必变，不参与判定）
_SNAP_FIELDS = (
    "name",
    "description",
    "source_path",
    "invocation_mode",
    "profile_version",
    "profile_hash",
    "capabilities",
)


@dataclass
class _ProviderTally:
    """一轮 provider 执行的汇总态（run_sync 内部状态，拆分为低复杂度辅助方法）。

    claims: 本轮成功 upsert 的 agent_id 集合（这些行豁免 missing 降级）。
    """

    discovered: int = 0
    changed: int = 0
    errors: list[str] = field(default_factory=list)
    unsupported: list[dict[str, Any]] = field(default_factory=list)
    failed_engines: set[str] = field(default_factory=set)
    claims: set[str] = field(default_factory=set)


def full_provider_set(catalog: AgentCatalog, *, codex_home: str | None = None) -> list[DiscoveryProvider]:
    """full 发现集合（票 07；#51 扩至四引擎；#91 不支持 provider 数据化）。

    jarvis + codex user + codex project + opencode + cline；
    jarvis / opencode / cline 无公开 agent/profile 清单 API → 数据行
    （discovery.UNSUPPORTED_ENGINE_ASKS）驱动通用 UnsupportedDiscoveryProvider
    如实上报 discovery_unsupported（不弃 missing 断言），内建种子原样保留。
    codex_home=None 表示 discover 时读 $CODEX_HOME（测试可 monkeypatch 环境变量）。
    """
    return [
        *unsupported_providers(),  # jarvis / opencode / cline：数据行，一个通用类
        CodexUserDiscoveryProvider(codex_home),
        CodexProjectDiscoveryProvider(catalog),
    ]


def build_full_discovery(catalog: AgentCatalog, *, codex_home: str | None = None) -> AgentDiscoveryService:
    """唯一装配入口（#91）：full provider 集合注册进新 AgentDiscoveryService 注册表。

    执行路径仍是 AgentSyncOrchestrator.run_sync；本入口只装配 provider 注册表
    （测试与全集形状断言用）。
    """
    svc = AgentDiscoveryService()
    for provider in full_provider_set(catalog, codex_home=codex_home):
        svc.register_provider(provider)
    return svc


class AgentSyncOrchestrator:
    """一趟 sync：full 集 provider discover → upsert → missing 降级 → record_sync_run。

    - providers=None 用 full_provider_set（缺省）；
    - clock 可注入（缺省 UTC ISO 时间戳）；
    - 返回 = runs 记录字段 + discovered/changed/missing/pending_review/errors/unsupported。
    """

    def __init__(
        self,
        catalog: AgentCatalog,
        *,
        providers: list[DiscoveryProvider] | None = None,
        codex_home: str | None = None,
        clock: Callable[[], str] | None = None,
    ) -> None:
        self._catalog = catalog
        self._providers = (
            providers
            if providers is not None
            else full_provider_set(catalog, codex_home=codex_home)
        )
        self._clock = clock or (lambda: datetime.now(UTC).isoformat())

    async def run_sync(self, scope: str) -> dict[str, Any]:
        """对 scope（user/project）执行一趟 sync 并写一条 sync_runs 记录。"""
        if scope not in VALID_SYNC_SCOPES:
            raise ValueError(f"scope must be one of {VALID_SYNC_SCOPES}, got {scope!r}")
        started_at = self._clock()
        by_engine = self._group_providers_by_engine()
        tally = await self._run_providers(scope, by_engine)
        # 仍持有 missing 断言权的 engine：provider 未失败的 engine
        claiming = set(by_engine) - tally.failed_engines
        missing_ids = await self._demote_missing(scope, claiming, tally.claims)
        # pending_review 事后计算（mark_missing 之后算最终态）
        pending_review = await self._count_pending_review(tally.claims | set(missing_ids))
        run = await self._catalog.record_sync_run(
            scope=scope,
            status="error" if tally.failed_engines else "ok",
            discovered=tally.discovered,
            changed=tally.changed,
            missing=len(missing_ids),
            pending_review=pending_review,
            errors=tally.errors,
            started_at=started_at,
            finished_at=self._clock(),
        )
        return {
            **run,
            "discovered": tally.discovered,
            "changed": tally.changed,
            "missing": len(missing_ids),
            "pending_review": pending_review,
            "errors": tally.errors,
            "unsupported": tally.unsupported,
        }

    # ---------- provider 循环（单一定义，#91） ----------
    def _group_providers_by_engine(self) -> dict[str, list[DiscoveryProvider]]:
        """按 engine 分组（保注册顺序）。"""
        by_engine: dict[str, list[DiscoveryProvider]] = {}
        for provider in self._providers:
            by_engine.setdefault(provider.engine, []).append(provider)
        return by_engine

    async def _run_providers(
        self, scope: str, by_engine: dict[str, list[DiscoveryProvider]]
    ) -> _ProviderTally:
        """按 engine 名升序执行全部已注册 provider（结果确定性），失败隔离。"""
        tally = _ProviderTally()
        for engine in sorted(by_engine):
            for provider in by_engine[engine]:
                await self._run_provider(engine, provider, scope, tally)
        return tally

    async def _run_provider(
        self, engine: str, provider: DiscoveryProvider, scope: str, tally: _ProviderTally
    ) -> None:
        """执行单个 provider 并吸收结果；异常只标记该 engine 失败（失败隔离）。"""
        cls = type(provider).__name__
        try:
            res = await provider.discover(scope)
        except Exception as exc:  # provider 失败隔离
            tally.errors.append(f"{engine} {cls} failed: {type(exc).__name__}: {exc}")
            tally.failed_engines.add(engine)
            logger.warning("sync provider %s %s 失败", engine, cls, exc_info=True)
            return
        if res.status == DISCOVERY_OK:
            await self._absorb_ok(engine, cls, res, tally)
        elif res.status == DISCOVERY_UNSUPPORTED:
            # 不弃 claiming：reader 对该 scope unsupported 属正常情形
            tally.unsupported.append(
                {"engine": engine, "detail": res.detail, "errors": list(res.errors)}
            )
        else:
            tally.errors.append(f"{engine} {cls} unknown status: {res.status}")
            tally.failed_engines.add(engine)

    async def _absorb_ok(
        self, engine: str, cls: str, res: DiscoveryResult, tally: _ProviderTally
    ) -> None:
        """吸收 ok 结果：upsert + 变更判定；文件级错误只记录，不翻 status、不算 fail。"""
        for desc in res.agents:
            agent_id = desc["agent_id"]
            prev = await self._catalog.get_agent(agent_id)
            new = await self._catalog.upsert_agent(desc, change_kind=res.change_kind)
            tally.claims.add(agent_id)
            tally.discovered += 1
            if prev is None or any(prev.get(f) != new.get(f) for f in _SNAP_FIELDS):
                tally.changed += 1
        for e in res.errors:  # 文件级错误：只记录，不翻 status、不算 fail
            label = e.get("agent") or e.get("project")
            tally.errors.append(f"{engine} {cls} {label}: {e.get("detail", "")}")

    # ---------- missing 降级 ----------
    async def _demote_missing(
        self, scope: str, claiming: set[str], claims: set[str]
    ) -> list[str]:
        """missing 降级：只对仍持有 missing 断言权的 engine；只降级不删行。"""
        if not claiming:
            return []
        missing_ids: list[str] = []
        for row in await self._catalog.list_agents():
            if self._is_missing_candidate(row, scope, claims, claiming):
                missing_ids.append(row["agent_id"])
        if missing_ids:
            await self._catalog.mark_missing(missing_ids)
        return missing_ids

    @staticmethod
    def _is_missing_candidate(
        row: dict[str, Any], scope: str, claims: set[str], claiming: set[str]
    ) -> bool:
        """目录行是否本轮降级：已 claim 行、scope/engine 不匹配行、rejected 行、
        project scope 的 stale 行（撤销降级可恢复）均豁免。"""
        if row["agent_id"] in claims:
            return False
        if row["source_scope"] != scope or row["engine"] not in claiming:
            return False
        if row["discovery_status"] == "rejected":
            return False  # rejected → unavailable 非法迁移，保持不动
        # 撤销降级的行重新信任可恢复，永不升级 unavailable
        return not (scope == "project" and row["discovery_status"] == "stale")

    # ---------- 事后统计 ----------
    async def _count_pending_review(self, agent_ids: set[str]) -> int:
        """pending_review 事后计算（mark_missing 之后算最终态）。"""
        count = 0
        for aid in agent_ids:
            agent = await self._catalog.get_agent(aid)
            if agent is not None and agent["discovery_status"] == "pending_review":
                count += 1
        return count
