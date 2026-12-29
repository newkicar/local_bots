"""#47: 引擎注册表——探测驱动的装配（装了 → 注册；没装 → warning、不注册、不抛错）。

背景（issue #47）：引擎装配过去无条件注册 codex + jarvis，与
「多引擎（codex / jarvis / opencode / cline）可插拔、未安装不报错不调用」
目标冲突。本模块是引擎装配的唯一入口：

- 引擎规格表 EngineSpec = 名称 + 探测函数（target 解析）+ 构造器；
- CLI 型引擎（codex / opencode / cline）：shutil.which(cli_name) 探测；
- Python 包型引擎（jarvis）：importlib.util.find_spec("jarvis") 探测；
- 探测结果在单次启动周期内缓存（每次 create_app 一个 EngineRegistry 实例），
  不反复探测；
- 未安装 → logger.warning + 不注册，全链路不抛错；调用时只用已安装引擎。

纪律（AGENTS.md）：
- 落 app/adapters/ 下，不新增顶层目录；
- Dispatcher / Router 只依赖 base 抽象与装配结果，不得直接触 registry；
- 探测缝（which / find_spec）可注入：测试模拟任意引擎子集缺席，
  不依赖宿主机真实安装状态；
- 构造器延迟导入真实适配器（同 jarvis.py 纪律：模块加载不依赖引擎安装状态）；
- 未实现适配器留 build=None 预留：只登记探测，已安装状态记 info 日志，
  后续票可插拔接入（opencode 已于 #49 接线、cline 已于 #48 接线）。
"""
from __future__ import annotations

import importlib.util
import logging
import shutil
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.adapters.base import EngineAdapter

logger = logging.getLogger(__name__)

# 探测方式：CLI 可执行（shutil.which）/ Python 包（importlib.util.find_spec）
KIND_CLI = "cli"
KIND_PYTHON = "python"

# 缺省引擎优先级（缺省路由兜底顺序；LD_DEFAULT_ENGINE 可把任一引擎提到首位）
ENGINE_PRIORITY: tuple[str, ...] = ("jarvis", "codex", "opencode", "cline")


@dataclass(frozen=True)
class EngineContext:
    """装配上下文：探测与构造的全部输入（main 从 Settings 填充；测试可直构）。"""

    codex_cli: str = "codex"
    checkpoints_db: Path | None = None
    codex_home_root: Path | None = None
    mcp_tiering: Any = None


@dataclass(frozen=True)
class EngineSpec:
    """引擎规格：名称 + 探测函数 + 构造器。

    - target：探测目标解析（CLI 可执行名或 Python 包名）；codex 的目标随
      LD_CODEX_CLI 钉选（ctx.codex_cli），其余为常量；
    - build：构造器；None = 适配器未实现（只探测、不注册，留待后续插拔）。
    """

    name: str
    kind: str
    target: Callable[[EngineContext], str]
    build: Callable[[EngineContext], EngineAdapter] | None = None


def _const(value: str) -> Callable[[EngineContext], str]:
    return lambda ctx: value


def _build_codex(ctx: EngineContext) -> EngineAdapter:
    from app.adapters.codex import CodexAdapter  # 延迟导入：加载不依赖 CLI 在位

    return CodexAdapter(
        cli=ctx.codex_cli,
        mcp_tiering=ctx.mcp_tiering,
        codex_home_root=ctx.codex_home_root,
    )


def _build_jarvis(ctx: EngineContext) -> EngineAdapter:
    from app.adapters.jarvis import JarvisAdapter  # 延迟导入：加载不依赖 jarvis 安装

    return JarvisAdapter(ctx.checkpoints_db)


def _build_opencode(ctx: EngineContext) -> EngineAdapter:
    from app.adapters.opencode import OpenCodeAdapter  # 延迟导入：加载不依赖 CLI 在位

    # cli 缺省 "opencode" 与规格表探测目标 _const("opencode") 一致；
    # 如需钉选路径（同 LD_CODEX_CLI），后续经 EngineContext 扩展
    return OpenCodeAdapter()


def _build_cline(ctx: EngineContext) -> EngineAdapter:
    from app.adapters.cline import ClineAdapter  # 延迟导入：加载不依赖 CLI 在位

    return ClineAdapter(cli="cline")


DEFAULT_ENGINE_SPECS: tuple[EngineSpec, ...] = (
    EngineSpec("codex", KIND_CLI, lambda ctx: ctx.codex_cli, _build_codex),
    EngineSpec("jarvis", KIND_PYTHON, _const("jarvis"), _build_jarvis),
    # opencode：#49 已接线（CLI 探测在位 → 构造 OpenCodeAdapter）；
    # cline：#48 已接线（CLI 探测在位 → 构造 ClineAdapter）
    EngineSpec("opencode", KIND_CLI, _const("opencode"), _build_opencode),
    EngineSpec("cline", KIND_CLI, _const("cline"), _build_cline),
)


