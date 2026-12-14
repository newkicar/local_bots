# ADR-0007 GitHub 能力探测与 fail-closed：平台侧保护不可用，工厂自持合并门禁

## 状态
已定案（2026-12-14，探测证据见本 ADR 探测证据节；试点仓库 newkicar/local-dots-factory-test）

## 背景
合并控制器（工单 12）与合并后 CI 校验/熔断（工单 13）需要先知道 GitHub 平台侧真实提供哪些能力、哪些必须由工厂自持。
以 newkicar 账户 + gh CLI 在试点仓库上实测（2026-12-14）。

## 探测证据（2026-12-14，newkicar/local-dots-factory-test）

| # | 探测 | 结果 ||---|---|---|| p1 | gh api user | 个人账户 type=User, plan=null（Free 档） |
| p2 | gh api repos/... | private=true, default_branch=master, 本人 permissions=admin/maintain/push/pull/triage |
| p3 | GET /branches/master/protection | HTTP 403: Upgrade to GitHub Pro or make this repository public to enable this feature |
| p4 | GET /branches/master/rules | HTTP 404 Branch not found（branch rules API 对该账户未开放） |
| p5 | GET /repos/.../rulesets | HTTP 403（同 p3：Pro 或公开仓库才可用） |
| p6 | GET /actions/runs | 可用（返回 total_count 与最近 run） |
| p7 | GET /issues（含 PR） | 可用 |
| p8 | gh pr merge 2 --merge --match-head-commit <head_oid> -d | 成功：06b8fbd, mergedAt 03:11:04Z, exit=0, 源分支已删 |
| p9 | 非交互 gh pr merge 缺省合并方法 | 被拒: --merge, --rebase, or --squash required when not running interactively |

## 决策

1. 不可用能力（fail-closed）：Free 个人 + 私有仓库下，branch protection / required status checks / branch rules / rulesets 全部不可用（p3-p5）。工厂合并控制器不得假设平台会拦截不合规合并。
2. 工厂必须自持的能力（对应工单 12/13）：
- 合并门禁由工厂判定：轮询 PR 的 CI runs 变绿后才发起合并（不依赖平台 required checks）；
- 合并后 CI 校验 + INTEGRATION_FAILED 熔断（失败即自动开修复 PR 并暂停流水线）；
- --match-head-commit 合并头锁定（p8 实测可用）：合并对象永远是验证过的 head；
- 非交互调用必须显式传合并方法旗标（p9：缺省会被拒）；
- Captain 单一入口 + auto_merge=false 默认 + janitor 处置需人工门禁，是合并审查的最后防线。
3. 降级策略（只缩小能力面，不削弱安全约束）：
- 当前（Free + private）：全部保护由工厂合并控制器 + 合并后校验 + 熔断自持；
- 账户升 Pro 或仓库转公开后：平台侧 branch protection / required checks 可启用为第二层保护，工厂代码无需改动；
- 能力探测（p3/p5）在工厂服务启动时复测，结果变化即 fail-closed：停止合并类操作并上报 Captain，不静默降低保护等级。
4. 最小 scope：repo（issue/PR/merge）+ workflow（Actions 读/触发）即可；不需要 admin:org、delete_repo 等 org 级 scope。

## 影响
- 工单 12/13 按本 ADR 决策 2 实现合并门禁；工单 06/16 复用 p6/p7 的读能力。
- 本 ADR 是合并/评审类工单的前置输入；能力面随账户 plan 漂移时，以启动探测结果为准。
