# Local Dots Software Factory｜技术选型与实施交接

- 版本：V1.0（实施基线，允许经源码验证后调整内部实现）
- 日期：2026-12-14
- 产品负责人：Thomas
- 目标仓库：https://github.com/newkicar/local_bots （产品名 Local Dots；公开默认分支 master）
- 执行者：负责 Local Dots 开发的 Codex / Coding Agent
- 目标：在现有 Local Dots 中实现个人自治软件工厂；最小新增代码、最大复用，不重写现有平台。
- 证据边界：本文件根据公开仓库的源码片段、架构文档、上游参考实现及用户需求编写；未 clone 到实际 Windows 环境执行，未固定当前 commit，未完成全仓审计。实施前必须以本机实际 checkout 为准，记录 commit SHA、已安装 Skills 版本及差异。本文件的新增接口、配置名、数据结构是建议契约，不是声称现有实现。

## 0. 给接手 Agent 的执行指令

1. 先阅读本文件及当前仓库 `AGENTS.md`、`CONTEXT.md`、`###LocalDots｜Wi.txt`、`docs/adr/`、现有 tests 与 CI，再做代码级核对。遵守仓库 import 边界、权限与 Windows 测试纪律。
2. 复用 Matt Pocock 原版 Skills。先用 `ask-matt`（如本机已安装）选择适合的流程；必要时 `prototype`；使用 `to-spec`、`to-tickets`、`implement` 推进。检查已安装版本的真实名称、入口、配置与前置条件；不要凭文档猜测命令。
3. Thomas 授权：**按照你推荐的合理力度拆工单，无需再询问拆分粒度。** 自主选择单 Issue 或 Parent + Sub-Issues，记录真实 Blocking Dependencies。此授权不等于取消安全审批或授权任意仓库写入。若 Skill 明确要求额外确认且预授权不能满足，使用受控适配层或报告阻塞，禁止悄悄篡改上游 Skill。
4. 先交付源码差距报告和最小实现计划，然后按依赖顺序直接实施已授权、可逆、范围内的工作；不必逐个确认工单粒度。遇到真正的业务歧义、越权、无法满足的安全前置条件才停下来报告。
5. 现有 Local Dots 正常秘书、Jarvis、Codex、审批、任务管理功能必须保持可用。不得整体重写或为了功能而迁移 TypeScript、引入第二个运行时、改变模型认证。
6. 先在专用测试仓库完成全链路验证；不要用 Local Dots 当前运行中的生产 checkout 做破坏性自我更新。最终通过正常 Issue、PR 和 CI 交付 Local Dots 本身的修改，不将新功能未经验证用于合并自己的开发 PR。

## 1. 用户原始需求与验收定义

Thomas 在手机或 Web 上与长期配对的 Captain 对话。例如：Jarvis 插件刷新失败，附错误信息。Captain 协调 Planner 调查、复现、制定验收标准，按适当粒度创建 GitHub Issues，维护母子与 blocker 关系。只调度可执行的工单；每个同时执行的工单拥有独立开发 Agent 和 Worktree；串行依赖自然只占一个开发槽位，依赖解除后可复用逻辑 Worker 角色，但不复用上一工单的脏分支。

开发 Agent 提交独立 PR 并对修复、Review 反馈和 Rebase 负责。PR 监控与合并控制统一排队，哪个合格就处理哪个，不等待整个批次完成。合并时必须验证最新目标分支和 CI；合并后再验证目标分支，异常则暂停后续合并。所有 Issue、PR 与整体验收完成后由 Captain 汇报；定时巡检安全回收已完成 Worktree。

“Main”是集成分支概念，不硬编码 `main`：Local Dots 的公开仓库是 `master`；每个项目配置或发现默认分支。完成不等于 Agent 说完成，不等于 PR 已创建，不等于 Issue 被手工关闭。完成需要远端可验证的代码交付及目标分支 CI 结果。

## 2. 最终选型与复用矩阵

**决策：Local Dots 原生 Python/FastAPI/SQLite/asyncio 底座 + Matt 原版 Skills + GitHub 原生工程对象 + 薄 Factory 领域层。** Sandcastle 与 Course Video Manager 用作参考，不作为必需运行时；不同时引入 Symphony、Agent Orchestrator。若后续源码核对发现实质性缺陷，先记录 ADR 和最小替代方案。

