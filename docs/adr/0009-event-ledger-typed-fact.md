# ADR-0009 Event Ledger 类型化 Fact：事件事实入列，result prose 退役为证据

## 状态
已定案（2026-12-29 设计评审，#74 九项决策维护者已确认；实施分三段 #75 → #76 → #77，本 ADR 随 PR ① 就位，沿用 ADR-0008「ADR 先行」先例）

## 背景
工厂事件台账（`factory_event`，下称 **Event Ledger**）的 `result` 列长期承载
**类型化事实**（**Fact**）——task↔issue 关联（含重试血缘）、PR 身份、评审
head、merge sha/PR——全部序列化为自由文本（`task_id=...;run_id=...`、
`sha=...;pr=...`），再由 scheduler / merge_controller / reporting /
integration_breaker / janitor / repo_config 六个模块用正则解析回来：

- `scheduler._task_issue` / `_review_tasks` / `_review_context` 内存 map 只是
  「存在于字符串里的事实」的缓存，重启靠 `_rebuild_task_maps` 正则全表扫描重建；
- `scheduler.py` 用注释写下跨模块格式契约（「head_sha 前缀必须保全
  （控制器 _HEAD_RE 依赖）」）；
- 10 个测试文件 35 处子串断言钉死格式；`test_factory_recovery.py` 存在手工
  生产者的字符串种子；
- 本仓库修复热区正在于此：约 45 个 fix 中 27 个触及 factory，#55/#58/#60
  均为幂等键/格式碰撞类 bug。

需要决定：事实放哪一层、`result` 去留、事实族范围、迁移姿态、读路径形状、
merge 事实归属，以及落地节奏。

## 决策

1. **（Q1）事实存放：`factory_event` 类型化列；FactoryStore 深化，不新建模块**。
   独立 ledger 模块只会是 store 的 pass-through——复杂度被搬运而非集中。
   `factory_event` 增 `task_id TEXT` / `run_id TEXT` / `pr_number INTEGER` /
   `head_sha TEXT` 四列，沿用 `init()` 既有 `PRAGMA table_info` +
   `ALTER TABLE ADD COLUMN` 幂等迁移模式。
2. **（Q2）`result` 去留：保留为人读证据照常写入，解析行为死亡**。
   evidence 纪律（redact / 截断规则）内嵌于 prose，继续一字不改地拼装写入；
   但任何 reader 不再从 prose 解析事实——prose 从「类型化事实总线」退役为
   「人读证据」。双写过渡期内不存在第二真值来源：列是事实，prose 是证据。
3. **（Q3）事实族范围：三族入事件列，merge 族入台账；恢复幂等键与分支名
   约定排除**。族 1 task↔issue（含重试血缘，`task_created`/`task_retry` 写
   task_id+run_id）、族 2 PR 身份（`pr_open`/`review_task_created`/
   `integration_failed`/`merge_uncertain` 写 pr_number）、族 3 评审 head
   （`review_task_created`/`review_passed`/`review_failed`/
   `integration_failed`/`merge_uncertain` 写 head_sha）入事件列；族 4 merge
   归 `factory_merge` 台账（见 Q8）。**排除**：恢复幂等键 `:ev(\d+):` 解析
   （dashboard `_EPISODE_RE`）与分支名约定 ×9——属 blocked-issue 路由，另案
   （#89）。
4. **（Q4）迁移姿态：就地幂等 ALTER + 一次性回填（旧正则的最后一次使用）**。
   不重置——活库 37 个 BLOCKED 恢复现场是 ADR-0008 在途工作，重置即毁账；
   不双写真相——双写把一次迁移变成永久分叉。回填 shim
   （`FactoryStore.backfill_typed_facts`）按 `WHERE <col> IS NULL` 守卫，
   重复执行零副作用；解析失败/无匹配 fail-soft 跳过。shim 是迁移辅助而非
   正确性来源，reader 全量切换后随 PR ③（#77）整体删除。
5. **（Q5）命名：Event Ledger + Fact**。与 Side-Effect Ledger（任务 run 的
   side_effects 台账）显式区分：前者记账「工厂状态机发生了什么」，后者记账
   「一次任务执行留下了什么」。词条入 `CONTEXT.md`（由 #100 承载提交）。
