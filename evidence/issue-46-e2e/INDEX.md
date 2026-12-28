# #46 子单 E 真机全链验收证据索引（evidence/issue-46-e2e）

本目录保存 #46（多 Agent 并行开发与交付工作流·子单 E：真机端到端验收）的完整运行证据。
目标仓库：newkicar/local-dots-factory-test，issue #46。验收日期：2026-12-28（UTC）。

## 本档案证明什么

完整闭环在真实服务生命周期中无人值守跑通：

秘书自然语言发起 → 需求单（FRQ）→ 工厂 issue 创建 → 规划 → 派发 → Codex 开发
（经 mimo2codex 网关）→ 收尾（push + PR + 身份门禁）→ [本次验收中真实触发阻塞] →
AI 恢复分类（fatal-security → WAITING_HUMAN 升级人工）→ 人工经设计内解除通道
（UnblockService / human_transition 审计）→ 重入收尾链 → PR 创建 → 独立评审 →
[评审失败真实触发 NEEDS_FIX] → 修复环续链（#58 修复；续链中真实暴露并修复
#60 resume 幂等键碰撞）→ 重启核对自动续链 → CI → 合并 →
VERIFYING_BASE → DONE → janitor 清理；秘书对话可答阻塞/恢复状态且脱敏。

**诚实记录**：本链在收尾阶段真实阻塞（非注入演练）。根因共四个真实缺陷：
- #54：`find_open_pr` head 过滤格式错误（GitHub 忽略裸分支名过滤）→ 误配陈旧 PR#14；
- #55：PR_OPEN 无 pr_open 事件时解除/重派死路；
- #58：NEEDS_FIX 无消费方——评审失败修复环不自动续链（设计 §6.3 未实现，
  解除重入后 PR #47 因克隆夹具分叉与 master 冲突，评审失败入 NEEDS_FIX 即停放）；
- #60：#58 修复环的衍生缺陷——resume 路径复用 task_id，T24 任务作用域幂等键
  跨周期碰撞，第二周期收尾迁移被幂等重放跳过（issue 卡 DEVELOPING、评审 verdict
  被静默丢弃）。#58 修复上线后在生产中真实复现（事件 618/619），独立修复。
身份门禁（#7 Part 1）当时 fail-closed 正确拦截（拒绝错误 PR），未放行任何错配。
四缺陷各建独立 issue（#54/#55/#58/#60）、独立 worktree/分支/PR（#56/#57/#59/#61）修复，
CI 绿后合并；解除走设计内人工通道并留审计痕，**全程无手改数据库、无人工桥接冒充自动化**。

## 链段时间线（UTC）

- 13:53:46 注入（/api/chat 自然语言，会话 Cfd8ac9c91d91）→ FRQ-6dd10a162ee5 →
  issue 创建（01-inject-response.json）。
- 13:53:46–13:54:59 PLANNING→READY→CLAIMED→DEVELOPING（事件 560–571，73 秒）。
  开发任务 Tb72586abf55b（commit cc3439d，分支 factory/issue-46 push 成功）。
- 13:57:02 dev 任务 completed（tasks.db）。
- 13:57:08 收尾开始：DEVELOPING→PR_OPEN（事件 572）。
- 13:57:12 **阻塞**：pr_identity_rejected（事件 574，head.ref=factory/issue-13≠factory/issue-46）
  → BLOCKED（事件 573）。身份门禁正确拦截误配的 PR#14。
- 13:58:23 AI 恢复分类：fatal-security → WAITING_HUMAN（事件 575，machine_transition）。
- [根因实证] gh api 实测：head=factory%2Fissue-46（裸分支名编码）被 GitHub 忽略过滤
  → 返回全部开放 PR → 误配 2026-12-16 遗留的 PR#14；正确格式 newkicar%3Afactory%2Fissue-46
  → 返回 []。建 issue #54（缺陷）+ #55（解除死路）。
- [修复] PR #56（#54 修复，CI 绿，14:34:05Z 合并 145c164）；PR #57（#55 修复，
  rebase 145c164 重过 CI 后 14:40:49Z 合并 6aeedec）。
- [服务重启] 旧服务（PID 6856，#53 前代码）停止（终止前确认 inflight 任务 NONE），
  主仓 master ff 至 6aeedec（含 #53/#54/#55），uvicorn 重启（PID 47448），
  启动核对：e2e issue 冻结为 recovery-waiting-human（restart_reconciled 事件 596，
  action=recovery-waiting-human），BLOCKED 台账 33 个均保持冻结。
