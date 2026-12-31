# Agent 错误台账

同类错误第一次出现时记录；第二次出现时转化为自动检查，规则登记到 `docs/RULES.md`。

## 登记流程

- **何时登记**：CI 红且根因是 Agent 产出问题；评审发现同类问题；偶发测试失败（重跑变绿也登记）。
- **第二次出现如何转化**：修代码的 PR 必须同时提交自动检查（架构或类型优先，其次 Lint 规则，再次测试），
  并附坏例子证明检查能拦住、好例子证明不误伤；转化完成后在 `docs/RULES.md` 登记规则 ID 与验收方式，
  台账条目的「转化成的检查」一栏回填检查名称。
- **登记责任**：造成或发现该错误的 Agent 在同一 PR 内登记，不许留给「以后」。

| 日期 | 错误类别 | 表现 | 根因 | 次数 | 转化成的检查 | 验收命令 |
|---|---|---|---|---|---|---|
| 2026-12-29 | Ruff EXE001（shebang 脚本无可执行权限） | 新脚本带 `#!/usr/bin/env python3` 但无可执行权限，触发 Ruff EXE001，PR #126 首轮 CI 红 | 本地检查口径与目标仓库 Ruff 配置不一致，推送前未按目标仓库配置验证新文件 | 1 | 已处置：删 shebang 并同步修正 kit 模板；防再发：新脚本推送前按目标仓库 Ruff 配置验证（结构性修复：本地/CI 同口径，见 #139） | `python -m ruff check scripts/check.py scripts/check_pr.py --select EXE001` |
| 2026-12-29 | 测试偶发失败（时序竞态） | `tests/test_factory_scheduler.py` 并发调度测试期望状态 BLOCKED、实际 DEVELOPING，1168 个测试中 1 个偶发失败，重跑变绿 | 时序竞态（#142 判定确认为测试侧，非调度器竞态）：`transition_task` 先 commit 任务状态落库、随后才同步通知；测试以「DB 见 task completed」为信号立即断言 issue 状态，未等 `on_task_state → finish_dev_task` 收尾链跑完，高负载下断言落在链收尾之前（commit→notify 顺序为产品有意设计，重启核对兜底崩溃窗口） | 1 | 已转化（#142）：新增事件等待辅助函数 `_await_factory_chain_done` + 测试内 `_notify` 终态链收尾 Event——issue 状态断言只在终态链完整跑完后进行（正常路径事件唤醒，15s 超时仅兜底且报错打印实际状态与事件台账尾部）；防再发规则：跨协程断言异步派生状态必须事件等待链收尾，不得见「先 commit 的中间态」即断言 | `python -m pytest tests/test_factory_scheduler.py -q` |
| 2026-12-30 | 测试环境中毒（tmp_workspace 内只读 .git 残留） | #140 修复验证期间：CI 模拟在 `tests/tmp_workspace/ci-sim-empty/` 内建临时 git 仓库后，**每个** pytest 会话（含全量套件 1236 例、定向 44 例）在 setup 阶段即 PermissionError 崩溃，波及未触碰文件；单独重跑仍全错，非偶发 | git 在 Windows 对 `.git` 内部分文件置只读；conftest 会话 fixture `_clean_tmp_workspace` 用裸 `shutil.rmtree(child)`，`os.unlink` 被拒 → 残留毒化之后所有会话 | 1 | 已处置：递归清除只读属性后删除残留（定向 44 passed、全量重跑全绿，见 #140 修复章节 F3/F4）；防再发：tmp_workspace 内含 .git 的模拟清理须先递归清只读、或把模拟仓库放到 tmp_workspace 之外；待转化：conftest 清理健壮性（rmtree onexc 清只读）自动化检查，二次出现时实施 | `python -m pytest tests/test_check_pr.py -q`（中毒时 setup 即错，可立即暴露） |
| 2026-12-30 | 测试引擎选择（PATH 垫片致守卫静默换引擎） | #157 开发期间：原生解码守卫首版复用 `_find_powershell()`（shutil.which），对「无 BOM + GBK 破坏语法」坏例子竟判 0 错通过（守卫红/绿证明失效）；同一坏文件用真 5.1 直接解析为 1 错 | `shutil.which("powershell")` 按 PATHEXT 命中 PATH 靠前的 `C:\Tools\powershell.bat` 垫片（转发 pwsh 7）；pwsh 7 对无 BOM 文件默认按 UTF-8 解码，永远测不出 5.1 按系统 ANSI/GBK 解码的问题 | 1 | 已转化：`_find_powershell_51()` 显式定位 `%WINDIR%\System32\WindowsPowerShell\v1.0\powershell.exe` + 解析脚本输出 `PSVERSION=` 且测试断言宿主主版本为 5——守卫自身防引擎被垫片偷换（坏例子红/好例子绿双向证明见 evidence/pr-157/assertions.json） | `python -m pytest tests/test_ps1_parse_guard.py -q` |
| 2026-12-31 | Ruff PLW1510（subprocess.run 缺显式 check） | #164 交付自验：归档进 evidence/pr-164/ 的循环脚本 guard_loop.py 用 `subprocess.run(...)` 未显式 `check=`，触发 Ruff PLW1510，`python scripts/check.py --fast` 现场红（exit 1） | 证据脚本按「可复跑」要求归档进仓库后，未先按目标仓库 Ruff 配置验证该新文件（与 2026-12-29 EXE001 同族：新文件入仓前未按目标仓库口径检查） | 1 | 已处置：补 `check=False` 后 fast 重跑全绿；防再发：归档进仓库的辅助脚本先过 `python scripts/check.py --fast` 再提交 | `python scripts/check.py --fast` |
| 2026-12-31 | HTML 属性注入（esc() 不转义引号） | #168 开发产出：`esc()` 沿用 DOM 序列化约定（textContent→innerHTML 只转义 `& < >`），agent_id/issue_title/分支/worktree 路径等动态值进 `title="..."` 属性时，含 `"` 的值可逃逸属性注入事件属性（`onmouseover=`/`onload=` 形态）——独立验证 Agent 发现（NOTES-1），dcacc66 修复 | `esc()` 按文本节点上下文设计，未考虑属性值上下文；开发侧 DOM 桩 driver 未覆盖引号注入形态，自测未暴露 | 1 | 已转化：`esc()` 改纯字符串转义（显式转义 `"` 与 `'`，文本节点上下文无害）+ `test_factory_dashboard_escapes_quotes_in_attributes` 双向锁定（恶意值渲染后无事件属性形态、title 值以转义形态完整保留） | `python -m pytest tests/test_web_ui.py -q -k escapes_quotes_in_attributes` |
| 2026-12-31 | 异步刷新竞态（旧请求失败污染新画面） | #168 开发首版：两次刷新并发时，旧请求（seq=1）在新请求（seq=2）成功之后才失败，会在已上板的新数据上挂「刷新失败」横幅——独立验证 Agent 发现（NOTES-2），dcacc66 修复 | 失败处理未核对请求序号，任何晚到失败都被当当前状态；竞态测试只覆盖「旧响应晚到盖数据」路径，未覆盖「旧失败晚到污染横幅」路径 | 1 | 已转化：失败分支加序号守卫（过期失败不挂横幅；最新请求真失败仍正常挂横幅，守卫不误伤）+ `test_factory_stale_failure_does_not_banner` 两阶段锁定 | `python -m pytest tests/test_web_ui.py -q -k stale_failure_does_not_banner` |
