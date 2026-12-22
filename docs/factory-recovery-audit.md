# 问题 #34 Phase 0：AI 自主故障诊断与恢复闭环 —— 现状审计

> #34「建立 AI 自主故障诊断与恢复闭环：BLOCKED 不应默认交给人工」的 Phase 0 交付物一：
> BLOCKED 全入口盘点 + 能力复用/缺口映射 + 子工单拆分。
> 基线：master `2bc54d9`（#33 监控台已合入）。docs-only，无代码变更；设计基线见
> `docs/factory-recovery-design.md`，决策记录见 `docs/adr/0008-factory-recovery-substates.md`。
> 文中行号相对 `2bc54d9`，仅作证据锚点，实施时以实读为准。

## 1. 现状：BLOCKED 为何是终态

`app/factory/store.py` L139：`_ISSUE_TRANSITIONS["BLOCKED"] = frozenset()` —— 零机器迁出；
L146-147：`ISSUE_TERMINAL_STATES = {BLOCKED, CANCELLED, INTEGRATION_FAILED, CLEANED}`。

唯一迁出是人工通道 `human_transition`（`store.py` L966；`unblock.py` UnblockService：
actor=web-ui、强制人工理由、可选 redispatch 复用调度器既有重试链；`web/app.js` L798-815
为人工解除面板）。这是 §6.3「BLOCKED 停放交人工」的 fail-closed 设计：方向正确，
但把所有失败（含网关抖动、网络闪断）都终止在人工，机器没有
「诊断 → 有预算重试 → 独立验证 → 恢复 / 升级人工」的闭环。

## 2. BLOCKED 全入口盘点（`app/factory/scheduler.py`，完整）

| # | 入口（行号） | 事件 kind（幂等键前缀） | 前态 → BLOCKED | 触发含义 | 默认根因倾向 |
|---|---|---|---|---|---|
| 1 | L477 worktree 创建失败 | `worktree_failed`（`worktree-failed:{issue}`） | CLAIMED | worktree create/checkout `WorktreeError` | fatal（本地文件系统/锁） |
| 2 | L718 PR 身份复读失败 | `pr_identity_rejected`（`pr-identity:{issue}:{task}`） | PR_OPEN | 身份 6 项（仓库归属/state/head.ref/拒 fork/base.ref/head.sha）任一不过 | fatal（安全门禁，**永不**自动恢复） |
| 3 | L752 push 失败 | `push_failed`（`push-failed:{issue}:{task}`） | DEVELOPING | `git push` 远端失败 | transient（网络）或 fatal（凭据/权限） |
| 4 | L779 开 PR 失败 | `pr_failed`（`pr-failed:{issue}:{task}`） | PR_OPEN | `gh pr create`/`find_open_pr` `GhError` | transient（API 抖动）或 fatal（auth） |
| 5 | L923 核对 PR 编号缺失 | `pr_missing`（`pr-missing:{issue}`） | 在途态 | 无法复读 PR 编号 | unknown（数据完整性） |
| 6 | L984 评审任务失败 | `review_task_failed`（`review-task-failed:{issue}`） | REVIEWING | 评审任务 failed | 按 `classify_failure` 判定 |
| 7 | L1111 开发任务 fatal/unknown | `task_failed`（`task-failed:{issue}:{task}`） | DEVELOPING | `classify_failure` ∉ transient（fatal 或 unknown 均 fail-closed 停放） | fatal/unknown |
| 8 | L1147 / L1363 重试耗尽 | `task_retry_exhausted`（`task-retry-exhausted:{issue}`） | DEVELOPING | #19 有界重试 cap=3 × backoff 30s/2m/10m 耗尽（live 通道与重启孤儿通道共用） | transient 耗尽（**最高价值恢复对象**） |
| 9 | L1315 开发任务不可读 | `task_missing`（`task-missing:{issue}`） | 在途态 | 重启后 task 记录缺失 | unknown（数据完整性） |
| 10 | L1331 核对 fatal | `task_reconcile_fatal`（`task-reconcile-fatal:{issue}`） | 在途态 | 孤儿任务前置失败文本 `reconcile_action=fatal` | fatal |
| 11 | L1524 评审任务缺失 | `task_missing`（`review-task-missing:{issue}`） | REVIEWING | 评审任务记录缺失 | unknown |
| 12 | L1555 PR 编号缺失 | `task_missing`（`pr-number-missing:{issue}`） | REVIEWING | 无法读取 PR 编号，评审重派暂缓 | unknown |