| 能力 | Local Dots 公开证据 | Matt 上游参考 | 结论 |
|---|---|---|---|
| 人机交互、异步任务 | README、AGENTS.md | chief-of-staff 行为规范 | 复用 UI/Secretary；新增专用 Captain 角色与持久化项目上下文 |
| Codex 调用 | app/adapters/codex.py | Sandcastle Agent API | 复用原 Adapter；不要求新 API key，不改本机网关 |
| 任务并发 | Dispatcher._pump、TaskManager | Sandcastle 并行模板 | 复用 Dispatcher；Factory 只决定哪些 Issue 可入队 |
| Task/Run/Thread | SQLite schema 与 CONTEXT.md | 工厂标签状态 | 复用现有执行记录，新增工程对象映射，不另建通用队列 |
| 需求分析、原型、规格、工单 | 已有 Skills 继承机制，安装情况待本机验证 | Matt Skills | 直接复用；明确拆单预授权 |
| 依赖图和解锁 | 普通 FIFO 不等于 DAG | to-tickets、Course Video Manager | 新增薄依赖解析/就绪判定，GitHub 为工程事实来源 |
| Worktree | Task.workspace 可指定路径；不是 Git Worktree 管理器 | Sandcastle sandbox/Worktree | 复用 workspace 入口，补 Git 创建、租约、回收 |
| 开发与审查 | CodexAdapter、Run 管理 | implement、tdd、code-review（可用性以安装版为准） | 分阶段复用同一 Worktree；独立审查 Run |
| PR、反馈、CI | 未验证现有专用 GitHub 控制 | Course Video Manager | 薄 GitHub 服务及事件轮询；复用标签语义，不照搬 Actions 编排 |
| 自动合并 | 未验证已有实现 | Matt 工厂原版保留人工合并 | 必须补 Merge Controller；不照搬本地集中合并 |
| 恢复 | Adapter 对未知中断保守处理 | 上游按任务状态推进 | 保留保守策略；工程状态额外对账 |
| 清理 | 现有进程取消机制不等于 Worktree 清理 | Sandcastle 生命周期 | 增加定时 Janitor，默认不强删 |

公开源码核对的重要事实：

- `TaskManager.create_task` 已能接受 workspace、parent_task_id、agent_id、project_id 和授权字段；已有 tasks、runs、notifications 表。不需要新增平行 Task 模型；parent_task_id 不是 GitHub blocker 关系。[S3]
- `Dispatcher` 有可配置并发（默认 10），通过现有队列分配 Run，按任务加锁，统一由 Adapter 执行。[S4] 新的 DAG 调度不能绕过它直接 spawn 进程。
- `CodexAdapter` 启动 `codex exec`，stdin 输入，JSON 事件输出；新会话使用 `--ephemeral`，默认只读、授权后才 workspace-write。其线程 ID 不能直接 resume；未知中断不应盲目重试。该 Adapter 也对 Windows CLI shim 和取消进程树有处理。[S5]
- 现有架构规定默认 Jarvis、显式指定 Codex。Factory 的项目配置可以显式授权其所有开发任务走 Codex；不得全局改变普通秘书路由行为。[S1/S2]
- Sandcastle 官方并行模板是分批规划、并行实现与审查、集中集成；模板包含 Docker 和 Claude Code 配置。这里只参考隔离、异常隔离、规划与循环思想，不要求移植 TypeScript 或安装整个库。[S8]
- Course Video Manager 是 GitHub 标签驱动的工厂参考；其单 Issue 与 PRD 路线不同，PRD 可共用分支，最终合并保留人工操作。不可宣称它已有本项目要求的独立 PR 自主合并闭环。[S9]

## 3. 目标架构：三层而不是三套平台

```mermaid
flowchart TD
    U[Thomas 手机或 Web] --> C[现有 Secretary 入口与 Captain]
    C --> P[Planner 使用 Matt Skills]
    P --> G[GitHub Issues 与依赖]
    G --> S[Factory 就绪调度与对账]
    S --> W[Worktree 管理]
    W --> D[现有 TaskManager 与 Dispatcher]
    D --> A[现有 CodexAdapter]
    A --> R[独立开发与审查 Runs]
    R --> PR[GitHub Pull Requests 与 CI]
    PR --> M[Merge Controller]
    M -->|需要修复或 Rebase| S
    M --> B[目标分支 CI]
    B -->|通过 解锁后继| S
    B -->|整体完成| C
    B --> J[Janitor 定时安全回收]
```

### 3.1 角色职责

