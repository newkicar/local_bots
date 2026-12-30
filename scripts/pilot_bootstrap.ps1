# issue #4 §5 有界试点 bootstrap：隔离实例 + 独立端口，不触碰正式 factory 实例
# 前置：gh 已认证；codex CLI 可用；uvicorn/fastapi 在 python 环境；测试仓克隆存在
# 用法：pwsh .\pilot_bootstrap.ps1 [-TimeoutMin 25]
param(
  [string]$PilotRoot = "D:\Python Project\local_dots\.scratch\pilot-issue-4",
  [string]$CodeDir   = "D:\Python Project\local_dots",
  [string]$Clone     = "D:\Python Project\local_dots\.scratch\factory-test\local-dots-factory-test",
  [string]$Repo      = "newkicar/local-dots-factory-test",
  [string]$RepoId    = "pilot-issue4",
  [int]$Port         = 8100,
  [int]$TimeoutMin   = 25,
  [int]$PollEveryS   = 60
)
$ErrorActionPreference = "Stop"
Set-Location $CodeDir   # 所有 python -c / uvicorn 以主 checkout 为工作目录
$env:HTTP_PROXY = ''; $env:HTTPS_PROXY = ''; $env:ALL_PROXY = ''

$DataDir = Join-Path $PilotRoot "data"
$WsDir   = Join-Path $PilotRoot "workspace"
$WtRoot  = Join-Path $PilotRoot "worktrees"
New-Item -ItemType Directory -Force $DataDir, $WsDir, $WtRoot | Out-Null

Write-Host "== [1/6] 创建 3 个试点 issue（各自独立小模块，不触碰正式台账 #23-#29）"
$tpl = @(
  @("alpha", "pilot_alpha.py",
    "在仓库根目录新增独立模块 pilot_alpha.py：函数 greet(name: str) -> str，返回 'hello ' + name；保留类型标注与模块 docstring；ruff check . 必须通过。"),
  @("beta", "pilot_beta.py",
    "在仓库根目录新增独立模块 pilot_beta.py：函数 clamp(x: int, lo: int, hi: int) -> int（低于 lo 返回 lo，高于 hi 返回 hi，否则原值）；保留类型标注与模块 docstring；ruff check . 必须通过。"),
  @("gamma", "pilot_gamma.py",
    "在仓库根目录新增独立模块 pilot_gamma.py：函数 is_even(n: int) -> bool；保留类型标注与模块 docstring；ruff check . 必须通过。")
)
$issues = @()
foreach ($t in $tpl) {
  $body = "issue #4 并发试点任务（$($t[0])）：`n$($t[2])`n`n要求：不改动任何既有文件；CI 为 ruff check .（Python 3.12）必须绿。"
  $tok = gh auth token
  $resp = Invoke-RestMethod -Uri "https://api.github.com/repos/$Repo/issues" -Method Post -Headers @{ Authorization = "token $tok"; Accept = "application/vnd.github+json" } -ContentType "application/json" -Body (@{ title = "Pilot-4/$($t[0]): add $($t[1])"; body = $body } | ConvertTo-Json -Depth 4)
  $no = [int]$resp.number
  if (-not $no) { Write-Error "issue create failed for $($t[0])"; exit 1 }
  $issues += [int]$no
  Write-Host "  $($t[1]) -> issue #$no"
}
$issuesCsv = $issues -join ","

Write-Host "== [2/6] 登记试点项目（授权 JSON 复用正式实例）+ 登记 issue"
python (Join-Path $CodeDir ".worktrees\wt-issue-4\pilot_register.py") `
  --db (Join-Path $DataDir "factory.db") --repo-id $RepoId `
  --clone $Clone --worktree-root $WtRoot --issues $issuesCsv

Write-Host "== [3/6] 启动隔离试点实例（独立 data/workspace，端口 $Port）"
$pidFile = Join-Path $PilotRoot "uvicorn.pid"
if (Test-Path $pidFile) {
  $old = Get-Content $pidFile
  Stop-Process -Id $old -Force -ErrorAction SilentlyContinue
  Start-Sleep -Seconds 2
}
$env:LD_DATA_DIR = $DataDir
$env:LD_WORKSPACE_DIR = $WsDir
$env:LD_FACTORY_SCHEDULER_INTERVAL_S = "15"
$env:LD_FACTORY_JANITOR_ENABLED = "false"   # 试点窗口内不跑清理循环（避免 auto_clean 干扰观察）
$env:LD_AGENT_SYNC_ON_STARTUP = "false"     # 跳过 agent 同步（缩短启动）
$u = Start-Process -FilePath "python" `
  -ArgumentList "-m","uvicorn","app.main:app","--host","127.0.0.1","--port",$Port,"--log-level","info" `
  -WorkingDirectory $CodeDir -WindowStyle Hidden -PassThru `
  -RedirectStandardOutput (Join-Path $PilotRoot "uvicorn.log") `
  -RedirectStandardError  (Join-Path $PilotRoot "uvicorn.err.log")
$u.Id | Set-Content $pidFile
Write-Host "  uvicorn pid=$($u.Id)"

