# Local Dots V1.0 — 从手机给本机安排任务

> 安装一次，之后每天只需启动服务并打开网页。
> 设计方案文档：`###LocalDots｜Wi.txt`（仓库根目录）。

全部操作都在本机回环地址（127.0.0.1）上完成。外部网络无法直接访问服务。

---

## 1. 这是什么

Local Dots 住在你的 Windows 电脑里，由 3 部分组成：

- **秘书**：聊天入口。它可以读取授权目录里的文件（只读），帮你发任务。
- **引擎**：执行任务的后端。有 2 种：codex（命令行工具）和 jarvis（agent 框架）。
- **软件工厂**：自动完成 GitHub 仓库开发任务的后台流程。用法见第 9 节。

你在手机或网页上发任务。电脑在后台干活，自动回复结果。

## 2. 一次性安装

只执行一次。前置条件：

- Python 3.12 或更高版本
- 终端里 `python` 命令可用

### ① 安装本项目

```powershell
cd <local_dots 仓库所在目录>
pip install -e .
```

### ② 安装 Jarvis 依赖

codex 引擎不需要这一步。Jarvis 是独立仓库 `newkicar/truly-jarvis`，直接从 GitHub 安装：

```powershell
pip install "https://github.com/newkicar/truly-jarvis/archive/refs/heads/main.zip"
```

以前装过 Jarvis 时，不要重复安装。先确认以下内容：

1. 运行 `python -c "import jarvis; print(jarvis.__file__)"`。输出路径说明当前环境已有 jarvis，可跳过本步。
2. 用本地克隆加 `pip install -e .` 安装过 jarvis 时，不要再执行 zip 安装。zip 安装会写入一份固定的远程副本，本地修改将失效。
3. jarvis 装在别的环境时，用那个环境的 pip 安装 local_dots。两个包必须在同一个 Python 环境里：

   ```powershell
   D:\path\to\venv\Scripts\python -m pip install -e .
   ```

### ③ 创建配置文件

把 `.env.example` 复制为同目录的 `.env`，用任意编辑器打开：

- 必改 `LD_API_TOKEN`。这是网页和接口的访问口令，换成你生成的随机字符串。
- 必改秘书模型 3 行：`LD_SECRETARY_MODEL`、`LD_SECRETARY_BASE_URL`、`LD_SECRETARY_API_KEY`。改成你自己模型网关的值。
- `LD_SECRETARY_AUTHORIZED_DIRS` 改成本机实际存放文件的目录。
- 其余选项保留默认值。

### ④ 检查 2 个引擎

在 cmd 里输入 `codex --version`。

- 输出版本号，说明 codex 就位。codex 还需要一个可用的 OpenAI 兼容模型网关。作者机器上是 mimo2codex，地址 127.0.0.1:8788。
- jarvis 已在第 ② 步用导入命令验证。它还需要模型服务可达。服务不可达时，jarvis 任务会失败。检查跑模型的机器已开机且网络通畅，或暂时改用 codex 引擎。

一次性安装完成。

## 3. 每天怎么启动

### 方式 A：手动启动

打开一个终端窗口，运行：

```powershell
cd <local_dots 仓库所在目录>
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

看到 `Uvicorn running on http://127.0.0.1:8000` 说明启动成功。保持窗口打开，关闭窗口会停止服务。

### 方式 B：登录时自动启动（推荐）

注册一次，之后每次登录 Windows 都会自动启动服务。8000 端口被占用时，自动启动会跳过。

```powershell
powershell -File scripts\localdots_autostart.ps1 register
```

管理命令：

```powershell
powershell -File scripts\localdots_autostart.ps1 status   # 查看自启配置和服务状态
powershell -File scripts\localdots_autostart.ps1 remove   # 移除自动启动
```

自动启动脚本按这个顺序查找 Python：脚本 `-Python` 参数 > `LD_PYTHON` 环境变量 > PATH 中的 `python`。

电脑里直接输入 `python` 就能启动 Python 时，不需要任何配置。否则注册时用 `-Python` 参数指定路径：

