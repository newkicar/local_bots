# newkicar/local-dots-factory-test#43（ipow2/pow2）根因诊断

- 台账行：`ISS-581d4e9b5ae9`（repo_id=newkicar/local-dots-factory-test，已按
  repo_id+gh_issue_number 反查核对）；request=FRQ-d5144f0b9051；
  现态 `state=BLOCKED`、`recovery_state=WAITING_HUMAN`、
  `attempts_used/total=NULL`、`last_root_cause='fatal-security'`（记录值，非本诊断依据）。
- 工单内容：新增 pow2.py 模块，ipow2(n) 返回 2 的 n 次方纯函数 + __main__ 自测断言。
- GitHub 侧：issue open、无评论；无 factory/issue-43 远端分支、无 PR、
  2026-12-17T14:48Z 后无 CI 运行 → 失败发生在 push 之前。

## 关键事件时间线（factory_event，UTC，result 已脱敏）

| event_id | ts | from→to | 摘要 |
|---|---|---|---|
| 178 | 2026-12-17T22:31:27Z | —→PLANNING | intake（idem `intake-issue:FRQ-d5144f0b9051:43`） |
| 199/200 | 2026-12-17T22:31:46Z | PLANNING→READY | planning_promoted：`no unresolved dependencies` |
| 215 | 2026-12-17T22:31:49Z | READY→READY | **dispatch_refused**：`rolling limit 2 reached (in-flight=2)`——派发背压（#34/#42 在途占满滚动额度），**非故障事件**，状态未变 |
| 218 | 2026-12-17T22:35:29Z | READY→CLAIMED | 二次派发成功（#42 于 22:35:27Z 失败释放额度后约 2 秒） |
| 221 | 2026-12-17T22:35:30Z | CLAIMED→DEVELOPING | task_created：task=T7a305052cf37，run=R7c2bca882c8f，branch=factory/issue-43，worktree=`<path>` |
| 222 | 2026-12-17T22:35:30Z | CLAIMED→DEVELOPING | issue 主态同步（idem `dispatch-developing`） |
| 224 | 2026-12-17T22:38:13Z | DEVELOPING→BLOCKED | issue 主态落 BLOCKED（idem `task-failed:ISS-581d4e9b5ae9:T7a305052cf37`） |
| 225 | 2026-12-17T22:38:13Z | DEVELOPING→BLOCKED | **task_failed**，result（脱敏，≤120 字符）：`_core::util: in-flight tool future failed during drain: Fatal error: tool apply_patch invoked with incompatible payload）` |
| 447 | 2026-12-28T00:34:16Z | BLOCKED→WAITING_HUMAN | machine_transition：`actor=machine;rule=root-cause-fatal;target=WAITING_HUMAN`（idem 引用 ev225；核对批次落账，非原始故障现场） |

## 任务级证据（tasks.db 只读，跨表关联 task_created 中的 task_id/run_id）

- task `T7a305052cf37`：engine=codex，agent=codex:captain，status=failed，
  writes_authorized=1；run `R7c2bca882c8f`：attempt=1，origin=submitted，
  22:35:30Z→22:38:13Z（约 2.7 分钟，三者中最短），state=failed。
- `runs.error` 结构（脱敏概述，全文 622 字符不引用）：
  `codex 轮次失败：Reconnecting... 1/5 (stream disconnected before completion: …)`
  `（stderr 尾部：22:35:34Z WARN codex_mcp_startup MCP server unavailable`
  `server_name=tavily "startup still pending"；22:36:25Z ERROR tools::router +`
  `codex_core::util：apply_patch invoked with incompatible payload Fatal error，同一时刻 2 条）`。
- 形态：启动约 55 秒后**首次 apply_patch 调用即命中 fatal**，轮次随即终结；
  无重复重试痕迹。
- MCP tavily 启动告警属瞬时类噪声（可选 MCP 未就绪），非轮次终结错误。
- ev215（dispatch_refused）为三者中独有的前置事件，但属调度背压、状态保持
  READY，与 BLOCKED 无因果；列出仅为时间线完整。
- 与另两单的区别：短会话、单次 fatal 即死、启动后最快失败（55 秒）；
  前置噪声为 tavily MCP 告警 + 一次派发拒绝。

## 根因判定

- 错误文本同时含瞬时模式（`stream disconnected`、`Reconnecting...`、MCP
  unavailable）与致命模式（`apply_patch` / `incompatible payload`）。按
  `failure_classify.py` fail-closed 规则（致命先判）：`classify_failure → fatal`。
- 按 `recovery.py` 根因表（设计 §3）：错误文本命中致命模式 → **`fatal-security`**。
- 判定依据事件：ev225（task_failed 错误文本）+ tasks.db/runs.error 全文互证。
- 结论枚举词：**fatal-security**（与 #34/#42 同属规则表致命类，但故障形态
  独立核实：本单含派发背压前置事件、单次 fatal 即死）。

## 可恢复性结论

- **不可机器恢复（规则表明令）**：`fatal-security ∈ RECOVERY_FATAL_CAUSES`
  （store.py），ADR-0007/ADR-0008 决策 3；`recovery_tick` 无法接管——
  WAITING_HUMAN 为终态子态（`blocked_recovery_action` 先判），机器无迁出边
  （`_RECOVERY_TRANSITIONS["WAITING_HUMAN"]=∅`）。
- 现状与规则一致：ev447 为核对批次冻结（rule=root-cause-fatal）；
  `attempts_used/total=NULL`、无 recovery_attempt/task_retry 事件。
- **WAITING_HUMAN 为设计终态，需人工决策**。人工处置选项（本诊断不执行）：
  ① 先修引擎侧 apply_patch payload 兼容性根因，再人工 unblock 重派；
  ② 或直接关闭/重建工单。重复同样派发将再次命中同一 fatal。
