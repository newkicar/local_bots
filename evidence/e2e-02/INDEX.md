# T24 端到端验收证据索引（evidence/e2e-02）

本目录保存 T24 验收的完整运行证据。目标仓库：newkicar/truly-jarvis，issue #227，PR #232。
验收日期：2026-12-17（北京时间，UTC+8）。除标注 UTC 外，时间均为北京时间。

## 本档案证明什么

完整闭环在真实服务生命周期中无人值守跑通：

秘书自然语言报 Bug → 问题分析（Matt Pocock Skills 真实执行）→ 规格与工单 →
GitHub Issue 创建 → 开发（Codex 经 mimo2codex）→ 独立评审 → CI → rebase → 合并 →
主分支验证 → 结果回到秘书对话 → janitor 清理 worktree 与分支。

机器完成 9 项自动能力；4 项操作员桥接 + 1 项数据修正如实列在 §桥接记录，无删改。

## 链段时间线

- 03:13 注入 inject-03：自然语言报 Bug（未写仓库名）。秘书误路由到本地 jarvis 任务
  T604c29b990bd，任务停在 waiting-approval，操作员取消，无副作用。
- 03:17 注入 inject-04：自然语言写明 newkicar/truly-jarvis。生成 FRQ-e6d32ffaf8e7
  （计划任务 T6778e5181b77）。
- 03:26 注入 inject-05：自然语言 → FRQ-1daca3466325 → ISS-83b453f34bc1 →
  GitHub issue #227 创建。
- 03:33 开发任务 r2（T663a11746bc9）：codex exit 1，"no rollout found"，
  线程恢复失败；gh 代理故障为附带现象。
- 03:36 状态 BLOCKED（事件 132：pr_failed，"No commits between main and
  factory/issue-227"）。
- 开发重试第 1 次失败：codex 临时目录 DACL 污染（288 条 ACE，其中 284 条 DENY，
  跨机器 SID），非提权账户无法修复（事件 136）；操作员桥接解除阻塞（事件 138）。
- 07:34 PR #232 创建（台账 MG-edf5eea60d34，head 0001e92，状态 created）。
- 07:55:43 操作员在 GitHub 网页合并 PR #232（合并提交 6dcaf4c，交付 head
  a7ad1627b69ffc5b99cef3764d6ce21588985a31）。按仓库开关 auto_merge 默认关闭，
  机器停在 WAITING_CI，等待操作员合并，符合设计。
- 01:14:51Z（北京 09:14:51）r5 桥接：台账 MG-f257777fab8a（head a7ad162，merged）
  + 事件 157 merged + 事件 158 human_transition（BLOCKED→VERIFYING_BASE，
  幂等键 manual-verify-base-t24r5，操作者 t24-operator）。
- 01:15:06Z 机器事件：159 VERIFYING_BASE→DONE；160 base_verified
  （pr=232，sha=6dcaf4c，checks=3）；161 factory_report（会话 C600acef4bd29，
  结果回到秘书对话）。
- 01:19Z 前后 数据修正 D1：合并台账 2 行按仓库全名键重新登记
  （truly-jarvis → newkicar/truly-jarvis）。created_at / updated_at / pr / head /
  state 均未动，代码未改。
- 01:27:58–59Z 周期性 janitor auto_clean 周期：9 项门禁全过，
  事件 163 janitor-branch-deleted（factory/issue-227）→ 164 CLEANUP_ELIGIBLE →
  165 CLEANED → 166 janitor-cleaned（branch=deleted，head=a7ad162）；
  worktree 行 WT-c1c681746059 状态 removed。

## 文件索引

共 18 个证据文件 + 本索引 = 19。