```powershell
powershell -File scripts\localdots_autostart.ps1 register -Python "C:\你的路径\python.exe"
```

检测服务是否在运行（任意终端）：

```powershell
Invoke-RestMethod http://127.0.0.1:8000/api/health -Headers @{ Authorization = "Bearer <你的LD_API_TOKEN>" }
```

返回 `ok` 说明服务正常。

想把隧道也设为登录时自动启动，见第 7 节。把仓库的 `scripts\cloudflare_quick_autostart.bat` 复制进启动文件夹。启动文件夹用 `Win+R` 打开，输入 `shell:startup`。把文件改名为 `localdots_tunnel_autostart.bat`。

每次登录会自动启动 quick 隧道，免账号免凭据。地址写入仓库根目录的 `cf_quick_url.txt`，并经 ntfy 推送到手机（主题 `local_dots-thomas8717`，见第 7 节）。启动过程记录在 `cf_autostart.log`。QUIC 被网络拦截时，脚本自动降级 HTTP/2（TCP/443）并重试 1 次。Cloudflare 失败（如 429 限流）时，脚本自动兜底 Tailscale serve 并推送固定的 ts.net 地址（见第 7 节）。

注意：bat 文件写死了仓库绝对路径。仓库搬家时，先修改 bat，再重新复制。

开机时没有网络，脚本会持续等待 10 分钟。cloudflared 自动重连后，脚本补写 `cf_quick_url.txt` 并推送地址给手机。

## 4. 网页怎么用

浏览器打开 **http://127.0.0.1:8000/**。登录页输入 API Token，点击「进入」。Token 的值是 `.env` 里的 `LD_API_TOKEN`。

页面顶部显示引擎状态条，列出各引擎的安装与版本状态。左侧是对话列表，点击「＋ 新对话」开始新对话。底部标签栏有 6 个标签：聊天、任务、审批、结果、Agent、工厂。

| 标签 | 你能做什么 |
| --- | --- |
| 聊天 | 给秘书发任务、提问题、追问、取消任务。秘书只读授权目录，会查文件 |
| 任务 | 查看任务列表和详情：状态、结果、副作用清单。运行中的任务可点击「取消任务」 |
| 审批 | 处理等待审批的任务。也可切换代审模式：手动、有限代审、YOLO 全放行 |
| 结果 | 查看已完成任务的输出 |
| Agent | 查看和管理 Agent 目录：审批、拒绝、启停。字段与自定义 Agent 见第 10 节 |
| 工厂 | 软件工厂的监控与控制。用法见第 9 节 |

发任务的方法：在秘书输入框里用中文写指令，可以指定引擎（codex 或 jarvis）。默认引擎是 jarvis。要用 codex，必须在消息里写明。

状态自动刷新，不需要手动刷新页面。

## 5. 任务从提交到完成：你会看到的状态

```text
queued → running → reported（成功）/ failed（失败）/ cancelled（你取消）
                     └→ waiting-approval（等你审批，超时自动拒绝）
```

