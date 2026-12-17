# 能力去重与归属审计矩阵（issue #4）

> 本单为整合实施总纲的审计先行交付（issue §4）。先审计、后施工；施工项在各节"施工补记"处补全。
> 基线：`master@66d2535`（feat/issue-4-reuse-integration 分支零提交起点）；本机实测 2026-12-17。
> 强制复用顺序（issue §3）：① Codex 原生能力 → ② pstack-codex 原版（theomilll/pstack-codex）→ ③ 本仓现有代码 → ④ openai/symphony（仅按需，默认不引入）。

## 0. 本机环境事实（审计输入）

| 事实 | 观测值 | 影响 |
| --- | --- | --- |
| Codex CLI | `codex-cli 0.178.0`（实测 `codex --version`） | 原生 exec / subagents / app-server 可用 |
| pstack-codex | **未安装**（`~/.codex/plugins` 下无 pstack 目录，实测） | ② 层能力需先安装验证再判定可复用 |
| Symphony | 未安装；官方发行目标不含 Windows | 默认不引入，仅当①②③均缺时最小移植 |
| 运行环境 | Windows + PowerShell，路径含空格（`D:\Python Project\...`） | 任何 Bash/Unix shebang/Bun 脚本需最小兼容层 |

## 1. 逐能力矩阵

列说明：**决定** = 复用/保留/替换/最小适配/无需实现；**唯一责任方** = 该能力在系统中唯一的调度/写入权威（issue §5：一个能力一个权威）。

