# PHONE_README — 手机操作 Local Dots 完全指南

> 本文档只讲"手机远程连接"。电脑端的安装、日常启动见 `README.md`；
> 设计背景与验收记录见 `docs/cloudflare-blueprint.md`。
>
> 正式使用前必须先完成"路径 B"的 Access 身份核验 + MFA，在此之前 quick 链接仅限自己临时验证。
>
> 当前状态（2026-11-05 实测）：quick 路径已加**开机自启**（§2 第 5 条）：登录后隧道
> 自动起，URL 写入仓库根 `cf_quick_url.txt`；公司网络拦 QUIC/UDP 的日子脚本自动降级
> HTTP/2（TCP/443）重试，当天已实测走降级路径、手机 200 全通。命名隧道 `login` 的证书
> 下载在本机网络仍不稳（TLS reset/timeout，见 §3.1 故障③），修通前用 quick 顶着。

## 0. 原理（一句话说清）

服务只监听本机回环 `127.0.0.1:8000`，外网打不进来；手机访问走 Cloudflare 隧道：

```
手机浏览器 → Cloudflare 网络（Access 身份核验 + MFA）→ 本机 cloudflared 隧道 → 127.0.0.1:8000
```

- **本机不新增任何入站端口**（防火墙不用开）。
- 即使有人进了隧道，后端仍会校验 API Token（`.env` 里的 `LD_API_TOKEN`）——双保险。
- 模型服务端口 8788（mimo2codex）永远只绑回环，公网不可达。

## 1. 手机端操作前的电脑端预检（每次都要做）

1. **服务在跑**：电脑浏览器打开 `http://127.0.0.1:8000` 能正常登录，
   或执行 `powershell -File scripts\cloudflare_tunnel.ps1 status` 看到 8000 回环 LISTEN。
2. **cloudflared 就位**：仓库根目录有 `cloudflared.exe`（二进制不入库，本机自备）。
   缺失时不再被入口脚本拦截：启动文件夹 bat 链路与直跑 ps1 都会进入自启脚本，
   打印 `[X] cloudflared.exe not found at <路径>`（经 bat 链路时连同后续兜底日志
   一起落入仓库根 `cf_autostart.log`），随即自动转 Tailscale 兜底（§2 第 5 条②：
   `tailscale serve --bg 8000` 发布到 tailnet，成功写 `tailscale_url.txt` 并推 ntfy）；
   兜底也失败则放弃隧道、只保留本机 `http://127.0.0.1:8000`，脚本非零退出，
   原因留痕 `cf_autostart.log`（§2 第 5 条③）。

   注册过隧道自启的机器（§2 第 5 条）：服务和隧道都是登录时自动起的
   （启动文件夹里 `localdots_autostart.bat` + `localdots_tunnel_autostart.bat`）——先看仓库根
   `cf_quick_url.txt` 是否当天生成、`cf_autostart.log` 末尾是否 OK，缺了才手动补跑
   `localdots_tunnel_autostart.bat`，不必每次从头做这三条预检。
   注意：启动文件夹里的 bat 是注册时复制的副本，仓库脚本更新后需重新复制一份
   才生效（旧副本可能仍带已删除的 cloudflared.exe 预检）。

3. **清掉死代理残留**：本终端若被注入过失效代理（如 AI 代理 exec 会话留下的
   `HTTP_PROXY/HTTPS_PROXY/ALL_PROXY=http://127.0.0.1:9`），cloudflared 直连会挂死。
   `scripts\cloudflare_tunnel.ps1 quick` 已内置清理；手动直调 `cloudflared.exe` 的，
   需自己在同一窗口先 `Remove-Item env:HTTP_PROXY,env:HTTPS_PROXY,env:ALL_PROXY` 再跑。

## 2. 路径 A：quick 临时链接（只用于验证连通，无 MFA）

1. 电脑端执行：

   ```powershell
   powershell -File scripts\cloudflare_tunnel.ps1 quick
   ```

