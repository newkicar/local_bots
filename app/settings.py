"""运行配置（.env / 环境变量，LD_ 前缀）。

纪律：密钥与凭据只出现在 .env（不回环外、不入库）；
所有可调参数集中在此，不散落硬编码（ADR-0003 并发上限可配）。
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # 认证：单用户 Bearer Token
    ld_api_token: str = "local-dots-dev-token"

    # 并发与排队（ADR-0003）
    ld_max_concurrent_runs: int = 10

    # 审批超时（ADR-0005，分钟；计时自进入 waiting-approval 起算）
    ld_approval_timeout_min: float = 30.0

    # 代审模式：manual 手动（缺省）/ auto_safe 有限代审（只读命令自动放行）/ yolo 全放行
    # 运行期可经 /api/approval-mode 切换（本启动周期内生效，重启回落此配置）
    ld_approval_mode: Literal["manual", "auto_safe", "yolo"] = "manual"

    # 目录与数据
    ld_data_dir: Path = Path("data")
    ld_workspace_dir: Path = Path("workspace")

    # 秘书模型（独立配置，不依赖 Codex 模型；默认指 mimo2codex 网关）
    ld_secretary_model: str = "agnes-3.0-flash"
    ld_secretary_base_url: str = "http://127.0.0.1:8788/v1"
    ld_secretary_api_key: str = "mimo2codex"
    # 秘书只读文件发现授权目录（分号分隔；不扫全盘）
    ld_secretary_authorized_dirs: str = "D:\\"

    # Codex CLI（ADR-0002：子进程，继承 ~/.codex/config.toml，绝不改该文件）
    # #47：codex 未安装（探测未命中）→ 不注册 codex 引擎、不阻断启动
    ld_codex_cli: str = "codex"

    # #47：缺省引擎偏好；未挂载时按 jarvis → codex → opencode → cline
    # 回退到优先级最高的已安装引擎（app/adapters/registry.py::resolve_default_engine）
    ld_default_engine: str = "jarvis"

    # #50：工厂引擎——软件工厂 captain/reviewer/planner 身份与任务引擎跟随此配置
    # （缺省 codex，行为不变）；未挂载（registry 探测缺席）→ 派发 fail-closed：
    # issue 滞留原状态并记原因，不自动回退其它引擎（app/factory/scheduler.py）
    ld_factory_engine: str = "codex"

    # #94：工厂 gh 二进制完整路径钉选（LD_FACTORY_GH_BIN 归位 Settings——
    # .env.example 纪律单点，github.py 不再直读环境变量）；
    # 空 = PATH 解析；服务进程 PATH 可能不含 gh，启动时以完整路径钉死
    # （app/main.py 组合根注入 SubprocessGhRunner）
    ld_factory_gh_bin: str = ""

    # 票 07：agent 启动 sync 开关（默认开；sync 失败不阻断启动，仅记日志）
    ld_agent_sync_on_startup: bool = True

    # 票 11：agent 路由与信任配置
    ld_agent_catalog_enabled: bool = True
    ld_agent_routing_mode: Literal["explicit"] = "explicit"
    ld_agent_auto_enable_user_profiles: bool = False
    ld_agent_auto_enable_project_profiles: bool = False
    ld_project_trust_required: bool = True
    # 票 16：Janitor（worktree/分支清理）——启动/周期仅 dry-run，删除只经显式确认
    ld_factory_janitor_enabled: bool = True
    ld_factory_janitor_interval_s: int = 3600
    # 票 19：工厂调度器服务接线——周期循环（poll / 基线 CI 复核 / auto_merge 合并尝试）
    ld_factory_scheduler_enabled: bool = True
    ld_factory_scheduler_interval_s: int = 300
    # 票 21：跨仓库在飞并发上限（rolling gate），重启生效，默认 2
    # 与引擎级上限 ld_max_concurrent_runs 相互独立；
    # 有效并发 = 两者交集（rolling 门先限在飞数，引擎队列再限 Run 总数）
    ld_factory_rolling_limit: int = 2
    # #170：外部代理终态会话保留时长（分钟；终态后 expires_at=now+该值，
    # 期满读时惰性清理，不再出现在监控台全量视图）。默认 1440 = 24 小时
    ld_factory_external_agent_retention_min: float = 1440.0
    # #20：codex 远端 MCP server required 声明（分号分隔；默认空 = 全 optional ≈ 现状降级）
    ld_mcp_required_servers: str = ""
    # 票 15：mimo2codex 网关（8788）健康探测与派发前置校验
    ld_factory_gateway_probe_enabled: bool = True
    ld_factory_gateway_probe_url: str = ""
    ld_factory_gateway_probe_interval_s: int = 30
    ld_factory_gateway_probe_timeout_s: float = 3.0
    # 宕机自启钩子（空=禁用；shell 执行）
    ld_factory_gateway_startup_command: str = ""
    ld_factory_gateway_hook_wait_s: float = 15.0

    @property
    def tasks_db_path(self) -> Path:
        return self.ld_data_dir / "tasks.db"

    @property
    def checkpoints_db_path(self) -> Path:
        return self.ld_data_dir / "checkpoints.db"

    @property
    def blacklist_path(self) -> Path:
        return self.ld_data_dir / "blacklist.json"

    @property
    def authorized_dirs(self) -> list[Path]:
        parts = [p.strip() for p in self.ld_secretary_authorized_dirs.split(";") if p.strip()]
        return [Path(p) for p in parts]

    @property
    def conversations_db_path(self) -> Path:
        return self.ld_data_dir / "conversations.db"

    @property
    def memory_path(self) -> Path:
        return self.ld_data_dir / "memory.json"

    @property
    def factory_db_path(self) -> Path:
        return self.ld_data_dir / "factory.db"

    @property
    def factory_gateway_probe_url(self) -> str:
        """票 15 探测 URL：未配置时从 LD_SECRETARY_BASE_URL 推导 + /models。
        单一事实源（秘书与工厂共用同一 mimo2codex 网关，防配置漂移）。"""
        url = self.ld_factory_gateway_probe_url.strip()
        return url if url else self.ld_secretary_base_url.rstrip("/") + "/models"



@lru_cache
def get_settings() -> Settings:
    return Settings()