- 任务输出写在 `workspace\<任务号>\` 里。结果在任务详情里查看。
- 任务与运行记录保存在 `data\`（tasks.db 等）。删除这些文件不影响服务运行，只清空历史记录。
- jarvis 引擎的任务在重启后从断点恢复。codex 引擎的子进程跨重启不存活，重启后标为 `interrupted`。你可以追问继续。

## 6. 常见问题

1. **网页提示「连接失败」** → 服务没有运行。按第 3 节启动服务。也可以用 `status` 命令检查 8000 端口是否占用。
2. **网页提示「Token 失效」（401）** → 输入的 Token 与 `.env` 里的 `LD_API_TOKEN` 不一致。重新复制后再输入。
3. **codex 任务显示「系统找不到路径 / os error 3」** → 路径缺陷已修复。保持 `18e97f4` 之后的代码，重启服务。也可以检查本机是否存在 codex 命令行工具。
4. **jarvis 任务失败（超时 / 连不上模型）** → jarvis 指向的模型服务不可达。检查跑模型的机器已开机且网络通畅，或暂时改用 codex 引擎。
5. **登录时出现黑色 cmd 窗口** → 这是自动启动脚本的已知限制。保留窗口，服务正常运行。关闭窗口会停止服务，下次登录会重新启动。

## 7. 手机远程使用（Cloudflare 隧道）

服务只监听 `127.0.0.1:8000`，公网无法直接访问。想用手机操作，就走 Cloudflare 隧道：手机 → Cloudflare 网络 → 本机的 `127.0.0.1:8000`。本机不开放任何新端口。

随登录自启的隧道是三段式链路：先走 Cloudflare quick tunnel；Cloudflare 失败（如 429 限流）时，脚本自动兜底 `tailscale serve`，把本机服务发布到你的 tailnet（WireGuard 加密 + 账号鉴权，不公网暴露；只允许 serve，严禁 funnel），并推送固定的 ts.net 地址；两段都失败才只保留本机访问。细节与故障排查见 `PHONE_README.md`。

### 7.1 quick 隧道（临时验证）

```powershell
powershell -File scripts\cloudflare_tunnel.ps1 quick
```

窗口里出现 `https://xxxx.trycloudflare.com` 链接。手机浏览器打开它，在网页输入 Token，就能使用。

警告：quick 链接没有身份核验，拿到链接的人都能访问。停止命令（Ctrl+C 或关闭窗口）后链接失效。只用于开发验证，验证完成即停止。

### 7.2 quick 隧道随登录自动启动（日常推荐）

按第 3 节注册过 `localdots_tunnel_autostart.bat` 后，登录后隧道自动启动，不用再手动敲命令：

- 手机用的地址直接读仓库根目录的 `cf_quick_url.txt`（Tailscale 兜底成功时读 `tailscale_url.txt`，地址固定）。`cf_autostart.log` 记录当天启动过程。
- 地址同时经 ntfy 推送到手机：手机安装 ntfy 并订阅 `https://ntfy.sh/local_dots-thomas8717`。电脑开机后收到通知，点开即当天地址。ntfy 不可用时改读文件。
- quick 的 URL 每次启动都会更换，旧地址立即作废。不要存为手机书签，每次使用前读一次 `cf_quick_url.txt`。
- 开机时没有网络（例如 Wi-Fi 未连接），脚本会持续等待 10 分钟。cloudflared 自动重连后补写文件并补推地址。10 分钟后仍没有地址，脚本自动转 Tailscale 兜底（见本节开头）；两段都失败时，在网络恢复后手动再运行一次 bat。

### 7.3 命名隧道 + Access 身份核验（正式使用）

```powershell
powershell -File scripts\cloudflare_tunnel.ps1 setup
```

`setup` 打印一次性 3 步命令：`login`、`create`、`route dns`，按提示操作。它还打印 Cloudflare Zero Trust 控制台的 Access 配置步骤：放行指定身份、强制多因素认证（MFA）。

配置完成后，前台运行隧道：

```powershell
powershell -File scripts\cloudflare_tunnel.ps1 run
```

手机访问 `https://<host>.<你的域名>`。不在放行名单或未做 MFA 的人进不来。进入后，后端照常校验 Token（双保险）。想开机常驻就运行 `register`（默认不注册，保留与否由你决定）。

随时体检：`powershell -File scripts\cloudflare_tunnel.ps1 status`（只读，无副作用）。

## 8. 安全须知

- 服务**只监听 127.0.0.1:8000**，外部网络无法直接访问。Token 泄露也只在本机可用。远程访问走第 7 节的 Cloudflare 通道。
- 警告：Access 策略（指定身份 + MFA）启用之前，禁止把 quick 链接用于正式工作。quick 链接没有身份核验。
- 不要手动修改 `~/.codex/config.toml`。codex 的配置由 CLI 自己管理，Local Dots 只是它的调用方。
- 任务默认只读。触发敏感操作时，任务停在等待审批状态。审批通过后任务才继续执行。审批是最后一道保险，不要跳过。

## 9. 软件工厂

