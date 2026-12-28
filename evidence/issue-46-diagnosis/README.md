# Issue #46 子单 E：三个既有阻塞 issue 根因诊断（证据索引）

> 诊断日期：2026-12-28（UTC）。诊断 Agent 只读作业：台账 DB 一律 `mode=ro` URI 连接，
> 未写主仓任何文件、未手改数据库、未人工驱动恢复、未调用 unblock/迁出接口。
> 对应总工单：newkicar/local_bots#46「### 2. 三个既有阻塞 issue 诊断」。

## 对象

测试工厂仓库 `newkicar/local-dots-factory-test` 三个 BLOCKED issue（同一请求
FRQ-d5144f0b9051，2026-12-17T22:29Z intake，planner=T19699a19a3b1）：

| gh issue | 内容 | issue_id | 诊断文档 |
|---|---|---|---|
| #34 | smoke.py clamp 区间钳制 | ISS-b45cec16c3dd | [issue-34.md](issue-34.md) |
| #42 | sumsq.py 平方和模块 | ISS-0f3cd3a4bb69 | [issue-42.md](issue-42.md) |
| #43 | pow2.py ipow2 模块 | ISS-581d4e9b5ae9 | [issue-43.md](issue-43.md) |

台账行核对（factory_issue，按 repo_id + gh_issue_number 反查确认）：三行
`state=BLOCKED`、`recovery_state=WAITING_HUMAN`、`attempts_used/total=NULL`、
`last_root_cause='fatal-security'`、`updated_at≈2026-12-28T00:34:16Z`。
`repo_id` 均为 `newkicar/local-dots-factory-test`，与预期一致。

## 方法（台账口径）

1. **数据源（全部只读）**：
   - 主台账 `data/factory.db`：`sqlite3.connect("file:...factory.db?mode=ro", uri=True)`；
     表 `factory_issue` / `factory_event` / `factory_request` / `factory_worktree` /
     `factory_lease` / `factory_merge`。
   - 任务明细 `data/tasks.db`：同法只读；表 `tasks` / `runs`（factory_event.object_id
     指向 issue，任务级错误全文与 side_effects 经 task_created 事件里的
     task_id/run_id 跨表关联）。
2. **事件时间线**：逐 issue 取 `factory_event where object_id=<ISS-*>` 全量
   （2026-12-17 原始故障事件 + 2026-12-28 机器核对批次），并核对
   `tasks.error` / `runs.error` 全文与 side_effects 计数。
3. **根因判定**：用规则表 `app/factory/failure_classify.py::classify_failure`
   （致命先判、fail-closed）对每条 task_failed 错误文本独立判定，再按
   `docs/factory-recovery-design.md` §3 / `app/factory/recovery.py` 根因表
   （致命模式命中 → `fatal-security`）映射枚举词；**不照抄台账
   `last_root_cause` 记录值**（该值由 2026-12-28T00:34 核对批次写入，
   非原始故障现场，见下「批次澄清」）。
4. **可恢复性**：按 `docs/adr/0008-factory-recovery-substates.md` 决策 3 与
   `store.py::RECOVERY_FATAL_CAUSES`（fatal-security/unknown 永不机器恢复）、
   `_RECOVERY_TRANSITIONS["WAITING_HUMAN"]=∅`（机器无迁出边）判定；
   只记录判断，不人工触发恢复。
5. **GitHub 侧只读核验**：`gh issue view 34/42/43`（含 comments，均无评论）、
   `gh pr list --state all`（无 factory/issue-34/42/43 对应 PR）、
   `git ls-remote --heads`（远端无 factory/issue-34/42/43 分支）、
   `gh run list`（2026-12-17T14:48Z 后无任何 CI 运行）→ 三任务均失败于
   push 之前，无远端残留。

## 结论速览

| issue | 根因枚举词 | 判定依据（事件） | 可恢复性 |
|---|---|---|---|
| #34 | `fatal-security` | ev236 task_failed：错误文本命中致命模式 `apply_patch…incompatible payload`（stderr 尾部同一 fatal 重复 3 次，run 长 12.5 分钟） | 不可机器恢复（规则表明令）；WAITING_HUMAN 为设计终态，需人工决策 |
| #42 | `fatal-security` | ev217 task_failed：同类致命模式命中（单次 fatal，run 3.6 分钟，死于首次 fatal） | 同上 |
| #43 | `fatal-security` | ev225 task_failed：同类致命模式命中（单次 fatal，run 2.7 分钟，死于首次 fatal；另有 ev215 dispatch_refused 仅为派发背压，非故障原因） | 同上 |

三个 issue 的**终局错误类别相同**（codex 引擎 `apply_patch` payload 不兼容 →
规则表致命模式），但**故障形态逐一核实、并不相同**（#34 为长会话内重复 fatal；
#42/#43 为短会话首次 fatal 即死；前置噪声各异：#42 有 MCP context7 启动告警、
#43 有 MCP tavily 启动告警与一次派发拒绝）——符合 #46「不得假设为同一原因」
的核验要求：结论来自各自事件链，而非批量套用。

## 批次澄清（2026-12-28T00:34 集中迁移）

三行 `machine_transition`（ev445/446/447，`rule=root-cause-fatal`，idem_key
分别引用 ev236/ev217/ev225）由 2026-12-28T00:34:16Z 的恢复核对批次写入
（同批次覆盖全部 BLOCKED 行，updated_at 聚集在 00:34:13–16Z）。该批次是把
既有 task_failed 证据按规则表落账的**核对动作**，不是原始故障现场；原始故障
发生于 2026-12-17T22:35–22:44Z。台账 `last_root_cause='fatal-security'`
经独立复核与事件证据一致，但记录时间晚于故障 10 天，本诊断不以该字段为依据。

`attempts_used/attempts_total=NULL` 与规则一致：致命根因走冻结通道
（`recovery.py::_freeze_fatal`），从不消耗恢复预算，也无任何
recovery_attempt/task_retry 事件（逐 issue 事件种类核对确认）。

## 脱敏纪律（docs/factory-recovery-design.md §6）

- 所有引用错误文本截断至 ≤120 字符，仅保留枚举词与结构性事实；
- 绝对路径（worktree/工作区）一律以 `<path>` 代替；
- 源行中未发现凭据/令牌；`events_export.json` 为脱敏后导出。

## 文件清单

- `README.md`（本文件：索引 + 方法 + 口径）
- `issue-34.md` / `issue-42.md` / `issue-43.md`：逐 issue 时间线、根因、可恢复性
- `events_export.json`：三个 issue 相关 factory_event 的脱敏导出
  （28 条 issue 事件 + 6 条关联 worktree 事件 + 台账行快照）
