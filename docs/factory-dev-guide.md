# 软件工厂 · 开发阶段指南

> 写给开发者和 Agent。用户指南在 `README.md` 第 9 章。
> 设计基线：仓库根 `Local_Dots_Software_Factory_Implementation_Handoff_V1.0.md`。

## 状态

- 已完成：工单 T01–T24，全部 Status: done（`docs/agents/issue-tracker.md` 约定，本地票面在
  `.scratch/software-factory/issues/`，不入库）。
  - T17/T18：测试仓库端到端试点（issue #9 → PR #10）+ Windows 非提权单一可写根。
  - T19：FactoryScheduler 接入 Local Dots 服务生命周期（调度循环 + 重启 reconcile，30s 限时）。
  - T20：intake 统一入口——Secretary 自然语言对话与 `POST /api/factory/intake` 共用
    同一个 IntakeService；启动 `recover()`、循环 `retry_pending()` 恢复与补建。
  - T21：按仓库 auto_merge / auto_clean 开关（默认关，fail-closed）。
  - T22：FactoryReporter——终态结果回推来源 Secretary 对话。
  - T23：E2E ① 测试仓库验收（单 issue、独立并行、依赖 Blocker、CI 失败、Review 失败、
    rebase 冲突、重启恢复、主分支熔断、安全清理；证据 `.scratch/software-factory/evidence/e2e-01/`）。
  - T24：E2E ② 真实 Jarvis bug 验收——Secretary 自然语言 → issue #227 → PR #232 →
    合并 → 主分支验证 → 汇报回对话 → janitor 清理（终态 CLEANED）；
    证据 `evidence/e2e-02/`（入仓，19 文件含 INDEX.md）。
- 网页：只读监控面板（状态总览 + 熔断解除 + janitor 手动确认）。
  派发与合并不在页面操作；任务发起入口是 Secretary 自然语言对话（工厂面板仅监控/控制）。

## 模块职责

- `app/factory/store.py` 状态层：SQLite 七表（项目/请求/issue/worktree/合并台账/事件/租约）；
  issue 状态机带 CAS 原子迁移 + 幂等键，重启不重复执行。
- `app/factory/github.py` GitHub 网关：包 `gh` CLI，密钥脱敏；读 PR 失败 fail-closed 拒合并。
  create_pr / create_issue 解析 stdout 中的 URL（真实 gh 2.106.0 无 `--json` 旗标，`6bdb287`）；
  解析失败 fail-closed。
- `app/factory/worktrees.py` Worktree 管理：一 issue 一个独立 git worktree；路径冲突 + 单写者保护。
- `app/factory/intake.py` intake（T20）：请求 → planner 任务 → 批量建 issue 的统一入口。
  planner 为只读 codex 任务（`codex:planner`）：按复杂度选用 Matt Pocock 原版 skills
  （简单任务可单 issue；不确定流程用 ask-matt，需要原型用 prototype），产出结构化 plan JSON；
  schema 不合法 → plan_failed（fail-closed），不建 issue。planner 只读沙箱不能调 gh，
  服务端预取 open issues 快照随工作单注入（T23）；预取失败 fail-closed。
  submit 挂接段持锁串行；重启 `recover()` 核对未完成请求，调度循环 `retry_pending()` 补建。
- `app/factory/dependency.py` 依赖门（T09）：issue 就绪前校验依赖 DAG；
  环检测 + 缺失引用 fail-closed（`validate_dag`）。
- `app/factory/scheduler.py` 调度器：就绪四项判定（开关/依赖/状态/base CI）→ 派发 → 一 issue 一 PR；
  滚动并发不超过 2（默认），任务完成自动补位。
  T18：`compute_sandbox_root`（clone 与 worktree_root 的 LCA，大小写不敏感；跨盘退化到
  worktree_root，fail-closed）在 dev/review/retry 派发时注入 sandbox_root；tasks 表新增
  `sandbox_root` 列；路径计算固定在 ntpath 规范域，与宿主 OS 无关（`f657733`）。
  T24 Gap-2：首评 head 缺失（issue 在 WAITING_CI 但从未有过被接受的评审，last_head=None）
  且 PR head 可读时，自动派发首次独立评审，不再按 head-unmoved 跳过；
  幂等键 `review-redispatched:{issue}:{pr}:{head}`，不重复派发。
- `app/factory/rebase.py` rebase 控制器（T14）：近合并 rebase（MERGE_READY → NEEDS_REBASE →
  WAITING_CI / BLOCKED）。冲突：`git rebase --abort` 复原现场，issue → BLOCKED +
  rebase_conflict 事件（人工桥接后重试）。成功：issue → WAITING_CI + rebase_pushed；
  新 SHA 必须重跑 CI（A07）。全程持租约，冲突不静默。
- `app/factory/integration_breaker.py` 主分支熔断（T13）：主分支验证失败置熔断
  （`integration_breaker_set`，该仓库停止派发）；人工 `clear_breaker` 记
  `integration_breaker_cleared`（含 actor），幂等键按周期感知。
- `app/factory/reporting.py` 汇报器（T22）：FactoryReporter 把仓库终态事件
  （merged / base_verified / 熔断 / 清理）回推来源 Secretary 对话。
  仅对"经 intake 创建且请求带 conversation_id"的 issue 回推；面板创建（无对话绑定）
  只记账不推对话。报告前先写 factory_event 账本（kind=factory_report，幂等键），
  复用 ConversationStore.append_message(role="report") + SSEHub publish；不引入新中间件。
- `app/factory/merge_controller.py` 合并控制器：独立评审任务（另起 Codex 线程，非开发线程自查）；
  verdict 必须与 head SHA 匹配才合并；同 (仓库, 目标分支) 串行锁；合并后重读核实，异常记事件。
  合并后确认接受真实 gh 形状 `state=closed + merged=true`（`30ca914`）；
  人工决策走 human_transition 审计通道。