软件工厂自动完成 GitHub 仓库的开发任务。你对秘书说一句需求，它分析、拆单、开发、评审、合并，最后把结果送回对话。

工厂面板只做监控和控制，不是任务入口。任务入口是秘书对话。

### 9.1 工作流程

```text
提交需求 → Planner 分析 → 创建 Issue → 独立开发 → 独立评审 → 持续集成（CI）
    → 合并 → 主分支验证 → 结果回对话 → 清理工作区
```

合并一步只在仓库的 `auto_merge` 为 `true` 时由系统执行（见 9.9）。

- Planner 是只读任务：不写文件、不改代码。它把请求拆成 1 至 12 个 Issue。
- 每个 Issue 使用独立工作区（git worktree）和独立分支。分支名格式：`factory/issue-<编号>`。
- 评审任务另起线程运行，不在开发线程里自查。评审结论与代码版本（head SHA）绑定，代码更新后要重新评审。
- 合并要求必需检查全部通过。未配置必需检查时，系统拒绝判定通过，不会合并。
- 主分支验证失败时，系统触发熔断，停止派发该仓库的新任务。解除方法见 9.8。
- 经秘书提交的请求，终态结果回推来源对话。其余请求只记录，不回推。
- 清理器定期扫描已完成的工作区。默认只列出可删除项，实删要 9 项安全条件全部通过。
- 每个环节的执行者登记在 Agent 目录里（captain 写代码、reviewer 评审、planner 规划、triage 分诊）。身份与配合关系见第 10 节。

### 9.2 前置条件

- gh 命令行工具已安装并登录。运行 `gh auth status` 检查。工厂调用 gh 访问 GitHub，凭据只保存在本机 gh 中。
- codex 引擎可用。工厂引擎读取 `LD_FACTORY_ENGINE` 配置，默认 `codex`。
- 模型网关在运行。codex 引擎依赖它。
- Local Dots 服务已启动。

工厂引擎指向未安装的引擎时，任务滞留原状态，系统记录原因。系统不会自动改用其他引擎。

### 9.3 配置选项

`.env` 中与工厂有关的选项。全部可以保留默认值：

| 选项 | 默认值 | 作用 |
| --- | --- | --- |
| `LD_FACTORY_ENGINE` | `codex` | 工厂引擎。开发、评审、规划、分诊 4 个角色都跟随此配置 |
| `LD_FACTORY_GH_BIN` | 空 | gh 完整路径。空值表示从 PATH 查找 |
| `LD_FACTORY_SCHEDULER_ENABLED` | `true` | 是否启用工厂调度循环 |
| `LD_FACTORY_SCHEDULER_INTERVAL_S` | `300` | 调度循环间隔，单位秒 |
| `LD_FACTORY_ROLLING_LIMIT` | `2` | 工厂同时执行的任务数上限（跨仓库合计） |
| `LD_FACTORY_JANITOR_ENABLED` | `true` | 是否启用清理器循环 |
| `LD_FACTORY_JANITOR_INTERVAL_S` | `3600` | 清理器循环间隔，单位秒 |
| `LD_FACTORY_GATEWAY_PROBE_ENABLED` | `true` | 派发前探测模型网关健康状态 |

工厂并发还受 `LD_MAX_CONCURRENT_RUNS` 限制，有效并发取两者的交集。

工厂状态和事件记录保存在 `data\factory.db`。升级前建议备份这个文件。

### 9.4 第 1 步：接入仓库

前置条件：gh 已登录；目标仓库在 GitHub 上可访问。

1. 打开网页。
2. 点击「工厂」标签。
3. 点击「接入仓库」。
4. 在「仓库全名」输入 `owner/repo` 格式的仓库全名。
5. 「基线分支」留空时，系统自动探测仓库默认分支。
6. 点击「注册并克隆」。

系统把仓库克隆到 `data\repos\<owner>__<repo>`。同名目录已存在时直接复用。克隆或探测失败时，页面显示错误，系统不写入登记记录。仓库已登记时，系统返回冲突提示。

