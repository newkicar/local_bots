"""试点登记助手（issue #4 §5）：向试点实例 factory DB 登记试点项目、开授权开关、登记试点 issue。

用法（在试点实例启动前运行；试点 DB 由独立 LD_DATA_DIR 隔离，与正式实例互不影响）：

    python pilot_register.py --db <pilot_root>/data/factory.db \
        --repo-id pilot-issue4 \
        --clone "D:/Python Project/local_dots/.scratch/factory-test/local-dots-factory-test" \
        --worktree-root "D:/Python Project/local_dots/.scratch/pilot-issue-4/worktrees" \
        --issues 30,31,32

幂等：upsert_project / set_feature_flags / register_issue 均去重安全，重复执行无副作用。
"""
from __future__ import annotations

import argparse
import asyncio

from app.factory.store import FactoryStore


async def _run(args: argparse.Namespace) -> None:
    store = FactoryStore(args.db)
    await store.init()
    await store.upsert_project(
        args.repo_id,
        name=f"pilot:{args.repo_id} (issue #4)",
        default_branch=args.base_ref,
        local_clone_path=args.clone,
        worktree_root=args.worktree_root,
        base_ref=args.base_ref,
    )
    # §5：复用正式实例授权 JSON {"auto_clean":true,"auto_merge":true,"enabled":true}
    await store.set_feature_flags(
        args.repo_id, enabled=True, auto_merge=True, auto_clean=True
    )
    for no in (int(x) for x in args.issues.split(",") if x.strip()):
        row = await store.register_issue(args.repo_id, None, no)
        print(f"issue #{no} -> {row['issue_id']} state={row['state']}")
    print(f"project {args.repo_id} registered "
          "(enabled/auto_merge/auto_clean=True)")
    await store.close()


def main() -> None:
    ap = argparse.ArgumentParser(
        description="issue #4 §5 试点登记（试点 DB 与正式实例隔离）")
    ap.add_argument("--db", required=True,
                    help="试点实例 factory.db 路径（LD_DATA_DIR/factory.db）")
    ap.add_argument("--repo-id", required=True, help="试点仓库标识")
    ap.add_argument("--clone", required=True, help="测试仓本地克隆路径")
    ap.add_argument("--worktree-root", required=True,
                    help="试点 worktree 根目录（独立于正式台账）")
    ap.add_argument("--base-ref", default="master")
    ap.add_argument("--issues", default="",
                    help="逗号分隔的 GitHub issue 号（登记为 PLANNING，由调度器闸门晋级）")
    args = ap.parse_args()
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