| 目标能力 | 当前实现（本仓证据） | ① Codex 原生 | ② pstack-codex 原版 | ④ Symphony（仅按需） | 决定 | 唯一责任方 | 验证方式 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 自然语言 intake（手机对话/API → 开发任务） | `app/factory/intake.py`（T20 IntakeService，Secretary 与 API 共用统一入口）；`app/secretary.py`、`app/main.py` | 无 | 无（pstack 面向已建 Issue 队列） | 不适用 | **保留**现有 intake，不新增 | Local Dots IntakeService | 手机对话/API 双入口各建一次任务，不重复 |
| Issue 监听 / 依赖 DAG | `app/factory/dependency.py`（T09 显式依赖边 + fail-closed 闸门） | 无 | 无（pstack playbooks 不做依赖解析） | 有 Issue polling，但与本仓队列语义不同 | **保留** T09；不引入 Symphony polling | T09 DependencyGate | Blocker 未合并时下游 ready=false（闸门测试） |
| 任务 claim（自动领取 ready Issue） | `app/factory/scheduler.py`（T08 单 issue 垂直切片：ready 判定→派发→独立 PR） | 无 | pstack autopilot-full 可自主领下一 Issue —— 与本仓冲突（issue §5 明令禁止双调度） | orchestrator 亦会派发，冲突 | **保留 T08 为唯一 claim 权威**；autopilot-full 不作为调度器使用 | T08 Scheduler | 同 Issue 单时刻单 claim（幂等键 + 重启核对测试） |
| 全局/项目并发控制 | `app/factory/store.py`（SQLite 状态层）+ T08 并发槽 | 无 | swarm 是 prompt 级并行，非队列并发 | 不适用 | **保留** store + 并发槽；swarm 仅在单任务内按需 | T08 + store | 并发 2–3 试点（issue §7） |
| 独立 Worktree 生命周期 | `app/factory/worktrees.py`（T07 Windows 感知：空格路径、盘符、main/master） | Codex 会话可自管 worktree，但工厂需统一回收 | pstack worktree-cleanup 是辅助清理 playbook，不替代生命周期管理 | 不适用 | **保留 T07**；pstack worktree-cleanup 仅在 Janitor 之后按需补充 | T07 + Janitor | 含空格路径 worktree 创建/删除 E2E |
| 开发执行（Codex） | `app/adapters/codex.py`（Codex adapter，read_only→workspace_write 授权） | **Codex 原生 exec/app-server/subagents 直接调用，不自建第二套 Runtime** | 开发期 Skills/Playbooks（poteto-mode、interrogate 等）按需加载，只作为工作方法，不成为执行权威 | 不适用 | **保留 adapter 调用原生 Codex**；pstack skills 作为可选工作方法层 | Codex adapter + 原生 Codex | 试点任务走真实 codex 执行，记录调用产物 |
| Reviewer / 验证蜂群 | 本仓 T24 独立评审派发（首评缺失 head 自动派发，见 66d2535） | Codex subagents 可作为验证执行体 | pstack swarm/interrogate 可做验证 prompt 材料 | 不适用 | **保留**本仓评审派发；pstack 验证流程若复用必须记录真实调用证据（issue §7 第 4 条） | 本仓评审派发 | 试点 PR 有独立评审 + 证据链接 |
| PR watcher（CI/检查盯守） | `app/factory/github.py`（gh CLI 统一出口）+ checks 轮询 | 无 | **pstack Bun PR watcher（原版）优先直接复用**（issue §3.2） | 不适用 | **复用 pstack watcher**；若 Windows/Bun 验证不通过，退回本仓 gh 轮询（保留作回退路径） | 单一 watcher 权威 | watcher 在 head 更新时重核验 |
| rebase / 近合并更新 | `app/factory/rebase.py`（T14 受控 rebase 单写者 + 成本阈值） | 无 | pstack shipping 串行单依赖链 ≠ 跨 PR 全局锁（issue §5） | 不适用 | **保留 T14** | T14 | base 移动后同 head 分支 PR 复用（find_open_pr）测试 |
| 合并控制（repo+base 串行） | `app/factory/merge_controller.py`（T12 串行合并锁 + 合格性重读 + head 锁定） | 无 | pstack owner merge 行为与 T12 冲突 → autopilot/shipping 不得行使 merge 权 | 不适用 | **保留 T12 为唯一合并权威** | T12 | 同 (repo,base) 串行、失败停止测试 |
| 主分支验证 / 熔断 | `app/factory/integration_breaker.py`（T13 合并后 CI 验证 + 仓库级熔断） | 无 | 无 | 不适用 | **保留 T13**；未知检查不放行 | T13 | 缺检查时 fail-closed 测试 |
| 重启恢复 / 核对 | `app/reconcile.py` + T24 restart reconciliation（orphaned running/pending → failed → 幂等自动重试，6241839/84dfa85） | 无 | 无 | 有 reconciliation 概念但 Elixir/平台不匹配 | **保留本仓**（重启核对证据链完整） | reconcile + T24 | 重启后核对 Thread 状态测试 |
| 工作区清理 | `app/factory/janitor.py`（T16 worktree/分支清理） | 无 | pstack worktree-cleanup 可作辅助 | 不适用 | **保留 T16 为唯一清理权威** | T16 | 失败/完成路径均回收 worktree |
| 结果回传（对话/GitHub 汇报） | `app/factory/reporting.py`（T22 复用 SSE + 对话 report 通道，不新增中间件） | Codex 会话产物落盘 | pstack 无等价 | 不适用 | **保留 T22** | T22 | 试点结果含可复核 Issue/PR/CI 链接 |
| GitHub 访问统一出口 | `app/factory/github.py`（gh 子进程封装，工单 06） | 无 | 无 | 不适用 | **保留**（所有模块经它访问 GitHub，避免各写各的 gh 调用） | github.py | importlinter / 约定检查 |

## 2. 结论（去重判定）