新接入的仓库默认不启用工厂跟进。

### 9.5 第 2 步：启用工厂跟进

「工厂跟进」复选框决定工厂是否处理该仓库。关闭时，发现、派发与合并都跳过该仓库。

1. 在工厂面板找到目标仓库。
2. 勾选「工厂跟进」。
3. 阅读确认框中的自治档位提示。
4. 点击「确认开启」。

系统恢复该仓库的任务派发。自动合并仍受该仓库的 `auto_merge` 配置约束（见 9.9）。

取消勾选「工厂跟进」即停止跟进。停止时确认框提供 3 种处理方式：

- A：只停止新派发与新合并，执行中的任务跑完。
- B：停止新派发，并暂停执行中的 Issue（默认）。
- C：在 B 的基础上取消执行中的任务（全停）。

停止只暂停新工作，登记记录与工作区保留。停止不等于删除。重新勾选「工厂跟进」后，暂停的 Issue 按暂停前状态恢复。

### 9.6 第 3 步：提交任务

对秘书说一句自然语言，写明仓库全名和现象。示例：「newkicar/truly-jarvis 有个 bug：……」。秘书调用 intake 工具异步提交请求。

也可以直接调用接口：`POST /api/factory/intake`，参数为 `repo_id`（仓库全名）和 `description`（需求描述）。接口返回 202，表示请求已受理。

仓库必须已接入（见 9.4）。仓库未接入时，秘书返回已接入仓库的清单。

重复提交同一仓库的相同描述时，系统不会重复建单。幂等键按仓库和描述内容计算。

Planner 分析失败时，请求进入 `plan_failed` 状态，系统不创建 Issue。失败原因记录在请求里。

### 9.7 自治档位

档位决定故障恢复时机器和人的分工。每个仓库单独设置，修改后立即生效。

| 档位 | 名称 | 行为 |
| --- | --- | --- |
| `full` | 全托管 | 失败的 Issue 自主终止：系统记录原因并终止 Issue。零人工决策点 |
| `ai-first` | AI 先判 | AI 分诊：高置信度自动处置，低置信度升级人工 |
| `human` | 人决策 | 一切升级人工 |

默认档位是 `full`。`full` 档下，系统自主终止失败的 Issue。启用工厂前确认你能接受这一点。

点击仓库行的「自治」按钮打开配置框。你可以修改档位和每仓库并行度。并行度取值 1 至 16（含）。留空时继承全局并发上限 `LD_FACTORY_ROLLING_LIMIT`。

「自治」对话框里还有「审计查看」按钮。它显示最近 50 条自主处置事件。

### 9.8 监控与干预

| 操作 | 入口 | 说明 |
| --- | --- | --- |
| 查看仓库状态 | 工厂面板列表 | 显示跟进选项、档位徽章、熔断状态 |
| 查看 Issue 全貌 | 工厂面板监控台 | 简报、项目、工作区、最近事件 |
| 查看事件流水 | 工厂面板监控台 | 可按 Issue、仓库、对话过滤 |
| 解除阻塞 | BLOCKED 卡片 | 填写解除理由（必填），可勾选「解除后重新派发」，点击「解除阻塞」 |
| 清除熔断 | 「清除熔断」按钮 | 主分支验证失败后出现。清除后该仓库恢复派发 |
| 测试战役 | 「手动触发战役」按钮 | 对指定提交运行测试战役，查看缺陷计数与结论 |

Issue 进入 BLOCKED 状态时，系统暂停该 Issue 并记录原因。你在 BLOCKED 卡片上决定是否解除阻塞。解除后，Issue 回到阻塞前状态，随原有流程重新派发。

### 9.9 合并与质量门禁