2. 窗口打印一个 `https://xxxx.trycloudflare.com` 临时地址，**手机浏览器打开它**。
3. 网页输入框填入 `.env` 里的 `LD_API_TOKEN`，登录即用。

   ⚠️ 三条铁律：
   - 该链接**没有身份核验，谁拿到谁都能进**，只发给你自己；
   - Ctrl+C / 关窗口 / 电脑重启即停，URL 立即失效（每次 quick 都是新 URL）；
   - 仅限开发验证，**正式工作一律走路径 B**。

4. **预热期 30–90 秒**：刚打印的 URL 首访可能报 1033 / 一直转圈，属正常
   （Cloudflare 节点还在拉齐路由），等 1 分钟再试即可。

5. **长期挂着（推荐：开机自启）**：把仓库的 `scripts\cloudflare_quick_autostart.bat` 复制进
   启动文件夹（`Win+R` → `shell:startup`），改名 `localdots_tunnel_autostart.bat`。
   之后每次登录自动跑**三段式**隧道自启：

   - **① Cloudflare quick tunnel**：定点杀掉卡死的旧 cloudflared（不误杀其他项目的隧道）→
     清旧日志 → 隐藏方式全新启动 → 30s 内拿不到 URL 自动降级 `--protocol http2`
     （TCP/443）重试一次 → 成功则 URL 写入仓库根 `cf_quick_url.txt`
     （当天生成的才是有效地址，旧的随重启作废），经 ntfy 推送到手机后结束。
     这一段成功就结束，不碰 Tailscale。
   - **② Tailscale 兜底（① 失败时自动）**：Cloudflare 限流（HTTP 429）或其他原因拿不到 URL 时
     ——含 cloudflared 被 429 秒退的场景（脚本快速失败，不会空等 10 分钟）——
     自动执行 `tailscale serve --bg 8000`，把本机服务发布到你的 tailnet
     （仅 tailnet 内可见：WireGuard 加密 + 账号鉴权，不公网暴露；只允许 serve，严禁 funnel），
     **固定**地址 `https://<机器名>.<tailnet>.ts.net` 写入仓库根 `tailscale_url.txt`
     （与 quick URL 不同，它不随每天重启变化，可存手机书签），经 ntfy 推送到手机后结束。
     Tailscale 未安装 / 未登录 / serve 失败时，日志写明原因后转 ③。
   - **③ 放弃隧道（两段都失败）**：只保留本机 `http://127.0.0.1:8000` 浏览器访问；
     脚本非零退出，两段各自的失败原因都记录在 `cf_autostart.log`。

   地址会经 ntfy 自动推送到手机：手机装 ntfy 并订阅 `https://ntfy.sh/local_dots-thomas8717`，
   开机收到通知点开即用。**推送内容可能来自 Cloudflare（quick URL，每天变），也可能来自
   Tailscale（固定 ts.net 地址，消息体会写明 "Local Dots via Tailscale"），收到哪个用哪个。**
   没收到通知 / ntfy 不可用时，兜底读电脑上的文件：`cf_quick_url.txt`（① 成功）或
   `tailscale_url.txt`（② 成功）；过程日志 `cf_autostart.log`（失败时末尾附 cloudflared
   stderr 尾部与日志尾部，两段失败原因均留痕）。bat 里写死了仓库绝对路径，仓库搬家要先改 bat 再重新复制。

   开机没网（Wi-Fi 没连上、飞行模式等）也没事：隧道进程在后台自动重试，
   脚本会多盯 10 分钟，cloudflared 一重连就补写 `cf_quick_url.txt`（并补 ntfy 推送）；
   10 分钟仍没 URL（或 cloudflared 已退出）就自动转 ② Tailscale 兜底；
   两段都失败才需要网络恢复后手动补跑一次启动文件夹里的 bat。

   ⚠️ **手机侧依赖差异**：走 ① Cloudflare 路径时，手机任何浏览器打开 URL 即可；
   走 ② Tailscale 兜底路径时，手机必须装 Tailscale App、登录同一 tailnet 并保持开启，
   否则 ts.net 地址打不开。

   想临时手动挂后台（不开自启）时，分离进程启动：

   ```powershell
   Start-Process -WindowStyle Hidden -FilePath ".\cloudflared.exe" `
     -ArgumentList 'tunnel --url http://127.0.0.1:8000 --no-autoupdate --logfile cf_quick.log'
   ```

   - 日志路径必须 ASCII（cloudflared 对中文路径有 bug）；仓库根 `D:\Python Project\local_dots`
     是 ASCII，写到根目录即可（`cf_quick.log` 已 gitignore）。
   - 每次启动都是新 URL、旧的作废——重读日志拿新地址；停：`Stop-Process -Name cloudflared`。

## 3. 路径 B：正式命名隧道 + Access 身份 + MFA（一次性 setup）

> **重要**：`setup` 子命令只**打印**下面这些命令，不替你执行
> （`login` 是交互式浏览器授权、`route dns` 要用你自己的域名，都不能自动化）。
> 先在仓库根跑一遍 `powershell -File scripts\cloudflare_tunnel.ps1 setup` 看指引，
> 然后按本节逐条手动执行。

### 3.1 登录 Cloudflare（一次性）

```powershell
.\cloudflared.exe tunnel login
```

- 自动打开浏览器：登录你的 Cloudflare 账号（免费注册即可）→ 点 **Allow**；
- **点完 Allow 后终端什么都别按（不要 Ctrl+C）**：CLI 要等授权回调、
  自己下载凭据。成功标志是终端打印
  `Successfully generated new tunnel certificate` 并列出下一步命令；
- 凭据写入 `C:\Users\<你的用户名>\.cloudflared\`。

**常见故障 ①：终端报 `Failed to write the certificate ... context deadline exceeded`**
（公司网络很常见：浏览器走代理能通，CLI 直连被拦）：

1. 此时**浏览器会代你下载证书文件**（到下载目录，形如 `cert.pem`）；
2. 把它复制为 `C:\Users\<你的用户名>\.cloudflared\cert.pem`；
3. 若后续 `create` 还报找不到 credentials/token，说明账号凭据 JSON 也没写全，
   需要**带代理重登**（见下方"代理"小步）。

**常见故障 ②：终端一直停在 `Waiting for login...` 后被自己 Ctrl+C 了**
→ 等于凭据没写，重做本步即可；重做时同样**不要提前掐**。

**验证凭据已就位：**

```powershell
dir $env:USERPROFILE\.cloudflared\
```

应看到 `cert.pem` 和/或 `cloudflared-*.json`。

**代理小步（仅当上面出过 ① 且凭据不全时做）：**

```powershell
# 查公司代理地址（浏览器就是用这个出网的；形如 10.x.x.x:8080）
(Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings').ProxyServer
```

```powershell
# 在同一个 PowerShell 窗口里设代理再重登
$env:HTTPS_PROXY="http://<代理地址>"
$env:HTTP_PROXY="http://<代理地址>"
.\cloudflared.exe tunnel login
```

（查出来为空 = 系统未配代理，那说明是公司 DNS/防火墙拦 CLI：换个干净网络
比如手机热点再试，成功一次即可，凭据落盘后以后不再需要。）

**常见故障 ③：浏览器点完 Allow，终端却一直 `Waiting for login...`，`~\.cloudflared\` 始终空**
（2026-11-04 本机实测命中）：浏览器授权能通，但 CLI 自己直连
`login.cloudflareaccess.org` 下载证书时被网络层 TLS 掐掉（reset/timeout），与代理无关。
处置：

1. 错峰重试（有随机成功窗口，换个干净网络更稳）；成功一次凭据即落盘，以后不再需要；
2. 备选（尚未实测）：**API Token 免交互**——Cloudflare 控制台 My Profile → API Tokens
   建 token，写入 `$env:USERPROFILE\.cloudflared\cfcli.json` 或设 `CLOUDFLARE_API_TOKEN`
   环境变量，之后 `tunnel create localdots` 等命令走 API、免浏览器。

### 3.2 创建命名隧道 + 绑定域名（一次性）

```powershell
.\cloudflared.exe tunnel create localdots
```

打印一个 UUID（记下来排障用）。

```powershell
.\cloudflared.exe tunnel route dns localdots <host>.<你的 Cloudflare 域名>
```

⚠️ **前提：名下要有一个托管在 Cloudflare 的域名**（免费 DNS 套餐即可），例如
域名是 `example.com` 就执行 `.\cloudflared.exe tunnel route dns localdots dots.example.com`。
**没有域名**：命名隧道这条路暂时走不通——先用路径 A 的 quick 顶着，
或确认公司 Cloudflare 账号下有没有可用 zone。

### 3.3 Zero Trust 控制台建 Access 策略（一次性）

按 `setup` 打印的指引（细节见 `docs/cloudflare-blueprint.md`）：

1. 应用安全与网络 → Access → 应用程序 → **Add an application → Self-hosted**
   → 选 Cloudflare Tunnel `localdots`（Service `http://127.0.0.1:8000`）；
2. 策略：放行**仅你的账号邮箱** + **强制 MFA**（TOTP/Passkey）；
3. 记住：Access 是**入口层**不是权限层——后端 API Token 校验照旧，双保险。

### 3.4 启动并使用

```powershell
powershell -File scripts\cloudflare_tunnel.ps1 run
```

- 前台运行：关终端即停；启动前脚本会打印**黄色提醒**——先确认 Access 策略已生效，
  否则链路只有 Token 一道门；
- 需要开机常驻才执行 `powershell -File scripts\cloudflare_tunnel.ps1 register`
  （**默认不注册**，反悔用 `remove`）。

手机：浏览器打开 `https://<host>.<你的域名>` → 先过 MFA → 再填 Token 登录。
不在放行名单或没做 MFA 的人进不来。

## 4. 体检与故障排查

随时体检（只读、无副作用）：

```powershell
powershell -File scripts\cloudflare_tunnel.ps1 status
```

它会报：cloudflared 是否在跑、8000/8788 是否仍仅回环、配置文件有无密钥类字段、
凭据与自启状态。

| 现象 | 原因 / 处理 |
|---|---|
| `login` 报 `Failed to write the certificate ... deadline exceeded` | 公司网络拦 CLI；浏览器已代下证书 → 复制到 `\.cloudflared\cert.pem`；凭据 JSON 缺就带代理重登（§3.1 代理小步） |
| 终端停在 `Waiting for login...` 被 Ctrl+C | 凭据没写全，重做 login，这次别掐 |
| `create` 报 `No file cert.pem ...` | 凭据没就位（目录空/缺 cert.pem）→ 按 §3.1 修复后再 create |
| 手机打不开 | 电脑端隧道没跑（status 看 cloudflared）；quick 手动版看那个终端还开着吗，自启版看 `cf_autostart.log` 末尾与 `cf_quick_url.txt` 是否当天生成 |
| 隧道通但 401 / Token 失效 | 手机填的 token 和 `.env` 的 `LD_API_TOKEN` 不一致，重新复制 |
| quick URL 突然失效 | 正常：quick 每次执行生成新 URL，Ctrl+C 后旧的作废 |
| 手机连不上旧 quick URL | quick URL 每次启动即换、旧的立即作废——读 `cf_quick_url.txt` 拿当天新地址（§2 第 5 条） |
| 自启没起来 / `cf_quick_url.txt` 是旧的 | 手动补跑一次启动文件夹里的 `localdots_tunnel_autostart.bat`（`cmd /ch 执行）；看仓库根 `cf_autostart.log`（失败时末尾附 cloudflared stderr 尾部与日志尾部，兜底段失败原因亦留痕） |
| 30s 拿不到 URL（QUIC 被拦） | 脚本会自动降级 `--protocol http2`（TCP/443）再试 30s；两轮都失败多为 UDP+TCP443 双拦或 DNS 问题，换干净网络（手机热点）再试 |
| 开机没网（Wi-Fi 没连上 / 飞行模式） | 隧道进程自动重试，脚本多盯 10 分钟，cloudflared 重连后自动补写 `cf_quick_url.txt`（并补 ntfy 推送）；10 分钟仍没 URL 自动转 Tailscale 兜底（§2 第 5 条②）；两段都失败才在网络恢复后手动补跑 bat |
| 开机没收到 ntfy 通知 | 手机 ntfy 是否订阅了 `https://ntfy.sh/local_dots-thomas8717`（主题名需完全一致）且允许通知；电脑端看 `cf_autostart.log` 末尾的 `[OK] pushed URL to phone` / `[..] ntfy push failed`；兜底直接读 `cf_quick_url.txt`（或兜底成功时的 `tailscale_url.txt`） |
| 收到「Local Dots via Tailscale: https://xxx.ts.net」推送 | 不是故障：Cloudflare 段被限流/失败（如 HTTP 429），脚本自动兜底了 Tailscale serve（§2 第 5 条②）。手机须开 Tailscale App 才能打开该地址；此地址固定，可存书签 |
| 开机什么都没收到（quick 与 Tailscale 地址都没有） | 看电脑 `cf_autostart.log` 尾部：两段失败原因均留痕——Cloudflare 段附 cloudflared stderr 尾部（含 429 等真实原因），Tailscale 段附自身失败原因与 stderr 尾部；日志完全没内容则检查启动文件夹里的 bat 是否就位 |
| Tailscale 地址打得开但 502 / 无法连接 | 本机服务没起（`127.0.0.1:8000` 未运行，先按 `README.md` 第 3 节拉起服务），或电脑 Tailscale 未登录 / 未运行（`tailscale status` 查看 BackendState） |
| 手机一直转圈 / 被拒 | 命名隧道：Access 策略是否放行你的邮箱、MFA 是否完成 |
| `Waiting for login...` 久等、`\.cloudflared` 空 | 故障③：CLI 直连下载证书被 TLS 掐 → 错峰重试或 API Token 备选（§3.1） |
| quick URL 首访 1033 / 转圈 | 预热期正常，等 1 分钟再试（§2 第 4 条） |
| 服务整个没起 | 先按 `README.md` 第 3 节把本机服务拉起来，再开隧道 |

## 5. 安全须知

- quick 链接不转发给他人；Token、cloudflared 凭据（`\.cloudflared\` 下全部文件）
  一律不进仓库、不贴聊天。
- Access 策略（指定身份 + MFA）启用之前，本远程通道按"内部验证"对待。

## 6. 外部代理上报（可选）

工厂流水线之外的代理（OpenCode、Qwen、手工脚本）也能进同一监控台：
向 `POST /api/factory/external-agents/report` 上报会话，监控台「代理」区
即显示外部行（来源徽章区分）。只写外部会话台账，不影响工厂状态机。

生命周期：开始报 `running` → 干活期间每 30–60 秒报一次心跳 →
结束报 `completed` / `failed` / `cancelled`（终态保留 24 小时后自动清理）。
`running` 停跳超 30 分钟标「需要关注」，恢复上报自动解除。

一条示例（token 即 `.env` 的 `LD_API_TOKEN`，只放请求头，不进请求体）：

```powershell
$env:LD_TOKEN = "你的 token"
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/factory/external-agents/report" `
  -Headers @{ Authorization = "Bearer $env:LD_TOKEN" } `
  -ContentType "application/json" `
  -Body '{"session_id":"opencode-demo-1","source":"opencode","status":"running","name":"op-code"}'
```

字段表、拒绝口径与可贴给外部代理的指令模板见 `README.md` §9.14。
