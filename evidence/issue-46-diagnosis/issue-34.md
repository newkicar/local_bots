# newkicar/local-dots-factory-test#34（clamp）根因诊断

- 台账行：`ISS-b45cec16c3dd`（repo_id=newkicar/local-dots-factory-test，已按
  repo_id+gh_issue_number 反查核对）；request=FRQ-d5144f0b9051；
  现态 `state=BLOCKED`、`recovery_state=WAITING_HUMAN`、
  `attempts_used/total=NULL`、`last_root_cause='fatal-security'`（记录值，非本诊断依据）。
- 工单内容：smoke.py 新增 clamp(x, lo, hi) 纯函数 + __main__ 自测断言。
- GitHub 侧：issue open、无评论；无 factory/issue-34 远端分支、无 PR、
  2026-12-17T14:48Z 后无 CI 运行 → 失败发生在 push 之前。

## 关键事件时间线（factory_event，UTC，result 已脱敏）

| event_id | ts | from→to | 摘要 |
|---|---|---|---|
| 169 | 2026-12-17T22:31:09Z | —→PLANNING | intake（idem `intake-issue:FRQ-d5144f0b9051:34`） |
| 181/182 | 2026-12-17T22:31:46Z | PLANNING→READY | planning_promoted：`no unresolved dependencies` |
| 205 | 2026-12-17T22:31:47Z | READY→CLAIMED | dispatch |
| 208 | 2026-12-17T22:31:48Z | CLAIMED→DEVELOPING | task_created：task=T0fdaebf083eb，run=R89602849bcd4，branch=factory/issue-34，worktree=`<path>` |
| 209 | 2026-12-17T22:31:48Z | CLAIMED→DEVELOPING | issue 主态同步（idem `dispatch-developing`） |
| 235 | 2026-12-17T22:44:19Z | DEVELOPING→BLOCKED | issue 主态落 BLOCKED（idem `task-failed:ISS-b45cec16c3dd:T0fdaebf083eb`） |
| 236 | 2026-12-17T22:44:19Z | DEVELOPING→BLOCKED | **task_failed**，result（脱敏，≤120 字符）：`_core::util: in-flight tool future failed during drain: Fatal error: tool apply_patch invoked with incompatible payload）` |
| 445 | 2026-12-28T00:34:16Z | BLOCKED→WAITING_HUMAN | machine_transition：`actor=machine;rule=root-cause-fatal;target=WAITING_HUMAN`（idem 引用 ev236；核对批次落账，非原始故障现场） |

## 任务级证据（tasks.db 只读，跨表关联 task_created 中的 task_id/run_id）

- task `T0fdaebf083eb`：engine=codex，agent=codex:captain，status=failed，
  writes_authorized=1；run `R89602849bcd4`：attempt=1，origin=submitted，
  22:31:48Z→22:44:19Z（约 12.5 分钟，三者中最长），state=failed。
- `runs.error` 结构（脱敏概述，全文 622 字符不引用）：
  `codex 轮次失败：Reconnecting... 1/5 (stream disconnected before completion: …)`
  `（stderr 尾部：apply_patch invoked with incompatible payload Fatal error ×3，`
  `ERROR 时间戳 22:35:28 / 22:35:37 / 22:35:38Z，来自 codex_core::util 与`
  `codex_core::tools::router）`。
- 归属核验：stderr 尾部三条 ERROR 的时间戳落在本 run 自身窗口
  （22:31:48–22:44:19Z）内，日志属本任务引擎进程；与 #42/#43 时间窗重叠
  系三任务并行执行的巧合，不构成串扰证据。
- side_effects：30 条已记录操作（git/gh 只读探查、pwsh/node_repl 方式写文件），
  无 push、无 PR（与指令「不 push」一致）。
- 与另两单的区别（逐一核实，不套用）：本单为**长会话内重复 fatal**——
  同一 `apply_patch` payload 不兼容错误在会话内至少重复 3 次
  （agent 多次重试工具调用均命中同一致命模式），最终轮次以该 fatal 终结；
  #42/#43 均为短会话首次 fatal 即死。

## 根因判定

- 错误文本同时含瞬时模式（`stream disconnected`、`Reconnecting...`）与致命模式
  （`apply_patch` / `incompatible payload`）。按 `failure_classify.py`
  fail-closed 规则（致命先判，重叠时致命胜）：`classify_failure → fatal`。
- 按 `recovery.py` 根因表（设计 §3）：错误文本命中致命模式 → **`fatal-security`**。
- 判定依据事件：ev236（task_failed 错误文本）+ tasks.db/runs.error 全文互证。
- 结论枚举词：**fatal-security**（codex 引擎 apply_patch payload 与工具 schema
  不兼容，属规则表定义的致命类；非网络/网关瞬时故障，非重试耗尽，非重启孤儿）。

## 可恢复性结论

- **不可机器恢复（规则表明令）**：`fatal-security ∈ RECOVERY_FATAL_CAUSES`
  （store.py），ADR-0007 约束延续 + ADR-0008 决策 3「fatal-security/unknown
  永不机器恢复」；`recovery_tick` 无法接管——`blocked_recovery_action` 对
  WAITING_HUMAN 返回终态子态（先于 fatal 检查），且
  `_RECOVERY_TRANSITIONS["WAITING_HUMAN"]=∅`（机器无迁出边）。
- 现状与规则一致：ev445 已由核对批次执行冻结（rule=root-cause-fatal）；
  `attempts_used/total=NULL`、无任何 recovery_attempt/task_retry 事件——
  冻结通道从不消耗恢复预算。
- **WAITING_HUMAN 为设计终态，需人工决策**。人工处置选项（本诊断不执行）：
  ① 先修引擎侧根因（codex CLI apply_patch payload 兼容性），再经人工
  unblock 重派；② 或直接关闭/重建工单。重复同样派发将再次命中同一 fatal。