| 文件 | 证明内容 |
| --- | --- |
| inject-03-response.json | 未写仓库名的自然语言报 Bug；秘书误路由到本地 jarvis 任务 T604c29b990bd，停在 waiting-approval。 |
| misrouted-task-cancelled.json | 操作员取消误路由任务；无副作用。 |
| inject-04-response.json | 写明仓库名的自然语言 → FRQ-e6d32ffaf8e7（计划任务 T6778e5181b77）。 |
| monitor-frq-e6d32ffa.json | FRQ-e6d32ffa 终态：计划任务完成。 |
| inject-05-response.json | 自然语言 → FRQ-1daca3466325 → ISS-83b453f34bc1 → issue #227 创建。 |
| monitor-frq-1daca3466325.json | FRQ-1daca 监控：issue 已创建。 |
| monitor-issue-227.json | issue #227 第一轮监控。 |
| followup-dev-r2.json | r2 开发任务 T663a11746bc9 明细：codex exit 1 "no rollout found"；gh 代理故障为附带。 |
| monitor-issue-227-r2.json | 开发重试第 1 次失败：codex 临时目录 DACL 污染（事件 136）。 |
| monitor-issue-227-r3.json | 事件 138 manual-unblock-r3 桥接记录，理由如实（主机 ACL 污染超出机器修复范围）。 |
| monitor-issue-227-r4.json | 主链全记录：PR #232 创建；操作员 UI 合并；r4 WAITING_CI 桥接；r5 桥接（事件 157/158）；机器事件 159–161；数据修正 D1；修正后 janitor 干跑；01:27:58Z 周期清理（事件 163–166）。 |
| janitor_poll_r5.log | 24 次 DONE 轮询 + 事件 163–166，终态 CLEANED。 |
| janitor-dryrun-post-fix.txt | 修正后权威干跑结果：候选保留（would_clean=0）；merged-verified 门禁 PASS（交付 head=a7ad162，台账 pr=232），证明数据修正生效；no-active-run 与 clean-workspace 门禁 FAIL → 保守持有，未删除。 |
| gh-pr-232-view.txt | gh pr view 232：状态 MERGED。 |
| gh-pr-232-checks.txt | 3 项 CI 检查全部通过（run 49933041504）。 |
| pre-cleanup-worktrees.txt | 清理前：worktree 与分支 factory/issue-227 存在。 |
| post-cleanup-worktrees.txt | 清理后：主克隆内无该 worktree 与分支；git fetch --prune 清掉过期 origin/factory/issue-227（只读操作）。 |
| db-dump-final.txt | 数据库终态：台账 2 行均为全名键 newkicar/truly-jarvis；issue 状态 CLEANED（更新于 01:27:59Z）；事件 158–166 全在。 |

注：.scratch/evidence/e2e-02/ 保存同源副本（不入库）。本目录为权威副本。

## 桥接记录（如实记录，未删改）

按仓库开关 auto_merge 与 auto_clean 均默认关闭，属预授权范围。

| 编号 | 桥接 | 说明 |
| --- | --- | --- |
| B1 | 事件 138 manual-unblock-r3 | 解除开发任务阻塞。原因：主机 codex 临时目录 DACL 污染（288 ACE / 284 DENY，跨机器 SID），非提权账户无法修复，超出机器权限范围。 |
| B2 | r4 WAITING_CI 记录 | 操作员在 GitHub 网页合并 PR #232 后，机器记录等待 CI 状态。 |
| B3 | 01:14:51Z r5 桥接 | 记录 merged（事件 157，台账 MG-f257777fab8a）+ human_transition BLOCKED→VERIFYING_BASE（事件 158，幂等键 manual-verify-base-t24r5，操作者 t24-operator）。 |
| D1 | 01:19Z 前后 数据修正 | 合并台账 2 行按全名键 newkicar/truly-jarvis 重新登记。纯数据修正，代码未改，时间戳 / pr / head / state 未动。 |

## janitor 持有与清理定性

- D1 修正后的手动干跑：merged-verified 门禁转 PASS，证明修正生效；
  no-active-run（租约被 janitor 持有）与 clean-workspace（工作区未干净）门禁 FAIL，
  janitor 判定为不满足清理条件，保留候选（would_clean=0）。这是 fail-closed 持有，
  不是绕过。
- 真正完成清理的是 01:27:58Z 的周期性 janitor auto_clean 周期：9 项门禁全过后
  自动删除 worktree 与分支（事件 163–166）。清理由机器周期任务完成，非操作员代劳。