补充：重启核对入口 `reconcile_on_restart`（L1280，遍历 `_RECONCILE_STATES`
（L135：CLAIMED/DEVELOPING/PR_OPEN/REVIEWING））是入口 5/9/10/11/12 的编排者；
所有 fail-closed 停放统一经 `_block_issue`（L1571）：`transition_issue` CAS +
独立审计事件 + 幂等键去重，迁移被拒只留事件不报错。

关键观察：

1. **全部入口都是「状态停放」**：只写状态机与审计事件，没有根因诊断、
   没有机器有界重试、没有恢复后验证回路。
2. **入口 8（retry-exhausted）是最高价值恢复对象**：瞬时失败已经历 run 级
   3 次重试（每次 #18 快照「接着做」+ 同线程 resume），耗尽后停放人工
   成本最高，正是机器恢复编排层应插入的位置。
3. **入口 2/10 必须永远保持 fail-closed**：PR 身份门禁（ADR-0007）与
   fatal 安全模式不得被自动恢复放开；入口 9/11/12 的 unknown 数据完整性
   缺失同样不得机器臆测修复。
4. 入口 1/3/4/5/6/8/11 的根因多为可判定的 transient（网络/API 抖动、重启孤儿），
   可由 `classify_failure`（规则表复用）+ `GatewayProbe.check`（根因信号）分类处置。

## 3. 能力复用清单（现有、直接复用，不新造）

| 能力 | 位置 | 在恢复闭环中的角色 |
|---|---|---|
| 失败三分类 + 有界重试规则 | `failure_classify.py`（#19）：`classify_failure` 纯函数表（fatal 先判、fail-closed）、`DEFAULT_RETRY_CAP=3`、`DEFAULT_RETRY_BACKOFF_S=(30,120,600)`、`reconcile_action` | 机器恢复层根因分类引擎；恢复重试的 cap/backoff 规则直接复用 |
| worktree 进度快照 | `retry_snapshot.py`（#18）：`build_worktree_snapshot` / `snapshot_status` / `render_retry_instruction` | 恢复重试「接着做」指令注入（内容层幂等，避免重做已完成提交） |
| 重启核对通道 | `scheduler.reconcile_on_restart`（L1280）+ `_RECONCILE_STATES`（L135） | 恢复编排的在途/孤儿检测入口；恢复子状态纳入其核对范围 |
| 重派既有链 | `unblock.py::_route_redispatch`：dev-retry / dispatch / review-redispatch / ci-redispatch 四链路由 | 机器恢复重派复用同一张路由表，差异仅 actor=machine + 机器生成理由 |
| 网关存活探测 | `gateway_probe.py`：`GatewayProbe.check/run_cycle` + 恢复 hook | transient 根因信号：网关类恢复重试以 probe 通过为前置门 |
| 集成熔断器 | `integration_breaker.py`（T13）：绿 CI 归还合并锁 + 终态报告 | 恢复编排必须继承其锁语义，不旁路合并锁 |
| 端到端监控台 | `dashboard.py`（#14/#33）：`snapshot` / `issue_detail` / `timeline` | 恢复子状态、预算、升级人工的呈现面（面板与时间线） |
| 终态报告 | `reporting.py` `FactoryReporter.report_issue` | 恢复失败 / 升级人工时复用既有报告链 |
| CAS + 幂等键 + 事件台账 | `store.py`：`transition_issue`（L733）/ `append_event` / `human_transition`（L966） | 子状态迁移与机器迁移全部 CAS + 幂等键落库，重启核对才成立 |
| 现场清理 | `janitor.py`（440 行） | 恢复重试遗留 worktree/分支的既有清理 |
| rebase / 校验 / 合并 | `rebase.py` / `pr_verify.py` / `merge_controller.py` / `checks_gate.py` | 恢复成功后的既有下游链，不改动 |

