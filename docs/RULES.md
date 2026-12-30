# Python 规则执行者台账

| 规则 ID | 约束与执行者 | 验收方式 |
|---|---|---|
| `py-ruff-project-config` | 项目本地检查器运行固定版本 Ruff，并加载项目 Ruff 配置。 | `python scripts/check.py --fast` 应通过。 |
| `py-import-order` | 检查器强制启用 Ruff `I`，约束导入分组与排序。 | 在 Python 文件中打乱 import 顺序，`python scripts/check.py --fast` 应失败。 |
| `py-function-complexity` | 检查器强制启用 Ruff `C90`，函数圈复杂度上限为 10。 | 构造复杂度超过 10 的函数，`python scripts/check.py --fast` 应报告 `C901` 并失败。 |
| `py-arch-no-engine-internals` | import-linter 禁止 `app` 包（含子包）直接 import Jarvis 内部包 `src`/`skills`；经 `jarvis` 门面（`create_jarvis`）的间接到达放行（契约 `allow_indirect_imports = True`）。 | CI 架构门禁步（硬门禁，`lint-imports`）；本地 `python scripts/check.py --fast` / `--full` 的 `architecture-gate` 项（#139：当前环境 lint-imports 控制台脚本 → PATH 回退；import-linter 缺失时打印 `import-linter==2.15` 安装指引并非零退出，绝不静默跳过）。 |

项目 Ruff 配置仍控制其他规则；`select` 和 `ignore` 不会关闭上述 kit 门槛。确需例外时，在具体导入或函数上使用 `# noqa: I001` 或 `# noqa: C901`，说明原因并在 [决策日志](DECISION_LOG.tsv) 记录。

架构边界取决于项目的真实模块和层次，安装器不会猜测目录或框架。项目确认边界后，为每条约束增加独立 ID、执行者和可复现的验收命令；可用 Import Linter 或明确的 Ruff 导入规则实现。重复错误的历史事例和例外写入 [决策日志](DECISION_LOG.tsv)。

## Codex CLI 已知故障台账（#23：apply_patch「incompatible payload」静态排查，2026-12-19）

| 条目 | 结论与处置规则 | 验收方式 |
|---|---|---|
| `codex-cli-apply-patch-incompatible-payload` | **故障点**：`Fatal error: tool apply_patch invoked with incompatible payload` 出自 Codex CLI 内部工具路由器（`codex_core::tools::router`），是 CLI 对自身内置 apply_patch 工具调用 payload 的运行时校验；Local Dots 的 codex 适配器（`app/adapters/codex.py`）只构造 `codex exec --json --skip-git-repo-check [--ephemeral]` 旗标面并经 stdin 注入 prompt，不构造任何 apply_patch payload，本仓库代码面排除。**头号嫌疑（静态判定，未证实）**：版本漂移——本机钉选 CLI 为 npm `D:\uida0712\AppData\Roaming\npm\codex.cmd` 0.178.0（`~/.codex/version.json`：latest 0.179.0 / dismissed 0.175.0），而 `~/.codex/config.toml` 的 MCP node_repl 环境指向 Codex 桌面 build 26.901.41600 并引用 `C:\Users\Administrator\...` 下不存在于本机的 `codex.exe` 与 `C:\Users\Administrator\.codex`，npm CLI 与桌面 build 分属两条版本线；apply_patch payload schema 随版本漂移即触发该 fatal。**处置规则**：①该 fatal 一律按现有 fail-closed 记 BLOCKED（scheduler `_MAX_DEV_RETRIES` 超限后终态），不自动重试；②复现时先核对 `tasks.db` run 的 `cli_path`/`cli_version`（#22 元数据）与 `.env.example` 钉选注释版本是否一致，不一致先 `codex update` 或回退钉选版本再重派；③修复验证 = 钉定版本后连续 N 次 dev 任务无该 fatal（归 #05 致命类统计）。 | 静态：`& "D:\uida0712\AppData\Roaming\npm\codex.cmd" --version` 输出 codex-cli 0.178.0；`~/.codex/version.json` latest=0.179.0；`config.toml [mcp_servers.node_repl.env]` 含 BROWSER_USE_CODEX_APP_VERSION=26.901.41600。动态：9 条 run stderr 原文见 issue #23 正文（与断流同 run 并存，例 T228d8f8a0327）。 |