- 必需检查按仓库配置。配置接口：`POST /api/factory/required-checks`，字段为 `pre_merge` 与 `post_merge`。
- 未配置必需检查时，系统按保守策略处理：拒绝判定检查通过，不会合并。
- 字符串条目（如 `"ci"`）没有声明可信来源，系统对该检查项永久拒判。
- 字典条目 `{"name": "ci", "app_id": 43}` 声明可信来源。系统只认携带该 app id 的检查。
- 来源不符或缺失时，系统拒绝判定。配置非法时整次拒绝，原配置保持不变。
- 合并租约按（仓库 + 基线分支）持久化。服务重启后，串行约束仍然生效。
- 仓库的 `auto_merge` 为 `true` 时，系统才尝试合并。`auto_merge` 默认 `false`，此时系统不合并 PR，你可以在 GitHub 上手动合并。
- `auto_merge` 与 `auto_clean` 目前没有网页入口。启用方法属于开发配置，见 `docs/factory-dev-guide.md`。
- 本版本只支持单实例运行。租约持有者固定为 "factory"，多个服务实例会互抢租约。

### 9.10 清理器

清理器（janitor）定期回收已完成的工作区。默认间隔 3600 秒。

- 默认只扫描并列出可删除项（dry-run），不删除任何内容。
- 实删要 9 项安全条件全部通过。任一条件缺失或未知时，系统保留目录。
- `auto_clean` 为 `true` 时，周期循环执行实删。9 项条件不变。
- 手动触发：`POST /api/factory/janitor`。`confirm=true` 时实删，否则只扫描。
- 删除失败时，系统记录事件，等待下一次周期重试。

9 项安全条件与审计细节见 `docs/factory-dev-guide.md`。

### 9.11 接口速查

全部接口需要 Bearer Token 认证。

| 接口 | 用途 |
| --- | --- |
| `GET /api/factory/status` | 工厂面板状态 |
| `GET /api/factory/dashboard` | 端到端监控台 |
| `GET /api/factory/dashboard/issues/{issue_id}` | 单个 Issue 全貌 |
| `GET /api/factory/dashboard/timeline` | 事件流水 |
| `POST /api/factory/intake` | 提交任务 |
| `POST /api/factory/repos` | 接入仓库 |
| `GET /api/factory/repo/issues` | 仓库 Issue 清单 |
| `POST /api/factory/repo/toggle` | 启用或停止工厂跟进 |
| `GET /api/factory/repo/autonomy` | 读取自治档位与并行度 |
| `POST /api/factory/repo/autonomy` | 写入自治档位与并行度 |
| `POST /api/factory/required-checks` | 配置必需检查 |
| `POST /api/factory/issues/{issue_id}/unblock` | 解除阻塞 |
| `POST /api/factory/breaker/clear` | 清除熔断 |
| `POST /api/factory/janitor` | 手动清理 |
| `GET /api/factory/audit` | 自主处置审计 |
| `POST /api/factory/campaigns` | 触发测试战役 |
| `GET /api/factory/campaigns` | 战役列表 |
| `GET /api/factory/testing/config` | 读取每仓库测试配置 |
| `POST /api/factory/testing/config` | 写入每仓库测试配置 |
| `POST /api/factory/external-agents/report` | 外部代理会话上报（见 9.14） |

### 9.12 验收状态（2026-12-17）

完整流程已在真实仓库 newkicar/truly-jarvis 验证：issue #227 → PR #232 → 合并 → 主分支 CI 通过 → 结果回到对话 → 清理完毕。

证据：`evidence/e2e-02/`，共 19 个文件，入口是 `INDEX.md`。机器完成 9 项自动能力。4 项操作员桥接与 1 项数据修正如实记录在 `INDEX.md`。

### 9.13 测试战役与测试配置

工厂面板的「测试战役」区显示战役列表。「手动触发战役」对指定提交跑一轮测试。合并后若仓库配置开了合并后审计，系统自动派一轮审计。

仓库行的「测试配置」按钮打开每仓库的测试配置。配置按仓库保存，热生效，每次派战役时重读。

