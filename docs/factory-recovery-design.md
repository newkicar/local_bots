# 问题 #34 设计：机器恢复子状态与自主恢复编排（Phase 0 设计基线）

> 基线：master `2bc54d9`。本文固定子状态选型、受控迁移接口、编排/预算/幂等/脱敏
> 设计，作为子工单 A–D 的实施契约；审计依据见 `docs/factory-recovery-audit.md`，
> 决策记录见 `docs/adr/0008-factory-recovery-substates.md`。

## 1. 子状态选型：BLOCKED 场内分区（决策）

**决策：在 BLOCKED 内做子状态分区（`recovery_state` 字段 + 独立子状态机），
不新增 RECOVERING 等顶层主状态机状态。**

论证：

1. **对 CAS 与事件台账的冲击最小**：主状态机 15 态，`_ISSUE_TRANSITIONS`
   （store.py L122-139）全表、`_RECONCILE_STATES`（L135）、dashboard 聚合、
   报告链都以主状态为键；新增顶层状态要全表扩散。子状态把改动圈死在
   BLOCKED 行内部。
2. **保留 BLOCKED 的对外语义**：issue 评论、监控台、外部观察方仍看到
   BLOCKED（终态停放语义不变），恢复子状态是机器内部编排；终态出口
   始终是 WAITING_HUMAN → 人工解除（既有 unblock 通道），符合「人工兜底」
   的 #34 原则。
3. **reconcile 通道可扩展而不改入口**：`reconcile_on_restart` 只迭代在途主态；
   恢复子状态挂在 BLOCKED 行字段上，核对逻辑只需读 `recovery_state`
   决定「续跑 / 中止 / 计预算」，不动 `_RECONCILE_STATES`。

子状态机（仅 BLOCKED 场内）：

```
(BLOCKED 入口) → RECOVERING ⇄ RECOVERY_VERIFYING
                  RECOVERING / RECOVERY_VERIFYING ─(预算耗尽 | 根因 fatal | 验证失败)→ WAITING_HUMAN
                  WAITING_HUMAN ─(人工解除，既有 human_transition 通道)→ 离场（清 recovery 字段）
                  任意子态 ─(重启核对判孤儿且预算耗尽)→ WAITING_HUMAN（fail-closed）
```

迁移规则（全部经 §2 的 `machine_transition` CAS 通道）：

- `RECOVERING`：恢复 attempt 已创建 / 在途（恢复任务绑定）。
- `RECOVERY_VERIFYING`：attempt 完成，验证链（身份复读 / checks_gate /
  熔断器）在跑。
- `WAITING_HUMAN`：升级人工，等面板处置。
- `recovery_budget` 台账（attempts_used / attempts_total / last_attempt_ts /
  last_root_cause）同行动，与 CAS 原子更新，并发写 rowcount 守本。

## 2. 受控迁移通道：machine_transition（human_transition 的机器镜像）

新增 `store.machine_transition(issue_id, *, recovery_state, recovery_fields=None,
reason_rule, idem_key, ...)`：

- 结构与 `human_transition`（L966）同构：WHERE 旧态 CAS + rowcount 守本 +
  `IllegalTransition`；差异在 `actor="machine"`、理由由规则表生成
  （根因 kind + 预算状态 → 受控理由串，不自由文本），审计事件 kind
  记 `machine_transition`，与 `human_transition` 分台账可审计。
- **机器不开 BLOCKED → 主态的迁出**：machine_transition 只做 BLOCKED 场内
  子状态 + 字段更新。机器「恢复」= 创建恢复任务，复用 unblock 重派路由表
  （`_route_redispatch`：dev-retry / dispatch / review-redispatch / ci-redispatch）
  重新驱动既有开发链；任务成功后 issue 经既有主状态机自然前进
  （DEVELOPING → PR_OPEN → …）。
- 不直接开「BLOCKED → DEVELOPING」机器迁出的原因：PR 身份复读门禁
  （L718）、`checks_gate`、`integration_breaker` 均锚定在主态迁移上；
  恢复链必须从既有入口重入，全部安全门才继续生效。

## 3. 恢复编排：根因分类 + 有界恢复循环

新模块 `app/factory/recovery.py`，由 scheduler 轮询周期调用（不造新运行时）：

1. **候选扫描**：主态 BLOCKED 且 `recovery_state ∈ {NULL, RECOVERING}` 且
   预算有余 → 候选。
2. **根因判定（纯函数表，fail-closed，新增于 `failure_classify` 同级模块，可单测）**
   输入 = 入口事件 kind（§2 审计 12 入口）+ 最近 task 错误文本
   （`classify_failure` 既有规则表）+ `GatewayProbe.check()` 状态：

   | 根因 | 判定 | 处置 |
   |---|---|---|
   | `transient-network` | 错误文本 ∋ transient 模式 且 gateway_probe 已恢复 | 可恢复：重试 + 冷却 |
   | `transient-gateway` | 错误文本 ∋ transient 模式 且 gateway_probe 未恢复 | 暂缓：等 probe 通过（带等待预算） |
   | `retry-exhausted` | 入口 kind = task_retry_exhausted | 可恢复：#18 快照「接着做」+ 同线程 resume |
   | `restart-orphan` | reconcile 通道 kind（task-missing / reconcile-fatal 除外） | 可恢复：既有重试链 |
   | `fatal-security` | pr_identity_rejected / task_reconcile_fatal / 致命模式命中 | **永不恢复**：直接 WAITING_HUMAN（ADR-0007） |
   | `unknown` | 无法判定 | **永不机器恢复**：WAITING_HUMAN（fail-closed） |

