# 软件工厂 · 开发阶段指南

> 写给开发者和 Agent。用户指南在 `README.md` 第 9 章。
> 设计基线：仓库根 `Local_Dots_Software_Factory_Implementation_Handoff_V1.0.md`。

## 状态

- 已完成：工单 T01–T18。T17 端到端试点（真实 issue → 派发 → PR → 独立评审 → 人工合并 → 合并后 CI 验证 → janitor 收尾，run-3 完成，`30ca914`）；
  T18 Windows 非提权沙箱单一可写根（dev/review 任务自动注入 sandbox_root，`c0bd5eb`）。
  最新代码提交：`b05d25d`（code-review 后续 import 归位；CI 平台兼容修复 `f657733`）。
  T13 起网页有工厂只读面板（状态总览 + 熔断解除）；完整操作入口未做。
- 待做：完整网页操作入口（派发、合并、清理暂不在页面操作）。
- 工单与证据（本地文件，不入库）：`.scratch/software-factory/issues/`（T17/T18 均 Status: done）；
  T17 试点事件账本 `.scratch/t17b_events_final.json`、驱动结果 `.scratch/t17_driver_result.json`；
  `.scratch/software-factory/evidence/`。

## 模块职责

- `app/factory/store.py` 状态层：SQLite 七表（项目/请求/issue/worktree/合并台账/事件/租约）；
  issue 状态机带 CAS 原子迁移 + 幂等键，重启不重复执行。
- `app/factory/github.py` GitHub 网关：包 `gh` CLI，密钥脱敏；读 PR 失败 fail-closed 拒合并。
  create_pr / create_issue 解析 stdout 中的 URL（真实 gh 2.106.0 无 `--json` 旗标，`6bdb287`）；解析失败 fail-closed。
- `app/factory/worktrees.py` Worktree 管理：一 issue 一个独立 git worktree；路径冲突 + 单写者保护。
- `app/factory/scheduler.py` 调度器：就绪四项判定（开关/依赖/状态/base CI）→ 派发 → 一 issue 一 PR；
  滚动并发不超过 2（默认），任务完成自动补位。
  T18：`compute_sandbox_root`（clone 与 worktree_root 的 LCA，大小写不敏感；跨盘退化到 worktree_root，
  fail-closed）在 dev/review/retry 派发时注入 sandbox_root；tasks 表新增 `sandbox_root` 列；
  路径计算固定在 ntpath 规范域，与宿主 OS 无关（`f657733`）。
- `app/factory/merge_controller.py` 合并控制器：独立评审任务（另起 Codex 线程，非开发线程自查）；
  verdict 必须与 head SHA 匹配才合并；同 (仓库, 目标分支) 串行锁；合并后重读核实，异常记事件。
  合并后确认接受真实 gh 形状 `state=closed + merged=true`（`30ca914`）；人工决策走 human_transition 审计通道。
- `app/factory/janitor.py` janitor：默认 dry-run；9 项安全条件全过 + 显式 confirm 才删
  worktree，分支另需 delete_branches；删除失败不推进状态，记事件流水待重试；
  启动扫描恒 dry-run；周期循环默认 dry-run，按仓库 auto_clean=True 时切实删
  （9 项门禁不变，删除失败记 cleanup-pending，不无限重试）；路径判定固定在
  ntpath 规范域（`f657733`）。

## 库级调用（现阶段唯一用法）

前置条件：
1. `gh` CLI 已登录且可用（`gh auth status`）
2. 已注册测试仓库（工单 03 的 test-repo，证据在 `.scratch/software-factory/`）
3. mimo2codex 模型网关在跑（codex 引擎依赖它）

最小组装（模式与 `tests/test_factory_scheduler.py` 一致）：

```python
from app.factory.store import FactoryStore
from app.factory.github import GitHubGateway
from app.factory.worktrees import WorktreeManager
from app.factory.scheduler import FactoryScheduler

store = FactoryStore("data/factory.db")
gw = GitHubGateway()      # 默认走系统 gh CLI
wtm = WorktreeManager(store)
sched = FactoryScheduler(store, gw, wtm, task_manager)   # task_manager 为平台 TaskManager

await store.set_feature_flags("owner/repo", enabled=True)   # 工厂总开关，默认关闭

while True:
    for evt in await sched.poll():        # 轮询推进：就绪 issue 派发 + 在飞任务补位
        ...                                # 把事件接到你的任务回调
# 开发任务完成 → 自动推分支开 PR：
await sched.finish_dev_task(issue_id, task_id)
# 评审任务完成 → 走合并控制器（head 锁定 + 串行合并）：
await sched.finish_review_task(review_task_id)
```

（示例省略 async 循环与异常分支，以测试文件为准。）

Windows 非提权本机跑试点时（T17/T18 的配置），调度器自动为 dev/review 任务注入单一可写根，
无需手工操作；T18 试点（issue #9 → PR #10，25 事件账本）零 driver 桥接走完全链路。

验证流水线健康：

```powershell
python -m pytest tests/test_factory_scheduler.py tests/test_factory_merge_controller.py -q
```

## 安全

- 工厂默认关闭（feature flag），不影响第 1–8 章的普通任务流程。
- Codex/Jarvis 引擎只在任务授权的 workspace 内读写/执行。
- Windows 非提权模式：dev/review 任务限定在单一可写根（sandbox_root；跨盘退化到 worktree_root，
  fail-closed 不放宽安全基线），引擎子代理只在该根内执行。
- 读 PR / 合并异常 fail-closed：记事件并拒绝合并，不静默放行。
- janitor 默认不删：启动扫描恒 dry-run；周期循环默认 dry-run，按仓库
  auto_clean=True 时切实删（auto_clean 默认关、fail-closed；间隔
  `ld_factory_janitor_interval_s`，默认 3600s；总开关 `ld_factory_janitor_enabled`）；
  自动与手动删除都过 9 项门禁，删除失败记 cleanup-pending，不无限重试；
  手动删除仍只经 `POST /api/factory/janitor` 显式确认；任一条件缺失或未知 → kept，不删。