- 维度：测试员写测试的角度，共 7 个。前 4 个（功能正确性、边界条件、异常与恢复、回归验证）默认开；并发与资源、集成验证、性能验证默认关，按仓库开。性能或并发即使开了，也只记「风险」，不直接定缺陷。
- 合并后审计：PR 合并后自动跑一轮。默认开。
- 合并前门禁：打开时，确认级 CRITICAL 缺陷阻断合并，HIGH 只警告。默认关。
- 确认缺陷外化：打开时，确认的缺陷自动建 GitHub issue。默认开。
- 滚动并发上限：测试流自己的并发额度，1 至 8，默认 2，不与开发流共享。
- 用例预算：每个维度的用例数建议上限，默认 40，最大 500。

测试员只许写测试代码和报告目录 `.swarm-test/`。越界改动该轮判无效。这道门靠机器查 diff，提示词只负责产出质量。

### 9.14 外部代理上报

工厂流水线之外的代理（OpenCode、Qwen、手工脚本等）也可以进入同一监控台：调用受鉴权上报接口登记会话，监控台「代理」区即显示外部行，与工厂内部代理同屏、来源可区分（行上徽章显示上报来源）。外部上报只写外部会话台账，不推进工厂 Issue 状态机，不触发合并、审批或命令执行。

接口：`POST /api/factory/external-agents/report`，Bearer Token 认证（与其余接口相同；token 只放 `Authorization` 头，不放请求体或 URL）。

请求字段：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `session_id` | 是 | 会话幂等键（≤128 字符）。同一 `session_id` 重复上报只更新同一行 |
| `source` | 是 | `opencode` / `codex` / `manual` |
| `status` | 是 | `running` / `waiting` / `blocked` / `completed` / `failed` / `cancelled` |
| `name` | 否 | 代理名（≤120 字符），显示用 |
| `role` | 否 | 角色（≤120 字符） |
| `repo_id` | 否 | 关联仓库（≤256 字符） |
| `issue_number` / `pr_number` | 否 | 正整数 |
| `current_action` | 否 | 当前动作短文本（≤120 字符）。只报动作，不报提示词、密钥、完整工具参数 |
| `started_at` | 否 | 客户端自报开始时间（ISO-8601）。心跳时间以服务端为准 |

响应只回 `session_id` / `status` / `last_heartbeat_at` / `expires_at`。

生命周期用法：

1. 开始干活：报 `status=running`（可带 `name`、`current_action`）。
2. 阶段变化或干活期间：每 30–60 秒报一次心跳（裸 `status=running` 即可，身份字段自动保留）；阶段变化时更新 `current_action`。
3. 结束：报终态 `completed` / `failed` / `cancelled`。终态行保留 24 小时（`LD_FACTORY_EXTERNAL_AGENT_RETENTION_MIN` 可配）后自动清理；非终态外部行不过期（卡滞「需要关注」标记即清理信号；仅终态行受保留期清理、读时惰性清理）。
4. 卡滞判定：`running` 会话心跳停跳超 30 分钟，监控台标「需要关注」；恢复上报后自动解除。`waiting` / `blocked` 是安静状态，不算卡滞。

PowerShell 示例（token 从环境变量读，不落盘不打日志）：

```powershell
$env:LD_TOKEN = "你的 token"
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/factory/external-agents/report" `
  -Headers @{ Authorization = "Bearer $env:LD_TOKEN" } `
  -ContentType "application/json" `
  -Body '{"session_id":"opencode-demo-1","source":"opencode","status":"running","name":"op-code","current_action":"写测试"}'
```

curl 示例：

```bash
curl -sS -X POST "http://127.0.0.1:8000/api/factory/external-agents/report" \
  -H "Authorization: Bearer $LD_TOKEN" -H "Content-Type: application/json" \
  -d '{"session_id":"opencode-demo-1","source":"opencode","status":"running","name":"op-code","current_action":"写测试"}'
```

拒绝口径：未带或带错 token → 401；字段缺失、枚举外取值、超长、类型不符、未知字段 → 422 且不落库。

给外部代理的指令模板（贴进代理会话即可）：

```text
你在工作开始时、每个阶段变化时、以及工作期间每 30-60 秒，向
http://127.0.0.1:8000/api/factory/external-agents/report 上报一次心跳：
- 方法 POST，请求头 Authorization: Bearer <token>（token 由操作员单独给你，不要写进代码或日志）
- 请求体 JSON：session_id 固定用你的会话标识；source 填 opencode 或 codex 或 manual；
  status 填 running / waiting / blocked / completed / failed / cancelled 之一；
  current_action 填一句当前动作短文本（不要填提示词、密钥或完整工具参数）。