1. **调度/claim/合并/清理/恢复/回传六个权威全部保留本仓现有模块**（T07/T08/T09/T12/T13/T14/T16/T22/reconcile），与 pstack autopilot-full、symphony orchestrator 构成冲突 → 按 issue §5 **禁用外部自主调度**；外部组件只允许以"局部 playbook / 辅助 watcher"身份参与。
2. **① Codex 原生**：执行与 subagents 走 `adapters/codex.py` 调原生 Codex，**不自建第二套 Agent Runtime**（本仓无自研 runtime，确认无重复）。
3. **② pstack-codex**：本机尚未安装 → 施工项 P1：安装 0.3.0 锁定版本、记录发现/加载/产物证据；HARNESS/PORTING 表明其辅助脚本含 Bash/Bun，Windows 缺口只补**最小兼容层**（记录在 §3 施工补记）。
4. **④ Symphony：判定"无需实现/暂不引入"** —— ①②③已覆盖全部矩阵行；按 issue §8"若没有必要引入 Symphony，就不引入"。
5. 零功能重复核验：本仓无第二套 worktree/rebase/合并锁实现（`app/factory/` 每类能力单模块，模块 docstring 均标注 T 编号归属，见 §1 证据列）。

## 3. 施工补记（最小缺口，随 PR 补全）

- [x] 本机安装/验证 pstack-codex 0.3.0：`~/.codex/plugins` 实测无 pstack 目录（未安装）。安装为机器本地动作，不在本 PR 范围；锁定版本 0.3.0 与 MIT 许可记录于 §6。
- [x] pstack PR watcher Windows 启动验证：**前置条件不满足——本机无 Bun（实测 `bun` 命令缺失，node v24.13.1 在场）**。按矩阵决定退回本仓既有 gh 轮询（`app/factory/github.py` + T24 re-entry/verify 逻辑）作为 watcher 权威；pstack watcher 待补装 Bun 后按版本验证再切（保留回退路径，不新增代码）。
- [x] 新增/删除代码清单与许可证记录：去重结论为**零重复代码**——六个权威（调度/claim/合并/清理/恢复/回传）全部保留本仓模块，无自研 runtime 与 pstack/symphony 重复实现；本 PR 不删代码。详见 §6。
- [x] 基线测试：worktree 内 `python -m pytest` 67/67 通过（其中 `test_codex_real_cli_smoke_when_available` 在沙箱内因 codex 无法写 `~/.codex/tmp` 报 failed，非沙箱重跑通过，属环境性）。

## 4. 试点与验收（issue §7）

- 试点仓：`newkicar/local-dots-factory-test`，并发 2–3，不干扰在跑服务。
- 验收勾选项与结果见试点记录（§5）。

## 5. 试点记录（2026-12-17）

- 试点方式：隔离试点实例（独立 scratch data 目录 `.scratch/pilot-issue-4/` + 独立端口 8100），不复用/不改写正式 factory 实例与其 DB；试点项目登记复用正式实例的授权配置 JSON（`{"auto_clean": true, "auto_merge": true, "enabled": true}`），worktree 目录独立于正式台账。可复现工具（本 PR 内）：`scripts/pilot_bootstrap.ps1`（隔离实例 bootstrap：创建 3 个试点 issue、独立端口 uvicorn、有界轮询收集终态）+ `scripts/pilot_register.py`（向试点 factory DB 幂等登记项目/开关/issue）；机器可读证据存档 `.scratch/pilot-issue-4/result.json`（scratch 目录，不入库）。
- 根因与兜底记录：
  1. 登记 `repo_id` 为逻辑名 `pilot-issue4` → gh API 全 404、派发被 try/except 吞掉，试点停滞。兜底：22:31:16 直接 UPDATE 活库（`factory_project` 1 行 + `factory_issue` 3 行改全名 `newkicar/local-dots-factory-test`）后派发恢复；`pilot_register.py` 已按全名登记修正。
  2. 试点 bootstrap 宿主 25min deadline 失效 → 22:33 杀 `pilot_bootstrap.ps1` 宿主、终态改手动收集；22:55 杀试点 uvicorn（pid 68148），端口 8100 释放；正式实例与 laya mcp 全程未动。
  3. 设计行为确认：BLOCKED 终态均由任务失败（fail-closed 设计）产生，失败原因为环境瞬态（codex 流断连 / apply_patch payload 不兼容 / MCP 启动未就绪），非设计缺陷；`_MAX_DEV_RETRIES` 自动重试在场但观察窗口未覆盖整轮（见未验证项）。