$ready = $false
for ($i = 0; $i -lt 30; $i++) {
  Start-Sleep -Seconds 3
  try {
    $r = Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$Port/docs" -TimeoutSec 3
    if ([int]$r.StatusCode -lt 500) { $ready = $true; break }
  } catch { Start-Sleep -Seconds 1 }
}
if (-not $ready) {
  Write-Warning "试点实例 90s 内未就绪，终止试点"
  Stop-Process -Id $u.Id -Force -ErrorAction SilentlyContinue
  exit 1
}
Write-Host "  实例就绪"

Write-Host "== [4/6] 轮询试点进度（每 ${PollEveryS}s；全部终态或 ${TimeoutMin}min 截止）"
$samplePy = @'
import json, sqlite3, sys
def ro(path):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    return c
out = {}
f = ro(sys.argv[1])
out["issues"] = [list(r) for r in f.execute(
    "SELECT gh_issue_number, state FROM factory_issue ORDER BY gh_issue_number")]
try:
    out["prs"] = [list(r) for r in f.execute(
        "SELECT pr_number, state FROM factory_pr ORDER BY pr_number")]
except Exception:
    out["prs"] = []
t = ro(sys.argv[2])
try:
    out["tasks"] = [list(r) for r in t.execute(
        "SELECT task_id, state FROM tasks ORDER BY task_id")]
except Exception:
    out["tasks"] = []
print(json.dumps(out))
'@
$transPy = @'
import asyncio, sys
from app.factory.store import FactoryStore
async def main():
    s = FactoryStore(sys.argv[1])
    await s.init()
    for row in await s.list_issues(sys.argv[2], state="PLANNING"):
        try:
            await s.transition_issue(
                row["issue_id"], "READY",
                idem_key=f"pilot-manual-promote:{row['issue_id']}")
            print(f"promoted issue #{row['gh_issue_number']} -> READY (fallback)")
        except Exception as e:
            print(f"promote #{row['gh_issue_number']} failed: {e}")
    await s.close()
asyncio.run(main())
'@
$TERMINAL = @("DONE","BLOCKED","INTEGRATION_FAILED")
$intervals = 0
$planningStreak = 0
$interventions = @()
$progress = @()
$deadline = (Get-Date).AddMinutes($TimeoutMin)
while ((Get-Date) -lt $deadline) {
  $s = & python -c $samplePy (Join-Path $DataDir "factory.db") (Join-Path $DataDir "tasks.db")
  $cur = $null
  if ($s) { $cur = $s | ConvertFrom-Json }
  if ($null -eq $cur) {
    Write-Warning "采样失败（python 异常），本轮跳过"
  } else {
    $cur | Add-Member -NotePropertyName ts -NotePropertyValue (Get-Date -Format o) -Force
    $progress += $cur
    $states = @($cur.issues | ForEach-Object { $_[1] })
    Write-Host ("  t={0}s issues: {1}" -f $intervals,
      (($cur.issues | ForEach-Object { "#{0}={1}" -f $_[0], $_[1] }) -join ", "))
    if ($cur.tasks) { Write-Host ("    tasks: " + (($cur.tasks | ForEach-Object { $_[1] }) -join ",")) }
    $stalled = @($cur.issues | Where-Object { $_[1] -eq "PLANNING" }).Count
    if ($stalled -gt 0) { $planningStreak++ } else { $planningStreak = 0 }
    if ($planningStreak -ge 5) {
      # PLANNING 滞留 ≥5min：闸门 fail-closed 时的人工晋级兜底（记录干预）
      & python -c $transPy (Join-Path $DataDir "factory.db") $RepoId |
        ForEach-Object { $interventions += $_ }
      $planningStreak = 0
    }
    if ($states.Count -gt 0 -and ($states | Where-Object { $TERMINAL -notcontains $_ }).Count -eq 0) {
      Write-Host "  全部 issue 终态，提前收尾"
      break
    }
  }
  $intervals++
  Start-Sleep -Seconds $PollEveryS
}

Write-Host "== [5/6] 收集证据 + 停止试点实例"
$final = & python -c $samplePy (Join-Path $DataDir "factory.db") (Join-Path $DataDir "tasks.db") | ConvertFrom-Json
$ghPrs = gh pr list --repo $Repo --state all --limit 100 --json number,state,headRefName,url
$wtList = if (Test-Path $WtRoot) { (Get-ChildItem $WtRoot -Directory | ForEach-Object Name) } else { @() }
$evidence = [ordered]@{
  finished_at   = (Get-Date -Format o)
  repo_id       = $RepoId
  issues_gh     = $issues
  final_issues  = $final.issues
  final_tasks   = $final.tasks
  factory_prs   = $final.prs
  github_prs    = $ghPrs
  worktrees     = $wtList
  interventions = $interventions
  progress_tail = $progress | Select-Object -Last 5
}
$evidence | ConvertTo-Json -Depth 6 | Set-Content (Join-Path $PilotRoot "result.json") -Encoding utf8
if ($u.HasExited) { } else { Stop-Process -Id $u.Id -Force }
Remove-Item $pidFile -ErrorAction SilentlyContinue
$uvErr = Join-Path $PilotRoot "uvicorn.err.log"
if (Test-Path $uvErr) { Write-Host "== uvicorn.err.log tail =="; Get-Content $uvErr -Tail 15 }
Write-Host "== [6/6] 试点结果摘要 =="
$evidence | ConvertTo-Json -Depth 6 | Write-Host


