# ADR-0008 工厂恢复子状态：BLOCKED 场内分区 + machine_transition 受控通道

## 状态
已定案（2026-12-22，#34 Phase 0；设计基线 `docs/factory-recovery-design.md`，审计 `docs/factory-recovery-audit.md`）

## 背景
#34 要求「AI 自主故障诊断与恢复闭环：BLOCKED 不应默认交给人工」。
现状（master 2bc54d9）：`store.py` L139 中 BLOCKED 在 `_ISSUE_TRANSITIONS`
里零迁出，`ISSUE_TERMINAL_STATES` 含 BLOCKED；唯一出口是人工
`human_transition` + unblock 重派链。12 个 BLOCKED 入口（scheduler.py 盘点，
见审计文档 §2）全部「停放」，机器没有诊断 → 有预算重试 → 独立验证的回路。
需要决定：恢复子状态放哪一层、机器迁移走什么通道、恢复编排如何与既有
#18 快照 / #19 有界重试 / ADR-0007 fail-closed 安全门共存。

## 决策

1. **子状态放在 BLOCKED 场内，不新增顶层主状态**。
   新增 `recovery_state`（RECOVERING / RECOVERY_VERIFYING / WAITING_HUMAN）
   与 `recovery_budget` 台账挂在 BLOCKED 行上。理由：主状态机 15 态的
   迁移表、reconcile 状态集、dashboard 聚合、报告链全部以主态为键，
   顶层新状态冲击面大；BLOCKED 的对外终态语义（人工兜底）保持不变，
   恢复编排是机器内部行为。
2. **机器迁移只开 `machine_transition` 场内通道，不开 BLOCKED → 主态迁出**。
   machine_transition 与 human_transition（store.py L966）同构
   （CAS + rowcount 守本 + 幂等键），但 actor="machine"、理由由规则表
   生成、独立审计台账。机器「恢复」= 创建恢复任务并经 unblock 既有
   重派路由表（dev-retry/dispatch/review-redispatch/ci-redispatch）
   重新驱动开发链；issue 经主状态机既有边前进。PR 身份复读门禁
   （scheduler.py L718）、checks_gate、integration_breaker 因仍锚定
   主态迁移而继续生效，不旁路。
3. **根因判定是规则表，fail-closed，LLM 不自由发挥**。
   输入 = 入口事件 kind + 最近 task 错误文本（复用 `classify_failure`
   规则表）+ `GatewayProbe.check()` 状态；transient 可恢复，
   fatal-security（PR 身份 / reconcile-fatal / 致命模式）与 unknown
   **永不**机器恢复，直接 WAITING_HUMAN（ADR-0007 约束延续）。
4. **预算三维硬约束**：per-issue attempts（默认 3）、全局并发 cap
   （恢复占用滚动额度）、根因冷却；台账持久化同 CAS 原子更新，
   重启不放大。
5. **验证独立于恢复**：恢复任务成功必须重入 PR 身份复读 +
   checks_gate + 熔断器验证，三者全过才交还主状态机；任一失败
   即 WAITING_HUMAN。机器只信外部复读，不信自己的成功标记。

## 影响
- 子工单 A（子状态与持久化）→ B（编排与根因表）∥ C（验证与重启幂等）
  → D（呈现 / 面板 / e2e）；全部验收达成才关闭 #34。
- `store.py` 增 machine_transition + recovery 字段；`reconcile_on_restart`
  增 BLOCKED 行核对分支；dashboard / web 面板增 recovery 泳道。
- 既有 unblock 人工通道行为不变（机器升级 WAITING_HUMAN 后仍走它离场）；
  人工面板新增只读「机器诊断」区。
- 与 ADR-0007 一致：平台能力不可用时安全门由工厂自持，本 ADR 的
  恢复链同样自持（验证器复读远端事实，不假设平台拦截）。

## 修订（#37）

- 新增受控放行通道 `machine_release`（store.py）：机器离开 BLOCKED 的唯一
  受控出口。前置：主态 BLOCKED 且子态 RECOVERY_VERIFYING；放行目标限定
  `RELEASE_RULES["verify-passed"]` 白名单（常规链可继续推进的 9 个主态，
  排除在途/收尾态 MERGING、VERIFYING_BASE 与全部终态）；恢复台账 5 列同步
  清空（与人工迁出同语义）；CAS + 幂等键，独立台账 kind=machine_release。
- 理由：§6.3「BLOCKED 为终态」原本只有人工 unblock 能打破；#37 恢复验证
  通过后 Issue 须回到主态续跑（验收①），此变更由 #34「如需变更既有状态机
  不变量，记录 ADR 并同步文档/测试」授权。
- fail-closed 决策：验证链依赖不可用（merges/gateway 未注入、PR 复读失败、
  required_checks 未配置）时直接升级 WAITING_HUMAN，不做投机放行；CI
  pending/missing/nonpass 留 RECOVERY_VERIFYING 下轮复核（不耗预算）。
- 验证不写 recovery_attempt、不增 attempts_used：验证是复读不是重试，不占
  恢复预算；重启幂等由 reconcile 台账核对与 machine_release 幂等键兜底。