| 角色 | 生命周期 | 职责与边界 |
|---|---|---|
| Captain | 每项目持久逻辑身份，按需唤醒 | 对话、计划选择、委派、进度和异常汇报；不持有持续运行槽位，不直接合并 |
| Planner | 按需求运行 | 诊断、原型、spec、tickets；输出验收标准、依赖；经受控工具发布 Issue |
| Developer | 按可执行工单动态分配 | 独立 Worktree、实现、测试、PR、反馈修复、Rebase；禁止直推集成分支 |
| Reviewer | 按 PR 版本唤醒 | 独立上下文审查 diff/规格/测试；输出结构化结论，不得伪造 GitHub 审批 |
| Merge Manager | 逻辑角色；普通程序持续/定时运行 | 监控 PR、CI、排队、校验、合并、熔断；需要语义判断时才召唤 Agent |
| Janitor | 定时普通程序 | 对账、回收已完成资源，异常仅报告；不需要 LLM 做布尔条件判断 |

用户最初描述的五类角色保持不变，Reviewer 是独立质量检查阶段，未必需要一个常驻角色。各角色可在现有 Agent Catalog 中表现为身份或受控 prompt 模板；现有 Codex 顶层默认 profile 限制不得通过虚构 profile ID 绕过。

### 3.2 模块边界（建议，不强制路径）

可在 `app/` 内新增 `factory/` 领域包，遵循现有 import-linter 与 ADR；无需新顶层项目。优先合并过小模块。

- `service`：项目配置、授权、任务意图、Captain 入口、进度汇总。
- `github`：GitHub REST/GraphQL 或本机已登录的 gh 的统一受控网关，处理分页、错误、限流、依赖、Issue/PR/Checks；不得把认证秘密放入 prompt。
- `scheduler`：DAG、状态对账、就绪选择、幂等派发；使用现有 TaskManager/Dispatcher 公共入口。
- `worktrees`：目录/分支生命周期、互斥与清理；支持 Windows。
- `merge`：每 repo+base 分支的串行合并与 post-merge CI 熔断。
- `store`：少量 Factory 数据表/迁移，复用现有 SQLite 基础设施。

不要新增第二套通用 Run 状态机、LLM SDK、Web 管理平台、消息中间件或容器集群。Factory 后台循环使用 FastAPI lifespan 的 start/stop；等待 CI 时不占用模型执行槽，服务中断时靠持久化与远端事实恢复。

## 4. Matt Pocock Skills：直接复用，不复制其提示词体系

安装或发现 https://github.com/mattpocock/skills 的受支持版本，按照其 setup 流程配置 GitHub tracker。记录安装版本、来源、哈希；不要在每次开发中自动下载不经审查的新版本。对照本机 Codex Skills 发现逻辑，验证显式调用能够真正加载 Skill。

推荐流程：

- Captain：chief-of-staff（目前属于 in-progress，先验证，失败则仅以薄角色规则实现其职责）、ask-matt、grill-with-docs（确有需求歧义时）。
- Planner：按需诊断/研究/prototype → to-spec（复杂工作）→ to-tickets。简单 Bug 可直接形成单 Issue，不为使用 Skill 而增加步骤。
- Developer：implement，按需 tdd；Reviewer：code-review；PR 创建优先走受控 GitHub 服务，或使用确认存在的 PR Skill。
- `implement-spec` 可作为调度思想参考，不直接运行其批量集成机制与 Factory 调度并存；否则会出现双重 Worker、双重合并控制。只有证明不争夺调度权且满足独立 PR 约束才可用作实现细节。
- 不把 `ask-matt` 当远程真人咨询；其作用是选择工程方法。不要强行要求每个角色都调用所有 Skills。

`to-tickets` 上游要求先确认拆分和依赖，再发布；Thomas 的预授权放在 Planner 输入、项目策略及审计记录里：

> 按照你推荐的力度拆工单。自行确定粒度、母子关系和真实阻塞关系；无需再次询问粒度。不要机械拆分。拆分必须能够独立实现、测试并安全交付。如果无法确定业务意图或无法让各切片安全集成，先向 Captain 说明阻塞。

如果预授权在已安装版本中仍不能满足 Skill 的显式确认语义，采用单一受控发布步骤，由 Captain 在已授权范围内批准结构化计划，不编辑原版 Skill。上游 `to-tickets` 不负责关闭 parent；Factory 负责最终验收与关闭。若 Skill 自带发布能力，选择由其发布并对账，或输出草稿由统一服务发布，不能两者各发布一次。