- `app/factory/janitor.py` janitor：默认 dry-run；9 项安全条件全过 + 显式 confirm 才删
  worktree，分支另需 delete_branches；删除失败不推进状态，记事件流水待重试；
  启动扫描恒 dry-run；周期循环默认 dry-run，按仓库 auto_clean=True 时切实删
  （9 项门禁不变，删除失败记 cleanup-pending，不无限重试）；路径判定固定在
  ntpath 规范域（`f657733`）。

## 服务生命周期集成（现阶段用法）

T19 起，工厂由 `create_app` lifespan 装配，服务随 Local Dots 启停；库级调用现仅测试使用。

- `ld_factory_scheduler_enabled`（默认 True）：工厂调度循环。
  启动先 `scheduler.reconcile_on_restart()`（30s 限时，失败不阻断启动）+
  `intake.recover()`（重启核对未完成请求）；循环每
  `ld_factory_scheduler_interval_s`（默认 300s）：按仓库 `enabled` 旗标
  `intake.retry_pending()` 补建 + 轮询就绪 issue 派发与在飞补位。
- `ld_factory_janitor_enabled`（默认 True）：janitor 循环。
  启动对每个仓库 dry-run 扫描（单仓 30s 限时，失败跳过该仓）；周期循环每
  `ld_factory_janitor_interval_s`（默认 3600s）：仓库 `auto_clean=True` 切实删
  （confirm=True，9 项门禁不变），否则 dry-run。
- 统一入口：`IntakeService` 同时注入 Secretary（`set_factory_intake`）与
  `POST /api/factory/intake`（202）。工厂面板只做监控/控制，不是唯一任务入口。
- 数据库：`settings.factory_db_path`（默认 `data/factory.db`）。
  状态、幂等、租约全部走现有 SQLite store；不新增运行时或消息中间件。

API：`GET /api/factory/status`（面板数据源）、`POST /api/factory/breaker/clear`、
`POST /api/factory/intake`、`POST /api/factory/janitor`（显式 confirm 才实删）。

## 手工 / 库级调用（测试场景）

前置条件：
1. `gh` CLI 已登录且可用（`gh auth status`）
2. 已注册测试仓库（工单 03 的 test-repo，证据在 `.scratch/software-factory/`）
3. mimo2codex 模型网关在跑（codex 引擎依赖它）

最小组装（模式与 `tests/test_factory_scheduler.py` 一致）：

```python
from app.factory.store import FactoryStore
from app.factory.github import GitHubGateway
from app.factory.worktrees import WorktreeManager
from app.factory.scheduler import FactoryScheduler

store = FactoryStore("data/factory.db")
gw = GitHubGateway()      # 默认走系统 gh CLI
wtm = WorktreeManager(store)
sched = FactoryScheduler(store, gw, wtm, task_manager)   # task_manager 为平台 TaskManager

await store.set_feature_flags("owner/repo", enabled=True)   # 工厂总开关，默认关闭

while True:
    for evt in await sched.poll():        # 轮询推进：就绪 issue 派发 + 在飞任务补位
        ...                                # 把事件接到你的任务回调
# 开发任务完成 → 自动推分支开 PR：
await sched.finish_dev_task(issue_id, task_id)
# 评审任务完成 → 走合并控制器（head 锁定 + 串行合并）：
await sched.finish_review_task(review_task_id)
```

（示例省略 async 循环与异常分支，以测试文件为准。）

Windows 非提权本机跑试点时（T17/T18 的配置），调度器自动为 dev/review 任务注入单一可写根，
无需手工操作；T18 试点（issue #9 → PR #10，25 事件账本）零 driver 桥接走完全链路。

验证流水线健康：

```powershell
python -m pytest tests/test_factory_scheduler.py tests/test_factory_merge_controller.py -q
```

## 安全

- 工厂默认关闭（feature flag），不影响第 1–8 章的普通任务流程。
- Codex/Jarvis 引擎只在任务授权的 workspace 内读写/执行。
- Windows 非提权模式：dev/review 任务限定在单一可写根（sandbox_root；跨盘退化到 worktree_root，
  fail-closed 不放宽安全基线），引擎子代理只在该根内执行。
- 读 PR / 合并异常 fail-closed：记事件并拒绝合并，不静默放行。
- 合并前重新核对：最新 Base、Head SHA、独立评审结论、规定的 CI 检查（含 rebase 后新 SHA
  重跑 CI）。不绕过独立 Reviewer、CI、Merge Controller 与 janitor 门禁。
- auto_merge / auto_clean 按仓库授权、默认关；janitor 9 项门禁 fail-closed（任一条件缺失
  或未知 → kept，不删）。
- **仓库键不变式**：合并台账与桥接记录一律按项目全名 `repo_id`（如
  `newkicar/truly-jarvis`）登记；短名键视为登记错误。T24 期间 2 行台账因短名键
  导致 janitor merged-verified 门禁读不到台账而 fail-closed 持有；修正为数据重登记
  （D1），代码未改。详见 `evidence/e2e-02/INDEX.md`。
- 人工桥接必须如实记录（幂等键 + actor + 原因），遇安全门禁暂停，不得为完成验收绕过。

## 证据

- E2E ①（T23 测试仓库）：`.scratch/software-factory/evidence/e2e-01/`（本地文件，不入库）。
- E2E ②（T24 真实 Jarvis bug）：`evidence/e2e-02/`（入仓，19 文件含 INDEX.md；
  与 PR #232 台账可交叉复核）。
- 工单票面：`.scratch/software-factory/issues/`（本地文件，不入库）。