- 开始时 status=running 并带 name；结束时 status=completed（或 failed / cancelled）。
上报响应只回 session_id / status / last_heartbeat_at / expires_at，收到即可，无需重试成功响应。
```

### 参考文档

- `docs/factory-dev-guide.md`：写给开发者和 Agent 的工厂指南。
- 设计基线：仓库根 `Local_Dots_Software_Factory_Implementation_Handoff_V1.0.md`。
- 领域术语表：`CONTEXT.md`。

## 10. Agent 目录

Agent 目录是系统能执行的全部 Agent 的花名册。一张卡片一个 Agent，按状态分组显示。花名册由系统维护：内建 Agent 启动时写入，自定义 Agent 靠同步扫描目录发现并登记。

### 10.1 一张卡片怎么读

- 引擎：这个 Agent 使用的引擎和配置档。
- 来源：`builtin` 是内建；`user` 是用户自定义；`project` 是从项目目录发现的。
- 调用：`direct` 能直接当顶层执行体启动；`delegated_only` 只能接受上层 Agent 的委派调用，当顶层直接启动会返回错误。
- 信任：`trusted` / `pending` / `revoked`。内建起步即 `trusted`；用户级和项目级起步 `pending`，审批通过后变 `trusted`。
- 状态：只有 `available`（可用）进入路由候选。其余包括 `pending_review`（待审批）、`disabled`（已停用）、`rejected`（已拒绝）、`stale`（同步源缺失）、`unavailable`（发现失败）。

### 10.2 四个按钮

- 审批通过：把 `pending_review` 改成 `available`，同时把信任改成 `trusted`。
- 拒绝：改成 `rejected`。
- 停用 / 启用：一个开关。未停用显示「停用」，点击后状态变 `disabled`，按钮变「启用」。

按钮恒显，点击是否合法由后端状态机裁决。非法操作返回 409。例如对已可用的 Agent 再点「审批通过」就触发这个错误。

### 10.3 自定义 Agent

系统不提供创建界面。自己写 TOML，靠同步登记。

1. 用户级文件放 `$CODEX_HOME/agents/`（`$CODEX_HOME` 默认 `~/.codex`）；项目级文件放项目根目录的 `.codex/agents/`。项目级要求所属项目的信任为 `trusted`。
2. 填全 3 个必填字段：`name`、`description`、`developer_instructions`。
3. `name` 不用 `default`、`worker`、`explorer`。冲突时系统跳过该文件。
4. 运行 `python -m app.cli agents sync` 触发一轮同步。
5. 打开 Agent 目录，点「审批通过」。

规则：

- 系统只解析 TOML 元数据，绝不执行内容。TOML 损坏或缺必填字段时，系统跳过该文件并记录错误，不阻塞同目录其余文件。
- 自定义 Agent 一律 `delegated_only`，只能接受上层 Agent 的委派调用。
- 修改 TOML 后再次同步。文件 hash 变化且 Agent 已可用时，系统把它拉回 `pending_review` 重新审批。
- 自动启用开关默认关闭。打开时新发现的 Agent 直接 `available`，跳过审批。两个环境变量是 `LD_AGENT_AUTO_ENABLE_USER_PROFILES` 和 `LD_AGENT_AUTO_ENABLE_PROJECT_PROFILES`。

### 10.4 和工厂的关系

工厂的角色以内建身份登记在这份目录里：captain 在 worktree 写代码，reviewer 只读评审，planner 只读规划，triage 只读分诊，测试战役另有 coordinator 和 tester。引擎前缀跟随 `LD_FACTORY_ENGINE`。

工厂任务带 agent_id，走和秘书任务同一条路由与任务队列。某个身份被停用或不可用时，工厂派发在路由层被挡。