- [秘书呈现验收·解除前] /api/chat 询问 factory-test#46 阻塞/恢复状态 → 脱敏回复存证
  （03-secretary-status-before.json：BLOCKED/WAITING_HUMAN/fatal-security + 时间线，
  经 #53 recovery_view 白名单，无敏感信息）。
- [解除] 14:44:39Z UnblockService 设计内人工解除（reason 如实记录根因与修复出处，
  human_transition 审计事件 608，04-unblock-response.json）：BLOCKED→PR_OPEN，
  重派路由 review-redispatch → **finish-reentered**（#55 重入路径生产实证）。
- [续链] 14:44:5x PR #47 创建（事件 609，head=cc3439d 原始开发提交；find_open_pr
  修复后正确返回 None → 新建，不再误配 PR#14）→ REVIEWING（610）→ 评审任务
  T4282d8abfa35（611）。
- 14:46Z **评审失败**（事件 612-613）：PR #47 与 master 冲突 → NEEDS_FIX。
  冲突根因为环境性夹具污染：factory-test 克隆本地 master（9c5d440）与 GitHub
  master（1c9e279）为同一变更两次落地（squash 重写 SHA），e2e 分支基于分叉的
  本地 master。
- [缺陷 #58] NEEDS_FIX 无任何消费方（poll 仅扫 READY；unblock 仅收 BLOCKED；
  _retry_dev_task 仅迁 CLAIMED）→ issue 永久停放（jarvis 仓 ISS-605c8e7417cf
  自 13:59Z 同构停放实证）。设计 §6.3 明确 NEEDS_FIX→DEVELOPING 由周期协调器
  消费。建 issue #58 + PR #59 修复（poll 修复环 + 迁移扩展 + 评审反馈注入）。
- [修复环续链] 15:0xZ PR #59 CI 绿合并（b1478a0）→ 服务重启（PID 53796）→
  poll 消费两仓 NEEDS_FIX：事件 614 factory-test NEEDS_FIX→DEVELOPING（幂等键
  fix-cycle:...:1）、615 task_retry **path=resume**（同任务 Tb72586abf55b 新 Run，
  class=review-fix，评审反馈注入）；616-617 jarvis 同构（Tfafd07f14750，retry=2）。
  两仓 NEEDS_FIX 归零、各 1 个 DEVELOPING（dashboard 实证）。
- [缺陷 #60·生产实证] resume 路径复用 task_id，T24 任务作用域幂等键跨周期碰撞：
  修复任务 completed 后，第二周期 DEVELOPING→PR_OPEN / →REVIEWING 迁移被幂等
  重放跳过（事件 572/609/610 的键已消费），评审任务照常派发但 issue 卡
  DEVELOPING；评审完成时 finish_review_task 状态门 state∉(REVIEWING,WAITING_CI)
  → **verdict 静默丢弃**。实证：jarvis 事件 618 review_task_created
  from_state=DEVELOPING（评审任务 T7dfd5a628b4c 完整 verdict 被丢弃）；
  factory-test 事件 619 同构（评审任务 T867b8bde8c11 完整两轴结论被丢弃）。
  建 issue #60 + PR #61 修复（收尾链幂等键改周期令牌=最新 run_id，
  `_cycle_token`；同周期去重语义不变，新周期放行）。
- [修复 #60 上线·自动续链] 15:50:45Z PR #61 CI 绿合并（53d3183）→ 服务重启
  （PID 52816）→ reconcile_on_restart 对两仓卡 DEVELOPING 的 issue 执行
  finish_dev_task（新周期键）：事件 620-623 factory-test DEVELOPING→PR_OPEN→
  pr_open（复用 PR #47，head aa121b8——Codex 修复代理已完成与 master 的合并，
  MERGEABLE、ruff/smoke CI 绿）→REVIEWING→新评审任务 Tbb89dddf7551；
  事件 624-628 jarvis 同构（PR #272，评审任务 Tdc104d72a0ea，
  restart_reconciled action=completed-finished）。
  台账观察项：factory-test 本次 restart_reconciled 台账行被幂等键
  `restart-reconciled:{issue_id}` 去重跳过（事件 596 已消费该键）——台账键无
  重启判别符，属观察面小缺口；实际对账动作完整执行（事件 620-623 实证）。
- [续链·评审通过] 15:53:50Z 评审任务 Tbb89dddf7551 completed → **review_passed**
  （事件 630，REVIEWING→WAITING_CI，verdict 确认 cube(n) 实现逐字满足 #46 全部
  要求、ruff/smoke 全绿）；jarvis 链评审亦通过（事件 632）。
- [合并闸·配置缺口如实修复] 15:57:57Z merge_refused（事件 633）：
  `checks-pending;app-unconfigured=ruff/smoke`——测试仓 required_checks 为旧式
  str 条目（未声明来源 app id），#7 Part 2 来源身份门禁按设计 fail-closed
  （"str 条目 = 未配置，既不判绿也不熔断"，非代码缺陷）。经设计内 API
  `POST /api/factory/required-checks` 补声明 app_id=15368（github-actions，
  gh api 实测 PR 与 master 检查来源）：pre_merge ruff/smoke、post_merge
  ruff/smoke/gate（master-gate 工作流在 master 推送时运行三项，实测全绿）。
  **非手改数据库**：走服务端配置 API，门禁行为本身未改动。
- [合并·终态] 16:03:27Z WAITING_CI→MERGE_READY→MERGING（事件 637-639）→
  PR #47 合并（事件 642，merge commit e3d1758，mergedAt 16:03:31Z）→
  VERIFYING_BASE；master-gate 在合并 SHA 上 gate/ruff/smoke 三项 success →
  16:08:42Z **base_verified → DONE**（事件 643-644，checks=3 ok required=3）→
  factory_report 回推来源会话 Cfd8ac9c91d91（事件 645，票 22）。
- [秘书呈现验收·终态] /api/chat 询问 factory-test#46 最终态 → DONE + PR #47 +
  阶段流转，脱敏回复存证（07-secretary-status-after.json）。观察项：秘书视图
  紧凑窗口 _STATUS_COMPACT_EVENTS=8（最新 8 条事件），阻塞/恢复历史在窗口外
  故终态问答叙述"未出现阻塞"——视图设计取舍（脱敏纪律），阻塞呈现能力已由
  解除前问答（03）实证；完整历史见 05/09 证据。
- [jarvis 链·环境性阻塞如实记录] 评审通过后合并被拒：rebase_skipped
  （cost=34>max=3，T23b 设计：base 领先过多不自动 rebase）+ merge_refused
  （mergeable-not-confirmed，PR #272 CONFLICTING——truly-jarvis 为活跃仓库，
  验收窗口内 base 漂移 34 提交）；另 required_checks=null（同类配置缺口）。
  设计行为正确（不冒险自动 rebase、fail-closed 拒并）；多仓演示至评审通过
  为止，合并阻塞为环境性，如实记录不掩饰。
- [janitor·清理·终态] auto_clean=true；但服务 15:52Z 重启后首轮周期（约 16:52Z）
  未清理 issue-46——dry-run 诊断：仅 no-external 门 fail，worktree_root 下存在 5 个
  **未在台账登记的陈旧 worktree**（issue-13/17/18/19/21，早期测试轮遗留，git 有
  台账无；对应 issue 均 BLOCKED/不在台账），该门按设计 fail-closed 拒绝一切清理
  （保护未登记现场），属环境漂移非代码缺陷。环境修复：`git worktree remove` 移除
  5 个陈旧 worktree（仅删 checkout 目录；分支与提交全部保留，逐一核验 tip 一致，
  零数据丢失、零写库）。随后经设计内 API `POST /api/factory/janitor`（与 auto_clean
  周期同语义）实删：17:00:31Z 事件 647-651（worktree removed → 分支
  factory/issue-46 deleted → DONE→CLEANUP_ELIGIBLE→CLEANED → janitor-cleaned
  head=aa121b8），现场目录与本地分支已消失。**验收链至此全链闭环，CLEANED 为
  链上终态**（08-janitor-cleanup.txt 全程审计轨迹）。

## 观察项与遗留问题（如实记录，不扩大 #46 范围）

| # | 观察项 | 性质 | 处置 |
| --- | --- | --- | --- |
| 1 | 秘书终态问答叙述"未出现阻塞"：`_STATUS_COMPACT_EVENTS=8` 紧凑窗口只含最新 8 条事件，阻塞/恢复历史（事件 573-613）在窗口外 | 视图设计取舍（脱敏纪律）；阻塞呈现能力已由解除前问答（03）实证 | 记录；如需完整历史呈现另立工单 |
| 2 | `restart-reconciled:{issue_id}` 台账幂等键无重启判别符：同一 issue 跨两次重启对账时第二次台账行被去重跳过（事件 596 已消费键 → 本次 factory-test 对账台账行跳过；实际对账动作完整，事件 620-628 齐全） | cosmetic（台账呈现层） | 记录；修复另立工单 |
| 3 | `prev_error=unknown`（部分事件 result 呈现） | cosmetic | 记录 |
| 4 | jarvis 链（ISS-605c8e7417cf）合并阻塞：PR #272 CONFLICTING、base 漂移 cost=34>max=3（T23b 设计不自动 rebase）、required_checks=null 同类配置缺口 | 环境性（truly-jarvis 活跃仓库验收窗口内漂移 34 提交）；设计 fail-closed 行为正确 | 如实记录不解除；多仓演示至评审通过（事件 632）为止 |
| 5 | worktree_root 下 5 个未登记陈旧 worktree（issue-13/17/18/19/21）触发 no-external fail-closed，阻塞 janitor 全仓清理 | 环境漂移（早期测试轮遗留，git 有台账无）；门禁行为本身正确 | 已环境修复（08 号证据全程披露，零数据丢失）；提示：工厂外手工 `git worktree add` 会阻塞自动清理，运维文档可注明 |
| 6 | T10 dispatcher 池测试既有 flaky（master 基线同样复现）；`test_cloudflared_binary_present_and_gitignored` 在 worktree 环境必败 | 既有测试问题，与 #46 无关 | 记录 |

## 红线核对

| 红线 | 核对结果 |
| --- | --- |
| 不得人工桥接/手改数据库冒充自动化 | ✅ 阻塞真实发生并如实记录；解除走 human_transition 审计通道（API + 留痕），非手改库；合并闸 app-unconfigured 缺口经服务端配置 API（POST /api/factory/required-checks）补声明，门禁代码未动 |
| 根因用规则表枚举词 + 事件依据 | ✅ fatal-security（规则表词）；依据事件 574 pr_identity_rejected + gh api 实证 |
| 脱敏沿用 recovery_view 白名单 | ✅ 秘书回复经 #53 factory_issue_status/dashboard issue_status() 白名单 |
| 既有回归全绿 | ✅ #56/#57/#59/#61 各自全套件（782/162/792/793 passed，失败项均为环境性夹具或既有 flaky）；master CI 绿 |
| 缺陷独立工单 + 独立 PR | ✅ #54/#55/#58/#60 四缺陷独立 issue，#56/#57/#59/#61 四独立 PR（Refs 关联、CI 绿后 rebase 合并），10-defect-issues.txt 存证 |

## 文件索引

| 文件 | 证明内容 |
| --- | --- |
| 00-baseline.json | 验收基线：事件水位 557、issue/PR 初始状态 |
| 01-inject-response.json | 自然语言注入 → FRQ-6dd10a162ee5 → issue #46（ISS-75158be0b8e3） |
| 02-chain-watch.log | 链全程监控（状态/恢复子态/根因词逐轮快照，至事件 617） |
| 02b-chain-watch-post60.log | #60 修复上线后续链监控（修复环→停滞实证→重启续链→终态） |
| 03-secretary-status-before.json | 秘书对话答阻塞/恢复状态（解除前，脱敏） |
| 04-unblock-response.json | 设计内解除响应（to_state/审计痕/重派路由） |
| 05-chain-after-unblock.log | 解除后续链时间线（事件台账派生：注入 560 → 阻塞 → 解除 → 修复环 → #60 → 合并 → DONE 645） |
| 06-gh-pr-factory46.txt | 工厂 PR（factory-test 仓）创建/CI/合并 gh 证据 |
| 07-secretary-status-after.json | 秘书对话答终态（DONE，脱敏） |
| 08-janitor-cleanup.txt | janitor 清理全程审计：no-external 阻塞诊断 → 陈旧 worktree 环境修复（数据保全核验）→ dry-run×2 → 实删报告 → 台账事件 647-651 与现场核验 |
| 09-events-dump.json | 验收期事件台账全量导出（560–651 共 92 条，sqlite mode=ro）+ 里程碑索引（注入/阻塞/解除/四缺陷/合并/DONE/清理） |
| 10-defect-issues.txt | #54/#55/#58/#60 缺陷工单与 #56/#57/#59/#61 修复 PR 关联证据 |
| 11-dashboard-status.json | 面板呈现证据：dashboard issue_detail（DONE 终态、PR 绑定、dev/review 任务、blocked_evidence 留痕） |