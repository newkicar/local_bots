# Repository Guidelines

## 项目说明
Local Dots V1.0：基于 DeepAgents 的个人秘书 + 复用现有 Codex CLI（mimo2codex）与 Jarvis，通过 FastAPI Web UI 从手机/远端给本机 Windows 安排异步任务。完整设计基线见仓库根 `###LocalDots｜Wi.txt`（下称"方案文档"），架构改动先读它。

## 项目结构（目标布局，随阶段落地）
```
local_dots/
├── app/            # main.py(FastAPI 入口) secretary.py task_manager.py
│   │               # dispatcher.py session_manager.py permissions.py
│   └── adapters/   # base.py / codex.py / jarvis.py —— 唯一引擎接口
├── web/            # 原生 HTML/CSS/JS 响应式前端（无框架）
├── data/           # tasks.db（任务队列） checkpoints.db（LangGraph）；gitignore 实际数据
├── workspace/      # 任务输出与临时文件
├── tests/
├── .env.example    # API 密钥、mimo2codex 端口等只进 .env，.env 不入库
└── pyproject.toml
```
模块落位严格按方案文档第七节；新增顶层目录需在 PR 说明理由。

## 构建 / 测试 / 运行
- `pip install -e .` 安装本项目；Jarvis 依赖在 `D:\Python Project\truly-jarvis-main` 以 `pip install -e .` 装入同一环境。
- 运行：`uvicorn app.main:app --host 127.0.0.1 --port 8000`（仅监听回环，永不直接暴露公网）。
- 测试：`python -m pytest`（pytest `asyncio_mode = "auto"`，异步测试直接写 `async def`）。

## 强制纪律（防腐化，评审必查）
- `adapters/jarvis.py` **只允许**调用 Jarvis 工厂 `create_jarvis(workspace, checkpointer)` + `.ainvoke(...)`，**禁止** import Jarvis 内部模块；adapter 是唯一接口。
- **禁止 `os.chdir` 切全局进程目录**；Jarvis 文件后端与 shell 工具一律显式传任务级 workspace 参数。
- checkpointer 由本项目注入（独立 `data/checkpoints.db`），不用模块级单例；支撑按 task 独立 thread + 重启恢复核对。
- Task / Thread / Run 三层分离：`task_id`（业务）≠ `engine_thread_id`（引擎会话）≠ `run_id`（单次执行）；engine_thread_id 在创建后立即写库；同 thread 的并发写与执行必须串行化。

## 代码风格
- Python 3.12+，4 空格；`async/await` 优先；模块/函数 `snake_case`，类 `PascalCase`；数据库列与 API 字段 `snake_case`。
- 路径用 `pathlib`；Windows 环境，避免依赖 POSIX 专属行为。

## 测试约定
- 测试文件 `tests/test_<模块>.py`，函数 `test_<行为>`。
- **本机 pytest 临时目录 WinError 5 中毒：禁用 `tmp_path` / `tempfile.mkdtemp`**，用 `os.makedirs` 自建目录（如 `tests/tmp_workspace/`，gitignore 之）。

## 提交 / PR
- Conventional Commits + 中文描述，参照 Jarvis 仓库历史：`feat(task_manager): 落地 SQLite 任务队列与状态机`、`fix(dispatcher): 重启恢复核对 Thread 实际状态`。
- PR 说明：属于五阶段中的哪一步、对应验收标准（方案文档第九节六条）；安全改动（permissions、目录授权）须附测试。

## 安全基线
- 权限由 Python 服务端 + Windows 账户强制，**不靠 prompt**；FilesystemBackend / `virtual_mode` 均非 OS 沙箱。
- 秘书默认只读、仅授权目录内发现；Codex/Jarvis 仅在指定 workspace 内按任务授权读写/执行。
- 默认沙箱保守（如 Codex `read_only`），需要修改才切 `workspace_write`；API 密钥、Codex 凭据、mimo2codex 端口一律不回环外。
- 实施顺序（方案文档第八节）：① Jarvis Core/TUI 分离 + Codex SDK/mimo2codex 连通性验证 → ② 后台任务管理 → ③ 秘书 → ④ Web UI + 登录自启 → ⑤ Cloudflare（最后做）。
## Agent skills