## 5. 项目注册、授权与持久化

每个 Factory 项目至少配置：repo_id/owner/name、授权的本地 clone 真实路径、remote、base branch、worktree 根目录、现有 engine/profile、允许的 merge method、required PR/base checks、风险审批规则、工厂启用开关、并发上限及自动合并模式。推荐初始开发并发 2，按验证结果增至 3 或更多；不得突破 Dispatcher 全局容量，保留普通任务与修复任务执行机会。初始 `auto_merge=false`，专用测试仓库验证并由 Thomas 启用后再自动执行；启用后不对普通合格 PR 逐个请求确认。

GitHub 保存工程事实（Issue/PR/依赖/commit/checks），本地 SQLite 保存运行事实（Task/Run/角色/租约/请求与状态）。不要将数据库里的“已完成”覆盖 GitHub 实际状态。建议新增最少映射：

| 实体 | 最低字段 |
|---|---|
| factory_project | project_id、repo_id、clone_path、base_ref、policy、enabled、paused_reason |
| factory_request | request_id、project_id、captain_context_ref、parent_issue（可空）、授权快照、状态、spec 引用 |
| factory_issue | repo_id+issue_number 唯一键、request_id、blockers、task_id、phase、attempt、worktree_id、pr_number |
| factory_worktree | id、repo_id、branch、canonical_path、base_sha、lease_owner、lifecycle |
| factory_merge | repo_id+base_ref、pr_number、expected_head/base_sha、merge_sha、phase、attempt、远端请求标识 |
| factory_events | event_key、类型、时间、对象、结果、重试时间（不存密钥） |

以上为逻辑模型，可复用现有项目/事件表并减少新增表；唯一约束、原子状态转换、幂等键和租约是必需。工程阶段与 Run 状态不同：一个已完成的开发 Run 不代表 Issue 完成；一次修复可以创建后续 Task/Run，保留既有记录，遵守当前终态不可重写规则。

长期 Captain 不必开启持久 Codex Thread：采用现有项目记忆（若可复用）或授权范围内 Markdown/SQLite 知识记录，保存项目身份、决策、活动请求、Issue 链接、待决事项；每次启动注入必要摘要。不要全局删除 `--ephemeral`，它解决既有线程写锁问题。若确需连续会话，作为后续单独 ADR 验证隔离与真实 resume。

## 6. Issue 调度：DAG + 异步滚动派发

### 6.1 结构化计划契约

Planner 输出 request_id、需求摘要、验收标准、是否拆单、tickets（临时 ID、标题、行为、验收、blockers、风险），必要时附潜在改动范围/共享接口提示。校验无环、无自依赖、无未知依赖；父 Issue 仅跟踪整体，不作为默认开发单元。先创建前置 Issue 再发布依赖者；支持 GitHub 原生 blocker 或清晰的可解析引用，但每项目只选一种权威边表示。若读取不全或冲突，禁止按无 blocker 调度。

创建 Issue/PR 等外部副作用使用稳定标记（request/ticket UUID），超时后先查远端再重试。不得用标题模糊匹配直接覆盖人工 Issue。只认明确属于 Factory 的工单（例如 project/request 关联或指定标签），不得扫描并自动接管整个仓库。

### 6.2 就绪判断与执行

```text
ready(issue) = 工单已获授权且未完成
            AND 所有 blockers 已交付并通过目标分支验证
            AND 无该工单的活跃开发/审查/修复租约
            AND 无未处理的已有 PR/分支状态冲突
            AND 项目未暂停
```

周期性协调器获取 GitHub 状态并对账；识别 ready 工单，按可用容量、优先级和稳定顺序创建 Worktree、调用现有 TaskManager 提交 Codex 任务。禁止全部工单都创建进程后原地等待 blocker。即使同属 parent，无依赖也可并行；若共享文件或接口产生明显冲突风险，Planner 记录真实依赖或调度互斥约束。不能为了并行而拆不可独立集成的切片。

依赖完成必须是预期 PR 已 merge 且 base 验证通过（或经人工核验的等价已交付状态）。GitHub 因 `Closes #N` 提前关闭 Issue 的情况下，本地阶段仍可为 VERIFYING_BASE，不能提前解锁。取消/手工 close 未交付的 Issue 不能自动解锁；需明确处置。