3. **有界恢复循环**：每 attempt = 一次重派（复用 unblock 路由）+ 等待任务
   终态 + 进入验证（§4）。预算三维：
   - per-issue `attempts_total`（默认 3，与 #19 run 级 cap 语义对齐、计数独立）；
   - 全局并发 cap（恢复任务占用滚动额度，不挤占新 issue 派发）；
   - 根因冷却（同根因 issue 冷却期内不再触发，如 10m）。
   预算耗尽 → WAITING_HUMAN + 报告（复用 `FactoryReporter`）。

## 4. 独立验证与安全续跑（绝不静默）

- 恢复任务成功 ≠ 完成：必须重入既有验证链——
  ① PR 身份复读（L718 的 6 项门禁，原函数复用）；② `checks_gate` CI 判定；
  ③ `integration_breaker` 锁语义（绿 CI 才归还合并锁）。三者全过才把
  issue 交还主状态机正常前进；任一失败 → `RECOVERY_VERIFYING → WAITING_HUMAN`
  + 验证失败报告。
- 验证是「独立」的：验证器不读恢复任务自己的成功标记，只复读远端事实
  （GitHub PR 身份、CI checks、合并锁台账）——与 §6.3 fail-closed 一致：
  机器只信外部复读，不信自己的话。
- 放行通道：三者全过后经 store.machine_release（受控放行，ADR-0008 修订）
  把 issue 交还阻塞前主态并清空恢复台账，常规链从主状态机继续推进
  （redispatch 续跑 PR_OPEN → … → 合并），不新设并行状态机。

## 5. 重启幂等

- 恢复 attempt 全程落库：attempt 创建（idem `recovery-attempt:{issue}:{n}`）、
  子状态迁移、预算扣减均走 `machine_transition` CAS + 幂等键；重启后
  `reconcile_on_restart` 增核对分支：
  - `RECOVERING` 且恢复任务已终态 completed → 推 `RECOVERY_VERIFYING`；
  - 恢复任务 failed/missing 且预算未耗尽 → 记孤儿、按冷却重排；
  - 预算耗尽或根因 fatal/unknown → 直接 `WAITING_HUMAN`。
- 孤儿恢复任务复用 #19 既有台账语义（task_retry 流水计数），不发明新账本。

## 6. 脱敏与审计

- 所有恢复事件/报告走 `redact_secrets`（与既有入口一致，截断 120 字符）；
  恢复理由串只含规则表枚举词，不含原始错误全文。
- `machine_transition` 与 `human_transition` 双台账：机器做了什么、
  人工何时接手，时间线可回放（dashboard timeline 增 recovery 泳道）。

## 7. 呈现与升级（D 子单契约）

- dashboard `issue_detail` / `timeline` 增：`recovery_state`、预算台账、
  恢复历史（attempt 列表：根因/结果/验证结论）、建议动作。
- web 面板在 BLOCKED 卡片增「机器诊断」区（只读）；「解除阻塞」按钮
  语义不变（human_transition），但面板同时呈现机器已尝试内容，避免人工
  重复机器已做的处置。

## 8. 子工单实施契约（A–D 验收基线）

- **A**：`recovery_state` 字段 + `machine_transition` + 子状态迁移规则
  （仅 §1 表列出的边）+ 预算台账持久化 + 重启核对分支骨架。
  验收：CAS 单测覆盖全部允许边与拒绝边；重启核对不超预算。
- **B**：`recovery.py` 编排器 + 根因判定表（§3）+ 有界循环 +
  gateway_probe 前置门。验收：transient 入口预算内自动恢复；
  fatal-security/unknown 永不触发（表驱动单测）。
- **C**：验证链（§4）接 B 的恢复成功事件 + 验证失败升级 + 重启幂等
  收尾（§5）。验收：验证失败 → WAITING_HUMAN；重启后续跑不重复、
  不超预算（e2e 单测）。
- **D**：呈现 + 面板 + 全链路重启 e2e。验收：两条路径
  （自动恢复→合并完成；耗尽→升级人工→一键解除→合并完成）端到端可回放。

## 9. 非目标（本期不做）

- 不自动修代码、不自动改 CI 配置、不自动合 PR（合并仍是受控链
  `merge_controller` 的既有行为）。
 不做跨仓库恢复、不做多机协调。不做恢复策略的 LLM 自由发挥：
  本期根因判定是规则表；「AI 诊断」指机器编排层（诊断任务生成、
  有界重试、独立验证），LLM 诊断报告作为 D 之后的增强项另行开单。