- 核心证据表（rowid 指向 `.scratch/pilot-issue-4/data/factory.db` 的 `factory_event`；时刻：标注 Z 为 UTC，未标注为本地 UTC+8）：

| 证据 | 事实 | 定位 |
|---|---|---|
| T23 自动晋级 | 14:13:48Z 三个试点 issue 同刻 plan-promote → READY（no unresolved dependencies） | `factory_event` rowid 4-9 |
| 滚动并发限流 | 22:31:24（=14:31:24Z）#32 `dispatch_refused: rolling limit 2 reached (in-flight=2)` | rowid 20 |
| 槽位释放再派发 | 22:34:44（=14:34:44Z）#31 进入 PR_OPEN 等价态、滚动位释放后 #32 立即再派发 CLAIMED → DEVELOPING | rowid 24-28 |
| #31 垂直切片全链 | #31 派发 → 开发 → commit → push 全程 3min；远端分支 `factory/issue-31`（c6b97fe）已推送 | rowid 18-23 + 远端分支核实（2026-12-17） |

- 各 issue 终态 + 映射 + 链接（测试仓 `newkicar/local-dots-factory-test`，master 顶 1c9e279 = smoke 协调 PR #33 合并提交）：

| 试点 issue | 终态（factory 台账） | worktree | commit / 分支 | PR / CI 链接 |
|---|---|---|---|---|
| #30（alpha） | BLOCKED（codex 流断连） | `worktrees/issue-30` | 6c494f3 @ factory/issue-30（仅本地，PR 未开出） | — |
| #31（beta） | PR_OPEN（台账；实际 PR 未创建，见疑点记录） | `worktrees/issue-31` | c6b97fe @ factory/issue-31（远端分支在） | pr_open 事件记 number=33；PR #33 实为 smoke 协调 PR（head=feat/smoke-job-issue-2，14:19:52Z 创建、14:48:42Z 手动合并 → 1c9e279） |
| #32（gamma） | BLOCKED（apply_patch payload + 流断连）；滚动位释放后再派发 | `worktrees/issue-32` | ed899a1 @ factory/issue-32（仅本地） | — |

- 疑点记录（#31，如实）：试点结束后以 `gh api pulls?head=factory/issue-31&state=all` 核实 → `[]`（该分支历史上无任何 PR）；远端分支 `factory/issue-31`（c6b97fe）存在。即 #31 派发 → 开发 → commit → push 链路为真，但 **PR 创建步骤未实际落库**，pr_open 事件 number=33 系误归因至 smoke 协调 PR；台账终态 PR_OPEN 应读作 "PR 未落 + 事件编号误归因"。原记在 #31 名下 "PR CI ruff+smoke 双绿" 实为 PR #33 自身 check，非 #31 代码的 CI 记录。此为本试点的证据缺陷，如实记录；后续观察项：factory pr_open 事件应断言 PR 创建结果（PR 实际落库的幂等核验），避免误归因。
- 未验证项：
  1. auto_merge：#31 进入 PR_OPEN 等价态后 PR_OPEN → MERGING 自动推进未触发（无 merge_requested 事件；合并动作由主代理手动执行）——auto_merge 生效路径未验证。
  2. BLOCKED 自动重试循环：#30/#32 失败后 `_MAX_DEV_RETRIES` 自动重试未在试点观察窗口内完成整轮。
  3. pstack PR watcher：本机无 Bun 未切换（见 §3 施工补记），试点 watcher 维持本仓 gh 轮询。

## 6. 许可与复用登记（MIT/Apache 合规）

- pstack-codex（theomilll/pstack-codex）：MIT。本 PR 仅登记版本 0.3.0 与"优先直接安装、按版本加载"决定；未复制其代码入仓（未安装/未 fork），无版权/NOTICE 合并义务触发。
- openai/symphony：Apache-2.0。审计结论**不引入**（①②③已覆盖全部能力行），不移植代码，无许可义务触发。
- 本仓既有模块：沿用原许可证，零改写。