示例 A→B/C→D：A 完成并验证后同时派发 B/C；B 的 PR 先合格就先合并，不等 C；C 接近合并时同步新的 base；B/C 均通过 base 验证后才能启动 D。每一工单拥有独立分支与 PR。

### 6.3 状态机（领域状态）

```text
PLANNING → WAITING_DEPENDENCY / READY
READY → CLAIMED → DEVELOPING → PR_OPEN → REVIEWING / WAITING_CI
REVIEWING / WAITING_CI → NEEDS_FIX → DEVELOPING
WAITING_CI → MERGE_READY → NEEDS_REBASE → WAITING_CI
MERGE_READY → MERGING → VERIFYING_BASE → DONE
任意非终态 → BLOCKED / PAUSED / CANCELLED（保留现场）
VERIFYING_BASE 失败 → INTEGRATION_FAILED（分支熔断，禁止继续合并）
DONE → CLEANUP_ELIGIBLE → CLEANED（资源状态，与 DONE 分离）
```

事件只是触发重新读取事实，不能依赖“某个 Agent 回报绿色”。MVP 用 gh/API 按需轮询（建议 30–60 秒，退避与限流），不为 webhook 直接暴露本机 FastAPI；后续可接验证签名的 webhook，并保留定期对账。CI pending 时释放模型槽；任何未知状态不视为成功。

## 7. Worktree 与执行约束

由程序创建受管理 Worktree，不由 Agent 任意指定任意磁盘目录。目标 clone 不得为正在运行应用的代码目录直接 checkout 新分支。推荐使用确定性命名（如 `factory/<request>/<issue>`）与授权根目录下独立路径；示例命令仅说明意图，实际使用参数数组执行，不拼接不可信 shell 字符串：

```bash
git fetch origin
git worktree add -b factory/issue-123 <managed-path> origin/<base>
git worktree list --porcelain
```

检查 clone remote、路径真实归属、git-dir、分支冲突、Windows 路径长度/空格/编码、junction/symlink、共享 Git 元数据写入权限、磁盘容量。若发现已有匹配 Worktree，先对账再决定接管，不能覆盖。所有创建、Rebase、审查写入、删除同一 Worktree 均需要租约或锁。

把 Worktree 真实路径通过现有 Task.workspace 提交，明确 engine=codex，复用现有审批。Codex sandbox 的 workspace-write 不保证能写外部 Git 元数据或联网；必须先在真实 Windows 环境验证 git commit/push、gh、权限、模型网关以及 git Worktree。权限不足由受控 GitHub/Git 操作层执行，或通过现有审批显式授权；禁止全局开启危险 bypass 来解决。

不传生产 .env、不复制真实用户数据、不读取无关目录；本地开发凭据与合并权限尽量隔离，防止不可信 Issue/PR 文本、仓库内容或测试脚本引导 Agent 泄密或直推。Worktree 是代码隔离而非安全沙箱；对不可信仓库默认不自动运行，需要单独的隔离策略。

## 8. PR、独立审查与 Merge Controller（最重要新增模块）

### 8.1 交付要求

每个可独立交付 Issue 一个主要 PR（必要的补充 PR 关联同一 Issue 并显式跟踪）。PR 指向配置的集成分支，包含 Issue 关联、验收结果、测试证据及风险说明。开发完成先本地测试，创建 PR 后由独立 Reviewer Run 审查对应 head SHA。Review 失败、CI 失败或冲突时派发到同工单修复，而不是创建第二个并行写入者。Review 结果与 head SHA 绑定，head 变化重新验证；不得以 AI 文本冒充平台要求的真人审批。

### 8.2 合并规则

每 `(repo_id, base_ref)` 一把可恢复的合并锁；不同项目可各自推进。首次进入队列按 ready 时间/FIFO，跳过等待 CI 或阻塞的 PR，保证不批次等待、不无限重试。合并锁覆盖从最终资格核验到 post-merge base CI 完成，不要在 API 请求返回后就释放给下一个 PR。

伪代码（建议契约）：

```text
if paused or base health not GREEN: stop
candidate = pick_eligible_pr()
with repo_base_lease:
    reconcile any previous uncertain merge
    snapshot = read_live_pr_and_base(candidate)
    verify ownership, open, non-draft, correct base, blockers, review,
           no unresolved mandatory review, permitted merge method
    if head is not based on current base:
        enqueue one rebase run; return without merging
    require all configured required checks succeeded for exact head SHA
    require current-base integration verified and no missing required checks
    reread live base/head, review/check status, repository rules
    if changed: invalidate candidate, retry eligibility later
    merge through server-side protection with expected head SHA
    persist confirmed merge SHA; never treat queued/accepted as merged
    wait and reconcile required base checks for resulting base commit
    if green: mark delivered, unlock dependents and next PR
    else: freeze repo/base; notify Captain; preserve evidence
```

