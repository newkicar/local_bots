# newkicar/local-dots-factory-test#42（sumsq）根因诊断

- 台账行：`ISS-0f3cd3a4bb69`（repo_id=newkicar/local-dots-factory-test，已按
  repo_id+gh_issue_number 反查核对）；request=FRQ-d5144f0b9051；
  现态 `state=BLOCKED`、`recovery_state=WAITING_HUMAN`、
  `attempts_used/total=NULL`、`last_root_cause='fatal-security'`（记录值，非本诊断依据）。
- 工单内容：新增 sumsq.py 模块，sumsq(n) 1..n 平方和纯函数 + __main__ 自检断言。
- GitHub 侧：issue open、无评论；无 factory/issue-42 远端分支、无 PR、
  2026-12-17T14:48Z 后无 CI 运行 → 失败发生在 push 之前。

## 关键事件时间线（factory_event，UTC，result 已脱敏）

| event_id | ts | from→to | 摘要 |
|---|---|---|---|
| 177 | 2026-12-17T22:31:25Z | —→PLANNING | intake（idem `intake-issue:FRQ-d5144f0b9051:42`） |
| 197/198 | 2026-12-17T22:31:46Z | PLANNING→READY | planning_promoted：`no unresolved dependencies` |
| 210 | 2026-12-17T22:31:49Z | READY→CLAIMED | dispatch |
| 213 | 2026-12-17T22:31:49Z | CLAIMED→DEVELOPING | task_created：task=Ta86e3d43edde，run=Rc08c1eebd435，branch=factory/issue-42，worktree=`<path>` |
| 214 | 2026-12-17T22:31:49Z | CLAIMED→DEVELOPING | issue 主态同步（idem `dispatch-developing`） |
| 216 | 2026-12-17T22:35:27Z | DEVELOPING→BLOCKED | issue 主态落 BLOCKED（idem `task-failed:ISS-0f3cd3a4bb69:Ta86e3d43edde`） |
| 217 | 2026-12-17T22:35:27Z | DEVELOPING→BLOCKED | **task_failed**，result（脱敏，≤120 字符）：`_core::util: in-flight tool future failed during drain: Fatal error: tool apply_patch invoked with incompatible payload）` |
| 446 | 2026-12-28T00:34:16Z | BLOCKED→WAITING_HUMAN | machine_transition：`actor=machine;rule=root-cause-fatal;target=WAITING_HUMAN`（idem 引用 ev217；核对批次落账，非原始故障现场） |

## 任务级证据（tasks.db 只读，跨表关联 task_created 中的 task_id/run_id）

- task `Ta86e3d43edde`：engine=codex，agent=codex:captain，status=failed，
  writes_authorized=1；run `Rc08c1eebd435`：attempt=1，origin=submitted，
  22:31:50Z→22:35:27Z（约 3.6 分钟），state=failed。
- `runs.error` 结构（脱敏概述，全文 621 字符不引用）：
  `codex 轮次失败：Reconnecting... 1/5 (stream disconnected before completion: …)`
  `（stderr 尾部：22:31:52Z WARN codex_mcp_startup MCP server unavailable`
  `server_name=context7 "startup still pending"；22:33:30Z ERROR tools::router +`
  `codex_core::util：apply_patch invoked with incompatible payload Fatal error，同一时刻 2 条）`。
- 形态：启动约 1.7 分钟后**首次 apply_patch 调用即命中 fatal**，轮次随即终结；
  无重复重试痕迹（与 #34 的长会话重复 fatal 不同）。
- MCP context7 启动告警属瞬时类噪声（可选 MCP 未就绪），非轮次终结错误；
  终结错误是 apply_patch fatal。
- 与另两单的区别：短会话、单次 fatal 即死；前置噪声为 context7 MCP 告警
  （#43 为 tavily 告警 + 派发拒绝，#34 无 MCP 告警但有重复 fatal）。

## 根因判定

- 错误文本同时含瞬时模式（`stream disconnected`、`Reconnecting...`、MCP
  unavailable）与致命模式（`apply_patch` / `incompatible payload`）。按
  `failure_classify.py` fail-closed 规则（致命先判）：`classify_failure → fatal`。
- 按 `recovery.py` 根因表（设计 §3）：错误文本命中致命模式 → **`fatal-security`**。
- 判定依据事件：ev217（task_failed 错误文本）+ tasks.db/runs.error 全文互证。
- 结论枚举词：**fatal-security**（与 #34 同属规则表致命类，但故障形态独立
  核实：本单为首次 fatal 即死，非重复 fatal、非瞬时耗尽）。

## 可恢复性结论

- **不可机器恢复（规则表明令）**：`fatal-security ∈ RECOVERY_FATAL_CAUSES`
  （store.py），ADR-0007/ADR-0008 决策 3；`recovery_tick` 无法接管——
  WAITING_HUMAN 为终态子态（`blocked_recovery_action` 先判），机器无迁出边
  （`_RECOVERY_TRANSITIONS["WAITING_HUMAN"]=∅`）。
- 现状与规则一致：ev446 为核对批次冻结（rule=root-cause-fatal）；
  `attempts_used/total=NULL`、无 recovery_attempt/task_retry 事件。
- **WAITING_HUMAN 为设计终态，需人工决策**。人工处置选项（本诊断不执行）：
  ① 先修引擎侧 apply_patch payload 兼容性根因，再人工 unblock 重派；
  ② 或直接关闭/重建工单。重复同样派发将再次命中同一 fatal。
