# 软件工厂 · 开发阶段指南

> 写给开发者和 Agent。用户指南在 `README.md` 第 9 章。
> 设计基线：仓库根 `Local_Dots_Software_Factory_Implementation_Handoff_V1.0.md`。

## 状态

- 已完成：工单 T01–T12（状态层、GitHub 网关、Worktree、调度器、独立评审 + 合并控制器，双轴评审整改完毕）。
  最新提交：`2ffbb69`（T12 核心）→ `efe85fd`（双轴修复）。
- 待做（均为 ready-for-agent）：
  - T13 合并后 CI 复检 + base CI 熔断
  - T14 近合并冲突 rebase
  - T15 重启恢复核对 + 暂停/恢复
  - T16 janitor（安全清理过期 worktree）
  - T17 对 Jarvis 测试仓库的端到端试点
- 工单与证据（本地文件，不入库）：`.scratch/software-factory/issues/` 与 `.scratch/software-factory/evidence/`。

## 模块职责

- `app/factory/store.py` 状态层：SQLite 七表（项目/请求/issue/worktree/合并台账/事件/租约）；
  issue 状态机带 CAS 原子迁移 + 幂等键，重启不重复执行。
- `app/factory/github.py` GitHub 网关：包 `gh` CLI，密钥脱敏；读 PR 失败 fail-closed 拒合并。
- `app/factory/worktrees.py` Worktree 管理：一 issue 一个独立 git worktree；路径冲突 + 单写者保护。
- `app/factory/scheduler.py` 调度器：就绪四项判定（开关/依赖/状态/base CI）→ 派发 → 一 issue 一 PR；
  滚动并发不超过 2（默认），任务完成自动补位。
- `app/factory/merge_controller.py` 合并控制器：独立评审任务（另起 Codex 线程，非开发线程自查）；
  verdict 必须与 head SHA 匹配才合并；同 (仓库, 目标分支) 串行锁；合并后重读核实，异常记事件。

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

验证流水线健康：

```powershell
python -m pytest tests/test_factory_scheduler.py tests/test_factory_merge_controller.py -q
```

## 安全

- 工厂默认关闭（feature flag），不影响第 1–8 章的普通任务流程。
- Codex/Jarvis 引擎只在任务授权的 workspace 内读写/执行。
- 读 PR / 合并异常 fail-closed：记事件并拒绝合并，不静默放行。