- 对 stale PR 仅在接近合并时 Rebase，而非 main 每次变动都触发全体 Rebase；避免 CI 风暴。用 `git fetch` 和真实基线；必要时 `git rebase origin/<base>`，经开发 Agent 解决冲突，运行测试，按预期旧远端 SHA 使用 `--force-with-lease` 更新**自己的**分支；不得 force push 集成分支。权限或租约不符即停。
- GitHub REST merge 接口或 gh 等价接口须校验 expected head SHA（如 `gh pr merge --match-head-commit`，实际版本先核对）；这一条件只能锁定 head，不能单独消除 base 竞争。启用服务器侧严格 required checks / up-to-date branch protection，若使用官方 merge queue 则必须验证 merge-group CI 并等待真实合并。不要绕过保护。
- 本地锁不能阻止 Thomas、其他机器人或第三方从外部合并。若仓库（尤其个人私有仓库的套餐）不支持所需服务器侧保护，则自动合并必须 fail closed 或仅在明确受控测试环境验证；生产降级为 merge-ready 人工确认，不能声称绝对安全。上线前逐 repo 核实实际 capabilities，而不是假定所有 GitHub 套餐一样。
- 必需 CI 明确配置并核验 SHA、workflow/check 来源；缺失、skipped、neutral、unknown、pending、cancelled、timeout 均不默认视为通过。针对 merge commit/base 触发验证，确认 workflow 对目标分支 push 有覆盖。仅 PR 绿色不等于 main 绿色。
- 若 merge API 超时或返回不确定，先查询 PR 是否已合并、merge SHA 与 base 再继续；不得重复触发合并。若 base 在验证过程中再次被外部更新，进入对账状态，重新验证当前 head 和各已集成变更；无法证明时暂停。
- Main CI 失败时冻结该分支所有自动合并；保留失败日志与 commit；创建/关联修复任务或建议 revert PR（回退也需正常验证及风险授权），不自动 reset/force push。修复通道须明确单次授权或受控 recovery 模式，不允许一般 PR 绕过熔断。CI Green 是工程质量门，不是无缺陷保证。

## 9. Janitor：定时、安全、可审计

建议每 1 小时巡检一次，启动时也对账；初始 dry-run，测试通过后允许删除 Factory 自己创建且满足全部条件的 Worktree。此为建议参数，不是用户指定频率。Janitor 不占 Agent 槽位。

删除前必须同时满足：Factory 所有权匹配；路径在受管理根目录且 canonical path 无逃逸；对应 PR 确认已合并、Issue 已关闭、目标分支验证完成；无 active Run/租约；工作区 clean（包括未跟踪文件、rebase/merge 操作），没有未保存或仅本地可见的提交；确认本地提交与已交付 PR 的 head 对应（squash/rebase merge 不能仅以祖先关系判断）；没有用户手工创建或已接管的资源。条件未知一律保留。

先 `git worktree remove <path>` 非强制移除，再按独立条件删除 Factory 本地分支（默认可以只移除 Worktree，保留分支；禁止自动 `-D`），最后 `git worktree prune` 处理 Git 元数据。Windows 文件占用/权限失败仅记账重试，不强删，不递归删除任意目录。删除远程分支不作为 MVP 必需功能。审计保留删除时间、对象、证据与结果。重复巡检应幂等。

## 10. 重启、权限、异常与可观测性