class EngineRegistry:
    """探测驱动的引擎装配：规格表 + 安装探测（单启动周期缓存）+ 构造。

    - which / find_spec 可注入（测试缝：模拟任意子集缺席）；
    - 探测调用抛错 → 视同未安装（优雅降级，绝不向上抛）；
    - assemble()：已安装且有构造器 → 构造注册；未安装 → warning 不注册；
      已安装但无构造器 → info 不注册（适配器未实现）。
    """

    def __init__(
        self,
        specs: Sequence[EngineSpec] | None = None,
        *,
        which: Callable[[str], str | None] | None = None,
        find_spec: Callable[[str], Any] | None = None,
    ) -> None:
        self._specs: tuple[EngineSpec, ...] = (
            tuple(specs) if specs is not None else DEFAULT_ENGINE_SPECS
        )
        self._which = which if which is not None else shutil.which
        self._find_spec = (
            find_spec if find_spec is not None else importlib.util.find_spec
        )
        # 单启动周期缓存：name → (installed, probe_target)
        self._cache: dict[str, tuple[bool, str]] = {}

    @property
    def specs(self) -> tuple[EngineSpec, ...]:
        return self._specs

    def installed_names(self, ctx: EngineContext) -> list[str]:
        """已安装引擎名（按规格表顺序；探测走缓存）。"""
        return [s.name for s in self._specs if self.probe(s.name, ctx)]

    def probe(self, name: str, ctx: EngineContext) -> bool:
        """安装探测（单启动周期内缓存）：CLI → which 命中；Python 包 → find_spec 命中。"""
        installed, _ = self._probe(name, ctx)
        return installed

    def _probe(self, name: str, ctx: EngineContext) -> tuple[bool, str]:
        if name in self._cache:
            return self._cache[name]
        spec = next((s for s in self._specs if s.name == name), None)
        if spec is None:
            raise KeyError(f"未登记的引擎规格: {name!r}")
        result = self._probe_spec(spec, ctx)
        self._cache[name] = result
        return result

    def _probe_spec(self, spec: EngineSpec, ctx: EngineContext) -> tuple[bool, str]:
        """返回 (installed, 探测目标)；探测调用抛错 → 视同未安装（绝不向上抛）。"""
        target = spec.target(ctx)
        try:
            if spec.kind == KIND_CLI:
                return self._which(target) is not None, target
            if spec.kind == KIND_PYTHON:
                return self._find_spec(target) is not None, target
        except Exception as exc:  # noqa: BLE001 — 探测失败视同未安装（优雅降级纪律）
            logger.warning(
                "引擎 %s 安装探测异常（%s: %s），视同未安装",
                spec.name, type(exc).__name__, exc,
            )
            return False, target
        raise ValueError(f"引擎 {spec.name!r} 未知探测 kind: {spec.kind!r}")

    def assemble(self, ctx: EngineContext) -> dict[str, EngineAdapter]:
        """探测驱动装配：装了 → 构造注册；没装 → warning、不注册（不报错、不调用）。"""
        engines: dict[str, EngineAdapter] = {}
        for spec in self._specs:
            installed, target = self._probe(spec.name, ctx)
            if not installed:
                how = ("PATH/钉选路径未找到可执行文件" if spec.kind == KIND_CLI
                       else "未找到 Python 包")
                logger.warning(
                    "引擎 %s 未安装（%s: %s），不注册——#47 优雅降级：不报错、不调用",
                    spec.name, how, target,
                )
                continue
            if spec.build is None:
                logger.info(
                    "引擎 %s 已安装但适配器未实现，暂不注册（留待后续插拔）",
                    spec.name,
                )
                continue
            engines[spec.name] = spec.build(ctx)
        return engines


def resolve_default_engine(configured: str, available: Collection[str]) -> str:
    """#47 缺省路由兜底：缺省引擎未挂载时回退到优先级最高的已安装引擎。

    - configured（LD_DEFAULT_ENGINE）优先：在优先级表内则提到首位，否则直接插首；
    - 其后按 ENGINE_PRIORITY（jarvis → codex → opencode → cline）回退；
    - 无任何优先级引擎挂载 → 保持配置缺省（或 ENGINE_PRIORITY[0]）——
      dispatcher 照旧报 engine unavailable，绝不静默换引擎执行。
    """
    order = list(ENGINE_PRIORITY)
    conf = (configured or "").strip().lower()
    if conf:
        if conf in order:
            order.remove(conf)
        order.insert(0, conf)
    for name in order:
        if name in available:
            return name
    return conf or ENGINE_PRIORITY[0]