## 4. 缺口清单（需要新建）

1. **恢复子状态机与受控迁移通道**：BLOCKED 零机器迁出，需要
   `machine_transition`（actor=machine、规则表生成理由、预算守门、幂等键），
   以及 BLOCKED 内 `RECOVERING / RECOVERY_VERIFYING / WAITING_HUMAN` 子状态
   与迁移规则（选型论证见设计文档 §1、ADR-0008）。
2. **blocked 根因分类器**：入口事件 result 只有截断 120 字符；机器层需读
   「入口 kind + 最近 task 错误文本 + gateway_probe 状态」产出根因判定
   （transient/fatal/unknown），并据此决定「可恢复 / 永久 fail-closed / 升级人工」。
3. **恢复编排器**：「attempt N / budget M」有界恢复循环（per-issue 预算 +
   全局 cap + 根因冷却），恢复重试复用 #18 快照 + 同线程 resume + unblock
   重派路由表；耗尽即升级 WAITING_HUMAN。
4. **独立验证与安全续跑**：恢复成功必须重入既有安全门
   （PR 身份复读 L718 链路、`checks_gate`、`integration_breaker`）才回归
   主状态机；验证失败即升级 WAITING_HUMAN，绝不静默续跑。
5. **重启幂等**：恢复在途（RECOVERING / RECOVERY_VERIFYING）必须纳入
   `reconcile_on_restart` 核对；孤儿恢复 attempt 按既有台账判定、不得超预算。
6. **升级呈现**：dashboard + web 面板呈现机器诊断、预算消耗、恢复历史、
   建议动作；人工一键解除复用 unblock 通道（actor=machine→人工 交接留痕）。

## 5. 子工单拆分与依赖

| 子 issue | 内容 | 依赖 | 验收要点 |
|---|---|---|---|
| A 机器恢复子状态与持久化 | 子状态机 + `machine_transition` 受控通道 + 预算/幂等 + 重启核对扩展 | 无（最先落） | CAS 单测：仅允许的子迁移；重启核对不超预算 |
| B AI 诊断任务生成与 Recovery 编排 | 根因分类 + 有界恢复循环（快照复用/重派既有链/gateway_probe 前置门） | A | transient 入口可在预算内自动恢复；fatal/unknown 永不放开 |
| C 独立验证与安全续跑 | 恢复成功验证链（身份复读/CI 门/熔断器）+ 验证失败升级 + 重启幂等 | A、B（验证接 B 的入口） | 验证失败 → WAITING_HUMAN；重启后续跑不重复、不超预算 |
| D 升级呈现 / 面板 / 重启幂等 e2e | 监控台与 web 面板机器诊断呈现 + 一键解除 + 全链路重启 e2e | A+B+C | 验收 e2e：失败 → 自动恢复 → 验证 → 合并完成 / 升级人工两条路径 |

执行顺序：A 串行先行；B ∥ C 并行（C 仅验证链部分可与 B 并行，入口接线在 B 后）；
D 收尾。PR 策略：每子 issue 独立 PR，`Fixes #子单` + `Refs #34`；
全部子单验收达成后才关闭 #34。

## 6. 安全红线（所有子工单硬约束，不改动现有纪律）

- ADR-0007 fail-closed：PR 身份门禁、fatal 安全模式、unknown 数据完整性缺失
  **永不**由机器恢复放开。
- 权限由 Python 服务端 + Windows 账户强制，不靠 prompt；恢复重试只在任务级
  workspace 内执行，不新增目录授权。
- API 密钥、Codex 凭据、mimo2codex 端口一律不回环外；恢复事件与报告统一
  `redact_secrets` 脱敏。
- 预算是机器侧硬约束（per-issue attempts、全局 cap、根因冷却），预算台账
  持久化，重启不放大。