- 重启先停止新副作用、恢复 DB、确认上次 Run 进程及租约、拉取真实 Issue/PR/branch/checks、对账后再派发。未知副作用先走现有安全审批/人工核对，不能把 ephemeral thread_id 拿来 resume。能确定尚未执行的步骤才可自动重试。
- 所有网络错误、限流、任务失败采用有限次数+退避；建议自动修复最多 3 次（可配置），超限转 BLOCKED 并通知。取消停止后续工作，不承诺回滚已经创建的 Issue/PR/commit。
- 一个项目故障不应阻塞其他项目；单 Worktree 不并发写；每 repo/base 单合并写入者；同一请求重复提交可查到原对象。数据库迁移向后兼容，提供备份与 feature flag 关闭方式。
- Captain 能通过原 UI 接收需求、选择已登记项目、查询阶段/Issue/PR 链接、失败原因、暂停/恢复与取消；不新做复杂看板。父级需求完成时一次性报告：原需求、Issue/PR 列表、验收、base SHA/CI、阻塞与清理状态。普通聊天不得被误触发成代码写任务。
- 权限：普通开发预授权只针对登记 repo/路径与既定风险；涉及认证/密钥、生产部署、重大数据迁移、删除、权限/CI 规则修改、跨仓库写入、重大业务决策等必须升级审批。禁止 Agent 修改 Factory 自己的合并安全规则以放行当前 PR。GitHub token 最小权限，避免将 merge credential 交给 Developer；真实隔离能力不足时必须披露并缩小授权范围。所有日志脱敏。

## 11. 实施顺序与交付门槛（供 to-tickets 拆分，不是固定工单数量）

| 阶段 | 可验证的交付 | 依赖 |
|---|---|---|
| P0 源码审计与原型 | baseline SHA、能力矩阵（实际文件/测试）、Windows Codex + Worktree + gh 最小验证、Skills 探测、仓库保护能力核验、ADR | 无 |
| P1 单 Issue 闭环 | 注册测试项目、Captain/Planner 形成 Issue、受控 Worktree、现有 Dispatcher 调用 Codex、提交 PR、查看状态；暂人工合并 | P0 |
| P2 DAG 与并行 | 真实 blocker、parent 跟踪、动态并发、异步调度、幂等对账；先合格先推进 | P1 |
| P3 质量与自动合并 | 独立 Review、CI 检测、Rebase、head/base 竞态防护、串行合并、base CI 熔断；dry-run 后启用测试仓库 | P2 |
| P4 恢复与清理 | 崩溃重启、重复副作用对账、租约、Janitor dry-run/安全删除、暂停恢复 | P1–P3（基础幂等与锁不得延后） |
| P5 真实试点 | 对 Jarvis 一个低风险 Bug 进行端到端验收，保留证据；先只读/手动合并，确认后启用自动化 | P0–P4 |

建议先完成 P0/P1 的最小纵向切片再逐步增强。P0 确认当前 TaskManager、Dispatcher、permissions、project catalog、生命周期实际接口后决定需要哪些文件；若仓库已实现一部分，直接复用，删掉重复工单。不为“模块数”“Agent 数”或“代码行数”制造工作。禁止通过弱化安全门来加快试点。

## 12. 验收测试（必须有实际证据，不接受仅生成报告）

| ID | 场景 | 通过标准 |
|---|---|---|
| A01 | 普通 Local Dots/Jarvis/Codex 任务 | 既有测试通过、普通默认路由与审批不变 |
| A02 | 单一 Bug | 1 Issue、1 活跃开发 Worktree、关联 PR、完整测试和回报，无重复对象 |
| A03 | 三个独立 Issue | 在并发容量内真正并发；互不污染文件；快 PR 不等待慢 PR |
| A04 | A→B/C→D | 仅 A 开始；A 的 base CI 绿后 B/C；二者完成后 D；手工 close 未交付不解锁 |
| A05 | 环、缺失依赖 | Planner/调度拒绝并清楚报告，不误调度 |
| A06 | PR CI 缺失/失败/取消 | 不合并；有界修复；无无限重试 |
| A07 | stale PR 与冲突 | 仅近合并候选 Rebase；同一 Worktree 单写；新 SHA 必须重新检查 |
| A08 | 多个 PR 同时绿 | 每 base 仅一个合并；上次 base CI 未通过前绝不执行下一次合并 |
| A09 | 合并前外部 base/head 变更 | 旧验证失效、重新对账；缺少安全保护则降级，不绕过 |
| A10 | 合并后 base CI 红 | 熔断、阻塞后继、通知；修复流程受控 |
| A11 | 进程/网络中断 | Issue 创建、PR 创建、merge 返回不确定等均可对账；不重复执行、不使用不可 resume 的 thread |
| A12 | Janitor 安全 | 仅删除符合条件的管理 Worktree；脏目录、未推送、未合并、活跃、未知、外部路径均保留 |
| A13 | 权限/攻击输入 | 未登记项目、路径穿越、恶意 Issue 指令、密钥访问、直推 base 均拒绝或审批 |
| A14 | Windows 实测 | 空格/中文路径、CLI shim、Git 元数据、文件锁、服务退出、重启均正确 |
| A15 | 私有/公开仓库 | 按实际权限和规则配置；不支持保护时明确阻塞/降级 |
| A16 | 自我更新 | 不修改运行中的 checkout、不误删自身目录；升级经独立 PR 与正常部署流程 |

