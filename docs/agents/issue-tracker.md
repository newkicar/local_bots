# Issue tracker: GitHub (newkicar/local_bots)

All issues for this repo live on GitHub: https://github.com/newkicar/local_bots/issues.
No new local tickets are created.

## 约定变更（2026-12-19 起）

- 本仓库所有 issue（含开发期工单）一律提在 GitHub：`newkicar/local_bots`，用 `gh issue create` 创建（先清 `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY`；gh 在 `D:\Program Files\gh\gh.exe`）。
- 本地 `.scratch/<feature-slug>/` 工单约定**停用**：既有本地工单原地冻结，只读参考，不再新增、不再更新。
- 工厂服务（software-factory）继续作为向**目标仓库**发布 issue 的唯一发布方（issue → PR → 评审 → 合并 → CI 验证）；这与本仓库工单走 GitHub 的约定互不影响。
- 上游 matt-pocock skills 保持只读，版本由 `docs/adr/0006-pin-matt-pocock-skills.md` 钉死。

## Conventions

- 标题沿用 Conventional Commits + 中文描述（与提交约定一致），如 `feat(factory): 落地 run 级有界重试`。
- Triage state is recorded with GitHub labels (see `triage-labels.md` for the role strings).
- Conversation history lives in GitHub issue comments.
- Issue 正文引用本地证据（如 `.scratch/` 探针输出）时用相对路径说明即可。

## When a skill says "publish to the issue tracker"

Create a new GitHub issue with `gh issue create` (repo: `newkicar/local_bots`).

## When a skill says "fetch the relevant ticket"

Read it with `gh issue view <number>` or its URL. The user will normally pass the issue number or URL directly.

## Wayfinding operations

`/wayfinder` 的 map / 工单工作面（`.scratch/<effort>/map.md` 与 `.scratch/<effort>/issues/NN-<slug>.md`）是过程工作区，不是 issue tracker，本次约定变更不影响；Wayfinder 工单产生正式工单时，必须迁移为 GitHub issue，并在 issue 正文回链 `.scratch/` 证据文件。