### Issue tracker

All issues for this repo live on GitHub: https://github.com/newkicar/local_bots/issues (file with `gh issue create`; clear proxy env vars first). The `.scratch/<feature-slug>/` local-ticket convention is retired as of 2026-12-19 — existing `.scratch/` tickets are frozen as read-only reference, no new local tickets. See `docs/agents/issue-tracker.md`.

### Triage labels

Five canonical role strings, label string equals role name, used verbatim as GitHub issue labels: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: `CONTEXT.md` + `docs/adr/` at the repo root, created lazily by `/domain-modeling`. See `docs/agents/domain.md`.

## Python 代码规范

- 改动 Python 代码后，运行 `python scripts/check.py --fast`；涉及行为改动或交付前，运行 `python scripts/check.py --full`（或全量 pytest）。
- `scripts/check.py` 内部串联 Ruff 检查器（`.engineering-kit/python-style`）与架构门禁（import-linter，契约 `.importlinter`），规则沿用项目中的 Ruff 配置；Agent 不需要单独跑旧入口。
- 错误记入 `docs/agent-mistakes.md`（第一次出现即登记、第二次出现转化为自动检查，流程见该文件头部）；决策和例外记入 `docs/DECISION_LOG.tsv`。

## PR 证据生成与自验（Issue #140）

提 PR 前生成证据目录 `evidence/pr-<issue编号>/`，与代码一起提交；CI 证据门禁（`.github/workflows/ci.yml`「Evidence gate」步，仅 pull_request 事件）现场校验，无证据或不合格的 PR 红：

1. 跑统一检查并留日志（必须含末尾 `[check] PASSED` 行，口径见上节）：
   `python scripts/check.py --fast > evidence/pr-<issue编号>/check-output.txt 2>&1`
2. 写 `evidence/pr-<issue编号>/assertions.json`：PR「可观察的通过条件」（PR 模板第一栏）逐条对应，每条 `{"description": "查了什么+结果如何", "passed": true}`；纯文档/纯配置 PR 允许一条「统一检查通过」类断言，但必须真实跑过。
3. 改动涉及 `web/` 前端：额外放 `evidence/pr-<issue编号>/screenshots/final.png`（真实界面截图）。纯后端 PR 不要求截图。
4. 本地自验（与 CI 同一命令；revision 自动取 `git rev-parse HEAD`，改动类型按 `--changed-from` 判定）：
   `python scripts/check_pr.py evidence/pr-<issue编号> --changed-from origin/master`
5. 提交证据目录并 push。CI 会复跑统一检查覆盖生成 `check-output.txt`，并把 revision 绑定到当前提交（`GITHUB_SHA`）——旧证据、过期日志无法通过，不必手工维护 revision。

本 PR 证据目录的判定方式：master 会永久累积已合并的 `evidence/pr-<编号>/` 目录，但 CI **不 glob 工作树**——用 `check_pr.py --locate-evidence-dir` 从**本 PR 改动集**（`git diff --name-only origin/<base>...HEAD`，即本 PR 改动文件中出现的 `evidence/pr-*/` 目录）定位。历史已合并目录不在改动集、不干扰本 PR；PR 评审后更新自己的证据再 force-push 也天然覆盖。本 PR 未改动任何证据目录 → 缺证据报错；改动 ≥2 个 → 歧义报错（均拒绝不静默）。

例外通道（紧急修复等确需无证据合并）：提交 `evidence/exception.json`（`{"reason": "...", "approver": "...", "expires_at": "YYYY-MM-DD"}`，机器可判定、过期自动失效），并在 PR 模板「临时例外」栏填写同样内容；CI 识别后放行但打印警告。