单元测试使用 fake GitHub/CLI、可控 clock；集成测试覆盖真实 Windows git worktree 与 SQLite 重启；端到端使用专门测试 GitHub 仓库和真实 Codex 配置。验收需记录运行命令、退出码、PR/CI URL、SHA 与失败截图/日志（脱敏）；不得把 mock 测试等同真实远端自动合并验证。

## 13. 最终交付清单

- 源码能力核对与 ADR；实际复用/新增/删除项说明及上游版本锁定。
- 项目配置与最小权限操作说明、数据库迁移及回退方式、Factory 开关及暂停/恢复文档。
- Captain/Planner/Developer/Reviewer 的受控调用配置与 Matt Skills 依赖说明；不重复编写上游 SOP。
- 工作流实现及通过的测试；测试仓库完整 Issue/PR/CI 证据，实际自动合并能力的限制清单。
- 更新现有 README / CONTEXT / AGENTS 及必要 ADR，保留历史约束；不随意扩张产品范围。

## 14. 原始资料与源码入口

以下为本次公开核对与实施者需要复查的入口，均以实际 commit 内容为准；上游若复制代码须核实许可证、保留必要声明。未确认许可证的参考项目只借鉴设计或独立实现，不直接复制代码。

- [S1] Local Dots 仓库 / README：https://github.com/newkicar/local_bots
- [S2] 架构纪律与术语：https://github.com/newkicar/local_bots/blob/master/AGENTS.md ；https://github.com/newkicar/local_bots/blob/master/CONTEXT.md
- [S3] TaskManager / SQLite：https://github.com/newkicar/local_bots/blob/master/app/task_manager.py
- [S4] Dispatcher：https://github.com/newkicar/local_bots/blob/master/app/dispatcher.py
- [S5] CodexAdapter：https://github.com/newkicar/local_bots/blob/master/app/adapters/codex.py
- [S6] FastAPI 入口：https://github.com/newkicar/local_bots/blob/master/app/main.py （生命周期实际接入点需本机核对）
- [S7] Matt Skills：https://github.com/mattpocock/skills ；to-tickets：https://github.com/mattpocock/skills/blob/main/skills/engineering/to-tickets/SKILL.md ；chief-of-staff（in-progress）：https://github.com/mattpocock/skills/blob/main/skills/in-progress/chief-of-staff/SKILL.md
- [S8] Sandcastle：https://github.com/mattpocock/sandcastle ；并行模板：https://github.com/mattpocock/sandcastle/blob/main/src/templates/parallel-planner-with-review/main.mts
- [S9] Course Video Manager：https://github.com/mattpocock/course-video-manager ；工厂规范：https://github.com/mattpocock/course-video-manager/blob/main/docs/agents/afk-agent-platform-spec.md
- [S10] GitHub PR 合并接口及 SHA 条件：https://docs.github.com/en/rest/pulls/pulls#merge-a-pull-request
- [S11] 备选参考（不纳入 MVP 依赖）：https://github.com/openai/symphony ；https://github.com/OrchestratorInc/agent-orchestrator

## 15. 决策边界

已确定的产品目标：唯一 Captain 入口、Matt Skills、拆单粒度预授权、GitHub Issue 驱动、动态并发 Worktree、独立 PR、按就绪顺序串行合并、目标分支 CI 验证、定时安全清理、调整现有 Local Dots 而非另起平台。

本文件提出的技术决策：Factory 内置模块、沿用 Codex CLI、GitHub 状态对账、SQLite 增量、轮询优先、程序化 Merge/Janitor、初始并发/重试/清理频率、先 dry-run 和测试仓库、权限不足时降级。均可通过 P0 审计调整具体实现，但不得削弱上述产品目标与安全不变量。尚未验证本机版本、私仓规则、Windows Worktree 权限、当前 Skills 自动调用与持续运行效果；不承诺固定复用率或代码量。所有未完成事项需如实记录。

最终目标：Thomas 反馈问题后，可以离开电脑；Local Dots 在已授权项目中完成分析、工单、开发、审查、合并、验证和回收，遇到真正阻塞才找 Thomas。工程状态由程序管理，软件工程由 Codex + Matt Skills 完成。