6. **（Q6）节奏：三段式 PR**。① 列 + 回填 + producer 写列（#75，本 ADR 随
   其就位）→ ② reader 全量切换至 Fact 快照、四族正则解析退役（#76）→
   ③ 纯删除：正则 helper、重建 map、回填 shim（#77）。每段独立可回滚，
   中间态安全（producer 写列而 reader 零改动时，无双真值来源）。
7. **（Q7）读路径：`facts_for(issue_id)` 合并快照 + `task_map()` 批量反查，
   interface 只增 2 个方法**。逐事实方法会让 interface 膨胀成第二张正则
   清单；固定键集快照（`FACT_KEYS` 词表代码化：task_id/run_id/retry_count/
   pr_number/review_head/merge_id/merge_state/merged_sha/merge_head_sha）
   使 reader 接缝收敛为一个调用。`task_map()` 服务重启重建与
   `on_task_state` 路由；scheduler 可留薄缓存，由它喂。
8. **（Q8）merge 归属：`factory_merge` 加 `issue_id` + `merged_sha` +
   `issue_id` 索引，成为 merge 结果唯一 owner；`merged` 事件退回纯迁移
   证据**。`record_merge` 签名增 `issue_id` 参；`merged_sha`（合并提交 sha，
   base CI 消费）在合并确认时经 `set_merge_state` 随 CAS 落库。与表内既有
   `head_sha`（合并时 `--match-head-commit` 锁定的 PR head）严格区分——
   janitor 的两 SHA 纪律（「不得交叉比对」）原样保留。`merged` 事件的
   `sha=...;pr=...` prose 继续写入（证据），但不再承载查询职责。
9. **（Q9）本 ADR 随 PR ① 就位**（沿用 ADR-0008 先例：ADR 在实施之前就位，
   评审记录即决策依据）。

## 权衡

- **列 vs JSON vs 事实表**：JSON 列（`facts_json`）把正则解析换成
  JSON.parse，类型约束与索引一样都拿不到，且 SQLite JSON 查询在 aiosqlite
  上无类型保障；独立事实表（event_id 外键 + kind/value 长表）查询要自连接、
  写入要双写事务，是三者中复杂度最高而收益相同的方案。定宽列直接获得
  NOT NULL 之外的类型亲和、可索引、可 JOIN，且四列词表封闭（Q3 已划界），
  不存在开放模式的增长压力——选列。
- **回填 vs 重置 vs 双写**：见 Q4。补一句：回填的可观测性以返回计数
  （各族回填行数）换取部署时可核对；幂等守卫使「备份后重跑」成为安全的
  运维动作。
- **事件列 vs 台账归属**：task/PR/评审事实天然是「事件发生时确定、此后
  不变」的流水属性，入事件列随事件原子落库；merge 结果是「一个 PR 一个
  最终态」的台账属性，天然属于 `factory_merge`（唯一键
  (repo, pr_number, head_sha) 已保证幂等），强行入事件列反而制造
  「同一 merge 多处记录」的分叉。读路径统一经 store（`facts_for` 连接
  台账），存储归属不因此改变。

## 影响

- PR ①（#75）：schema 迁移 + 回填 shim + producer 写列 + 2 个读方法 +
  本 ADR；reader 零改动（正则仍生效——中间态安全）。部署到活库前手动备份
  `data/factory.db`（现库 ~731 事件 / 51 issue / 37 个 BLOCKED 恢复现场）。
- PR ②（#76）：scheduler / repo_config / dashboard 等 reader 切换至
  `facts_for` / `task_map`；`_rebuild_task_maps` 正则扫描退役。
- PR ③（#77）：删除四族正则 helper、`_BACKFILL_*` shim、重建 map；
  `test_factory_recovery.py` 手工字符串种子改造列（若 PR ① 未提前迁移）。
- 与 ADR-0008 的关系：恢复子状态台账（recovery_state 等 5 列）不受影响；
  回填不触碰恢复现场，37 个在途 BLOCKED 场景原样保留。
- 历史数据边界：`task_retry` 的 prose 不含 run_id，回填对该列 fail-soft
  留 NULL（新事件起 producer 写列补齐）；`merged` 台账行按
  (repo, pr, head) 匹配回填 `merged_sha` 并顺带补 `issue_id`（连接读取
  需要归属键）。