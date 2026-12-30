"""票 07 验收（API 面 + 静态前端）：四面板数据契约、静态资源免鉴权、SSE 查询参数鉴权、
审批面板 approve/reject 即时反映、关掉页面重进任务仍在。

纪律（同票 01）：SSE 无限流断言走真 uvicorn 子进程 + httpx 真网络流；
TestClient 的 portal 会死锁无限流，只用它做普通请求与静态资源断言。"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import vocabulary
from app.agents.catalog import AGENT_STATUSES
from app.factory.dashboard import _suggested_action
from app.factory.store import _ISSUE_TRANSITIONS
from app.main import create_app
from app.settings import Settings
from app.task_manager import TASK_ACTIVE_STATES, TASK_TERMINAL_STATES
from tests.fakes import FakeEngine, make_fake_cli

BASE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests", "tmp_workspace")
TERMINAL = ("reported", "failed", "cancelled", "rejected")
SSE_PORT = 18766


def _settings(name: str, **kw) -> Settings:
    d = os.path.join(BASE, name)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    return Settings(
        ld_data_dir=os.path.join(d, "data"),
        ld_workspace_dir=os.path.join(d, "workspace"),
        ld_api_token="test-token",
        # #22/#47: 生产路径 lifespan CLI 校验（已降级为信息性元数据）——fake CLI
        # 保证无 codex 环境（CI）也绿
        ld_codex_cli=make_fake_cli(os.path.join(BASE, "fake_codex_cli")),
        _env_file=None,
        **kw,
    )


def _headers() -> dict[str, str]:
    return {"Authorization": "Bearer test-token"}


def _wait_terminal(c: TestClient, tid: str, want=TERMINAL, timeout: float = 20.0) -> dict:
    deadline = time.time() + timeout
    t: dict = {}
    while time.time() < deadline:
        t = c.get(f"/api/tasks/{tid}", headers=_headers()).json()
        if t["status"] in want:
            return t
        time.sleep(0.1)
    raise AssertionError(f"task {tid} 未在 {timeout}s 内到达 {want}: {t['status']}")


def _start_uvicorn(settings: Settings, port: int) -> subprocess.Popen:
    """真子进程起 uvicorn（SSE 须真网络流；TestClient portal 死锁无限流，同票 01 纪律）。"""
    return subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "tests.fake_server:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=os.getcwd(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={**os.environ,
             "LD_DATA_DIR": str(settings.ld_data_dir),
             "LD_WORKSPACE_DIR": str(settings.ld_workspace_dir),
             "LD_API_TOKEN": settings.ld_api_token,
             "LD_MAX_CONCURRENT_RUNS": str(settings.ld_max_concurrent_runs)},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _wait_http(port: int, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            r = httpx.get(f"http://127.0.0.1:{port}/api/health", headers=_headers(), timeout=2)
            if r.status_code == 200:
                return
        except (httpx.HTTPError, OSError):
            time.sleep(0.3)
    raise AssertionError(f"uvicorn 未在 {timeout}s 内就绪")


def test_index_and_assets_served():
    """GET / 返回前端首页；四个面板与 app.js / style.css 齐备（静态免鉴权）。"""
    with TestClient(create_app(_settings("web07"))) as c:
        r = c.get("/")
        assert r.status_code == 200
        html = r.text
        for marker in ("id=\"panel-chat\"", "id=\"panel-tasks\"", "id=\"panel-approvals\"",
                       "id=\"panel-results\"", "id=\"login\"", "tabbar"):
            assert marker in html, marker
        js = c.get("/app.js")
        assert js.status_code == 200 and "EventSource" in js.text
        css = c.get("/style.css")
        assert css.status_code == 200 and "tabbar" in css.text


def test_static_open_but_api_and_sse_still_authed():
    """静态页免登录可取（不含密钥）；API 与 SSE 一律鉴权（SSE 走 ?token= 查询参数）。"""
    with TestClient(create_app(_settings("web07auth"))) as c:
        assert c.get("/").status_code == 200            # 静态免鉴权
        assert c.get("/api/tasks").status_code == 401   # API 仍鉴权
        assert c.get("/api/health", headers=_headers()).status_code == 200
        # SSE 鉴权失败在开流前即出（无流可死锁）；成功开流的断言见 test_sse_*（真回环）
        assert c.get("/api/events?token=wrong").status_code == 401


def test_sse_pushes_task_state_events():
    """提交任务后 SSE 推送 task_state 事件（前端实时刷新依据）；鉴权用 ?token=
    查询参数（浏览器 EventSource 发不了 Bearer header）；首帧为 retry 指令。"""
    settings = _settings("web07sse")
    proc = _start_uvicorn(settings, SSE_PORT)
    try:
        _wait_http(SSE_PORT)
        with httpx.Client(base_url=f"http://127.0.0.1:{SSE_PORT}", timeout=10) as hc:
            r = hc.post("/api/tasks", json={"instruction": "x", "engine": "fake"},
                       headers=_headers())
            assert r.status_code == 201
            tid = r.json()["task_id"]
            # EventSource 同款调用：?token= 查询参数；首帧须为 retry 指令（重连间隔），
            # 读到本任务 task_state 事件即走
            got = False
            with hc.stream("GET", "/api/events?token=test-token") as resp:
                assert resp.status_code == 200
                first = True
                for line in resp.iter_lines():
                    if first:
                        assert line.startswith("retry:"), line
                        first = False
                    if "task_state" in line and tid in line:
                        got = True
                        break
            assert got, "SSE 流未收到含 tid 的 task_state 事件"
            # 事件推送期间状态机照常推进到终态
            deadline = time.time() + 20
            t = {}
            while time.time() < deadline:
                t = hc.get(f"/api/tasks/{tid}", headers=_headers()).json()
                if t["status"] in TERMINAL:
                    break
                time.sleep(0.1)
            assert t["status"] == "reported"
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_approvals_panel_contract_approve_and_reject():
    """审批面板：挂起 Run 列表契约；批准 → 任务继续到 reported；拒绝 → rejected + 原因落库。"""
    for name, action, want_status, reject_reason in (
        ("web07ap_ok", "approve", "reported", None),
        ("web07ap_rej", "reject", "rejected", "unsafe path"),
    ):
        fake = FakeEngine(suspend_times=1)
        settings = _settings(name, ld_approval_timeout_min=10.0)
        with TestClient(create_app(settings, {"fake": fake})) as c:
            t = c.post("/api/tasks", json={"instruction": "write secret", "engine": "fake"},
                       headers=_headers()).json()
            tid = t["task_id"]
            deadline = time.time() + 10
            approvals = []
            while time.time() < deadline:
                approvals = c.get("/api/approvals", headers=_headers()).json()
                if approvals:
                    break
                time.sleep(0.1)
            assert approvals, "挂起 Run 未出现在审批列表"
            a = approvals[0]
            # 前端契约：挂起原因（黑名单/重启核对）+ 超时时刻 + 指令 + 工作区 + Ledger
            assert a["run_id"].startswith("R") and a["task_id"] == tid
            assert a["kind"] == "write" and a["path"] == "C:\\secret"
            assert a["wait_reason"] == "fake-blacklist"
            assert a["timeout_at"] and a["instruction"] and a["workspace"]
            assert isinstance(a["side_effects"], list)
            if action == "approve":
                r = c.post(f"/api/approvals/{a['run_id']}/approve", headers=_headers())
                assert r.status_code == 200, r.text
            else:
                r = c.post(f"/api/approvals/{a['run_id']}/reject",
                           json={"reason": reject_reason}, headers=_headers())
                assert r.status_code == 200, r.text
            # 操作结果即时反映到任务状态
            assert _wait_terminal(c, tid, timeout=15)["status"] == want_status
            if action == "reject":
                t2 = c.get(f"/api/tasks/{tid}", headers=_headers()).json()
                assert t2["reject_reason"] == reject_reason
            assert c.get("/api/approvals", headers=_headers()).json() == []  # 决策后列表清空


def test_cancel_and_results_contract_and_persistence():
    """取消返回 Ledger；结果面板契约（result/error/reject_reason + runs.side_effects）；
    关掉页面重进（新 TestClient = 重新打开浏览器）任务仍在。"""
    fake = FakeEngine(suspend=True)
    settings = _settings("web07persist", ld_approval_timeout_min=10.0)
    with TestClient(create_app(settings, {"fake": fake})) as c:
        t = c.post("/api/tasks", json={"instruction": "long job", "engine": "fake"},
                   headers=_headers()).json()
        tid = t["task_id"]
        c.post("/api/tasks", json={"instruction": "quick", "engine": "fake"},
               headers=_headers())
        time.sleep(0.3)  # 两任务均被假引擎挂起进 waiting-approval
        r = c.post(f"/api/tasks/{tid}/cancel", headers=_headers())
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "cancelled"
        assert isinstance(r.json()["ledger"], list) and r.json()["ledger"][0]["state"] == "cancelled"
        # 关页面重进：全新客户端读同一个 data 目录，任务不丢
        with TestClient(create_app(settings, {"fake": FakeEngine(suspend=True)})) as c2:
            tasks = c2.get("/api/tasks", headers=_headers()).json()
            assert tid in [x["task_id"] for x in tasks]
            t2 = c2.get(f"/api/tasks/{tid}", headers=_headers()).json()
            assert "runs" in t2 and all(isinstance(x["side_effects"], list) for x in t2["runs"])
            mine = next(x for x in tasks if x["task_id"] == tid)
            assert mine["status"] in TERMINAL
            # 结果面板契约：终态字段可读
            assert set(tasks[0].keys()) >= {"task_id", "status", "result", "error",
                                            "reject_reason", "runs"}


def test_frontend_no_secret_leak():
    """前端资产本身不含 API 密钥（密钥只存在于 .env / 浏览器 localStorage）。"""
    web_dir = Path(__file__).resolve().parent.parent / "web"
    for f in web_dir.iterdir():
        if f.is_file():
            text = f.read_bytes().decode("utf-8")
            assert "ld_api_token" not in text
            assert "local-dots-dev-token" not in text


def test_frontend_chat_notices_and_markdown_markers():
    """票 10：聊天面板任务主动反馈卡（SSE notification → 去重插卡）+ 零依赖 Markdown
    结果渲染（动态区一定线在浏览器跑）；此处做静态 marker 守门。"""
    with TestClient(create_app(_settings("web10"))) as c:
        js = c.get("/app.js")
        assert js.status_code == 200
        for marker in ("mdToHtml", "task-notice", "seenNotifs", "mdSafeUrl", "chatTaskNotice"):
            assert marker in js.text, marker
        css = c.get("/style.css")
        assert css.status_code == 200
        for marker in (".task-notice", "pre.md-pre", ".status.ok"):
            assert marker in css.text, marker


def test_frontend_selfheal_polling_markers():
    """票 07 回归：断线自愈兜底——SSE 重连补齐 / 周期轮询 / 亮屏唤醒；静态 marker 守门。"""
    with TestClient(create_app(_settings("web07poll"))) as c:
        js = c.get("/app.js")
        assert js.status_code == 200
        for marker in ("startPolling", "catchUp", "POLL_MS", "visibilitychange",
                       'window.addEventListener("focus"'):
            assert marker in js.text, marker


def test_frontend_auto_approval_mode_markers():
    """票 03 延伸：审批面板代审模式切换 UI（manual/auto_safe/yolo）+ 结果反馈；静态 marker 守门。"""
    with TestClient(create_app(_settings("web03auto"))) as c:
        html = c.get("/").text
        for marker in ('id="auto-mode-row"', 'data-mode="yolo"', 'id="auto-mode-note"'):
            assert marker in html, marker
        js = c.get("/app.js")
        assert js.status_code == 200
        for marker in ("refreshAutoMode", "auto-mode-btn", "/api/approval-mode"):
            assert marker in js.text, marker
        css = c.get("/style.css")
        assert css.status_code == 200
        for marker in (".auto-mode", ".auto-mode-note"):
            assert marker in css.text, marker


def test_frontend_scroll_arrow_markers():
    """悬浮回顶/回底控件：全面板共享一组浮动控件（贴 .wrap 滚动容器）+ 按可滚动量自动显隐；静态 marker 守门。"""
    with TestClient(create_app(_settings("web11arrow"))) as c:
        html = c.get("/").text
        for marker in ('id="to-top"', 'id="to-bottom"', 'id="scroll-arrows"'):
            assert marker in html, marker
        js = c.get("/app.js")
        assert js.status_code == 200
        for marker in ("bindScrollArrows", "scrollHeight", 'behavior: "smooth"'):
            assert marker in js.text, marker
        css = c.get("/style.css")
        assert css.status_code == 200
        for marker in (".scroll-arrows", ".arrow"):
            assert marker in css.text, marker


# ---------- DOM 桩回归：任务详情展开态不得被自动刷新全量重建收起（Node 跑真 web/app.js + 最小 DOM 桩，零框架纪律） ----------
# 桩的 _createdEls 逆向扫描 = 浏览器语义“被 innerHTML 清掉的节点查不到”；driver 模拟 10s 轮询 tick（同一 refreshTasks 全量重建路径）。
_DOM_STUB_JS = r"""function _escText(s) {
  return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}
function _makeEl(id) {
  const el = {
    id: id || "",
    _classes: new Set(),
    _text: "",
    _html: "",
    children: [],
    style: { cssText: "" },
    dataset: {},
    value: "",
    scrollTop: 0,
    scrollHeight: 0,
    clientHeight: 0,
    addEventListener() {},
    querySelector() { return _makeEl(null); },
    querySelectorAll() { return []; },
    scrollIntoView() {},
    scrollTo() {},
    focus() {},
    remove() {},
    // #99：原生 <dialog> 最小桩（factoryDialog 用；确认框 driver 不点按钮，
    // 仅需 showModal/close 不抛）
    showModal() {},
    close() {},
    appendChild(c) { el.children.push(c); return c; },
  };
  el.classList = {
    add: (...ns) => ns.forEach((n) => el._classes.add(n)),
    remove: (...ns) => ns.forEach((n) => el._classes.delete(n)),
    contains: (n) => el._classes.has(n),
    toggle: (n, force) => {
      const want = force === undefined ? !el._classes.has(n) : !!force;
      if (want) el._classes.add(n); else el._classes.delete(n);
      return want;
    },
  };
  Object.defineProperty(el, "className", {
    get: () => Array.from(el._classes).join(" "),
    set: (v) => { el._classes = new Set(String(v).split(/\s+/).filter(Boolean)); },
  });
  Object.defineProperty(el, "textContent", {
    get: () => el._text,
    set: (v) => { el._text = String(v); el._html = ""; },
  });
  Object.defineProperty(el, "innerHTML", {
    get: () => (el._html !== "" ? el._html : _escText(el._text)),
    set: (v) => { el._html = String(v); el._text = ""; el.children = []; },
  });
  return el;
}
const _STATIC_IDS = new Set([
  "conn", "btn-logout", "wrap", "panel-chat", "chat-msgs", "chat-form", "chat-input",
  "panel-tasks", "btn-refresh-tasks", "task-list", "panel-approvals", "btn-refresh-approvals",
  "auto-mode-row", "auto-mode-note", "approval-list", "panel-results", "btn-refresh-results",
  "result-list", "badge-tasks", "badge-approvals", "badge-results", "scroll-arrows",
  "to-top", "to-bottom", "login", "login-form", "login-token", "login-err",
  "btn-conv-toggle", "conv-sidebar", "btn-new-conv", "conv-list", "conv-backdrop",
  "panel-factory", "btn-refresh-factory", "factory-list", "engine-strip",
  "panel-agents", "btn-refresh-agents", "agent-list",
]);
const _createdEls = [];
const _staticEls = {};
function _lookup(id) {
  for (let i = _createdEls.length - 1; i >= 0; i--) { const e = _createdEls[i]; if (e.id === id) return e; }
  if (_STATIC_IDS.has(id)) return _staticEls[id] || (_staticEls[id] = _makeEl(id));
  return null;
}
globalThis.document = {
  hidden: false,
  // #99：factoryDialog 经 document.body.appendChild 挂载 <dialog>（最小桩）
  body: _makeEl("body"),
  getElementById: _lookup,
  createElement: (tag) => { const e = _makeEl(null); e.tagName = tag; _createdEls.push(e); return e; },
  querySelectorAll: () => [],
  addEventListener() {},
};
const _fetchCalls = [];
globalThis.fetch = async (path) => {
  _fetchCalls.push(String(path));
  if (String(path) === "/api/tasks") {
    return { ok: true, status: 200, json: async () => TASKS };
  }
  if (String(path) === "/api/engines") {
    return { ok: true, status: 200, json: async () => ENGINES };
  }
  // #92：词表清单由测试注入真后端 manifest（globalThis.VOCAB_MANIFEST）；
  // 未注入时返回 {}——app.js 按空集降级，不崩
  if (String(path) === "/api/vocabulary") {
    return { ok: true, status: 200, json: async () => (globalThis.VOCAB_MANIFEST || {}) };
  }
  const m = String(path).match(/^\/api\/tasks\/([^/]+)$/);
  if (m) {
    const t = TASKS.find((x) => x.task_id === m[1]);
    if (t) return { ok: true, status: 200, json: async () => Object.assign({}, t, DETAIL_EXTRA) };
  }
  return { ok: true, status: 200, json: async () => ({}) };
};
const _store = {};
globalThis.localStorage = {
  getItem: (k) => (k in _store ? _store[k] : null),
  setItem: (k, v) => { _store[k] = String(v); },
  removeItem: (k) => { delete _store[k]; },
};
globalThis.window = { addEventListener() {}, location: { reload() {} } };
globalThis.EventSource = class { constructor() {} close() {} };
globalThis.alert = () => {};
const TASKS = [
  { task_id: "T1", status: "running", engine: "jarvis", instruction: "demo" },
  { task_id: "T2", status: "reported", engine: "codex", instruction: "done", result: "ok result" },
];
const DETAIL_EXTRA = {
  engine_thread_id: "th-test",
  writes_authorized: false,
  workspace: "D:\\ws",
  runs: [{ state: "reported", attempt: 1, origin: "chat", side_effects: [] }],
};
// #51：四引擎可见性 fixture（就绪带版本 / 就绪无版本 / 已装未挂载 / 未安装）
const ENGINES = {
  engines: [
    { name: "jarvis", installed: true, mounted: true, cli_path: null, cli_version: null },
    { name: "codex", installed: true, mounted: true, cli_path: "C:\\x\\codex.cmd", cli_version: "0.178.0" },
    { name: "opencode", installed: true, mounted: false, cli_path: "opencode", cli_version: "2.6.7" },
    { name: "cline", installed: false, mounted: false, cli_path: null, cli_version: null },
  ],
};"""

_DOM_DRIVER_JS = r"""(async () => {
  state.panel = "tasks";
  await refreshTasks(true);
  await toggleTaskDetail("T2", null);
  await toggleTaskDetail("T1", TASKS[0]);
  let d1 = document.getElementById("detail-T1");
  let d2 = document.getElementById("detail-T2");
  const openBefore = !!(d1 && d2) && !d1.classList.contains("hidden") && !d2.classList.contains("hidden");
  const dfBefore = _fetchCalls.filter((p) => p.indexOf("/api/tasks/") === 0).length;
  // 模拟 10s 轮询 tick / SSE task_state / catchUp：同一全量重建路径
  await refreshTasks(true);
  d1 = document.getElementById("detail-T1"); d2 = document.getElementById("detail-T2");
  const openAfter = !!(d1 && d2) && !d1.classList.contains("hidden") && !d2.classList.contains("hidden");
  const contentRestored = !!(d2 && d2.innerHTML.indexOf("fu-T2") >= 0);
  const dfAfter = _fetchCalls.filter((p) => p.indexOf("/api/tasks/") === 0).length;
  process.stdout.write(JSON.stringify({ openBefore, openAfter, contentRestored, detailFetchesAfterRefresh: dfAfter - dfBefore }));
  process.exit(openBefore && openAfter ? 0 : 1);
})().catch((e) => { process.stdout.write("DRIVER_FAIL " + String(e)); process.exit(2); });"""


def test_task_detail_expanded_state_survives_auto_refresh():
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable; cannot run DOM-stub regression")
    src = Path(__file__).resolve().parents[1].joinpath("web", "app.js").read_text(encoding="utf-8")
    d = os.path.join(BASE, "dom")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    with open(os.path.join(d, "driver.js"), "w", encoding="utf-8") as f:
        f.write(_DOM_STUB_JS + "\n" + src + "\n" + _DOM_DRIVER_JS)
    proc = subprocess.run([node, os.path.join(d, "driver.js")], check=False, capture_output=True, text=True, timeout=30)
    out = (proc.stdout or "").strip()
    assert proc.returncode == 0, f"driver failed rc={proc.returncode} out={out} err={proc.stderr}"
    rep = json.loads(out)
    assert rep["openBefore"], "precondition not met: detail not open before refresh: " + out
    assert rep["openAfter"], "expanded detail collapsed after auto refresh (full re-render loses state): " + out
    assert rep["contentRestored"], "detail content not restored from list data: " + out
    assert rep["detailFetchesAfterRefresh"] == 0, "restore must reuse list data, not re-fetch details: " + out
_RACE_DRIVER_JS = r"""(async () => {
  state.panel = "tasks";
  await refreshTasks(true);
  const p = toggleTaskDetail("T2", null);  // expand in-flight (fetch pending)
  await refreshTasks(true);                     // auto refresh rebuilds DOM while in-flight
  await p;                                  // backfill must land on the new DOM node
  const d2 = document.getElementById("detail-T2");
  const open = !!(d2) && !d2.classList.contains("hidden") && d2.innerHTML.indexOf("fu-T2") >= 0;
  process.stdout.write(JSON.stringify({ raceOk: open }));
  process.exit(open ? 0 : 1);
})().catch((e) => { process.stdout.write("DRIVER_FAIL " + String(e)); process.exit(2); });"""


def test_task_detail_toggle_race_survives_rebuild():
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable; cannot run DOM-stub regression")
    src = Path(__file__).resolve().parents[1].joinpath("web", "app.js").read_text(encoding="utf-8")
    d = os.path.join(BASE, "dom-race")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    with open(os.path.join(d, "driver.js"), "w", encoding="utf-8") as f:
        f.write(_DOM_STUB_JS + "\n" + src + "\n" + _RACE_DRIVER_JS)
    proc = subprocess.run([node, os.path.join(d, "driver.js")], check=False, capture_output=True, text=True, timeout=30)
    out = (proc.stdout or "").strip()
    assert proc.returncode == 0, f"driver failed rc={proc.returncode} out={out} err={proc.stderr}"
    rep = json.loads(out)
    assert rep["raceOk"], "detail did not open on rebuilt DOM node after in-flight toggle + refresh: " + out


_SWITCH_TOP_DRIVER_JS = r"""(async () => {
  state.panel = "results";
  const wrap = document.getElementById("wrap");
  let writes = 0; // 记录全量重建是否写回 scrollTop（会取消进行中的 smooth 滚顶）
  Object.defineProperty(wrap, "scrollTop", { get: () => 1200, set: () => { writes++; } });
  const calls = [];
  wrap.scrollTo = (o) => { calls.push(o ? o.top : o); };
  switchPanel("tasks"); // 对齐“结果”页：切面板统一回到顶部
  await new Promise((r) => setTimeout(r, 50)); // 等 switchPanel 触发的 refreshTasks 全量重建完成
  const lastTop = calls.length ? calls[calls.length - 1] : null;
  process.stdout.write(JSON.stringify({ lastTop, writes }));
  process.exit(lastTop === 0 && writes === 0 ? 0 : 1);
})().catch((e) => { process.stdout.write("DRIVER_FAIL " + String(e)); process.exit(2); });"""


def test_tasks_panel_switch_scrolls_to_top():
    """任务页切换滚顶（对齐“结果”页实现）：switchPanel 调 refreshTasks() 缺省不保留滚动，
    全量重建不得写回旧 scrollTop（会取消回到顶部的 smooth 滚动）；后台刷新仍传 true 保持阅读位置。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable; cannot run DOM-stub regression")
    src = Path(__file__).resolve().parents[1].joinpath("web", "app.js").read_text(encoding="utf-8")
    d = os.path.join(BASE, "dom-switch-top")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    with open(os.path.join(d, "driver.js"), "w", encoding="utf-8") as f:
        f.write(_DOM_STUB_JS + "\n" + src + "\n" + _SWITCH_TOP_DRIVER_JS)
    proc = subprocess.run([node, os.path.join(d, "driver.js")], check=False, capture_output=True, text=True, timeout=30)
    out = (proc.stdout or "").strip()
    assert proc.returncode == 0, f"driver failed rc={proc.returncode} out={out} err={proc.stderr}"
    rep = json.loads(out)
    assert rep["lastTop"] == 0, "switchPanel(tasks) must scroll wrap to top (like results panel): " + out
    assert rep["writes"] == 0, "renderTasks on panel switch must not write back stale scrollTop: " + out


def test_frontend_composer_sticky_and_static_no_cache():
    with TestClient(create_app(_settings("web12sticky"))) as c:
        js = c.get("/app.js")
        assert js.status_code == 200
        for marker in ("detailCache", "chatNearBottom", "openDetails"):
            assert marker in js.text, marker
        css = c.get("/style.css")
        assert css.status_code == 200
        assert re.search(r"\.chat-form\s*\{[^}]*?position:\s*sticky", css.text), ".chat-form must be sticky"
        for path in ("/style.css", "/app.js"):
            r = c.get(path)
            assert r.headers.get("cache-control", "").lower() == "no-cache", path


def test_chat_reply_follow_and_panel_width():
    """发送时贴底：AI 回话到达自动跟底（期间插入的任务通知卡不打断跟随）；对话区不再窄于常规面板。"""
    with TestClient(create_app(_settings("web13follow"))) as c:
        js = c.get("/app.js")
        assert js.status_code == 200
        for marker in ("const stick = chatNearBottom();", "if (stick) m.scrollIntoView", "if (stick) em.scrollIntoView"):
            assert marker in js.text, marker
        css = c.get("/style.css")
        assert css.status_code == 200
        panel_m = re.search(r"\.panel\s*\{[^}]*?max-width:\s*(\d+)px", css.text)
        chat_m = re.search(r"#panel-chat\s*\{[^}]*?max-width:\s*(\d+)px", css.text)
        chat_w = int(chat_m.group(1)) if chat_m else (int(panel_m.group(1)) if panel_m else 0)
        assert chat_w >= 800, f"chat panel narrower than standard panel: {chat_w}"


def test_frontend_conversation_sidebar_markers():
    """票 13：左侧对话栏 + 首轮摘要 + 跨对话共享记忆——静态 marker 守门（html/js/css + 新 API 契约）。"""
    with TestClient(create_app(_settings('web13sidebar'))) as c:
        html = c.get('/').text
        for marker in ('class="layout"', 'id="conv-sidebar"', 'id="conv-list"',
                       'id="btn-new-conv"', 'id="btn-conv-toggle"', 'id="conv-backdrop"'):
            assert marker in html, marker
        js = c.get('/app.js')
        assert js.status_code == 200
        for marker in ('loadConversations', 'selectConversation', 'newConversation',
                       'activeConv', 'convTaskIds', 'conversation_updated',
                       '/api/conversations', 'migrateLegacyHistory', 'convFilter'):
            assert marker in js.text, marker
        css = c.get('/style.css')
        assert css.status_code == 200
        for marker in ('.layout', '#conv-sidebar', '.conv-item', '.conv-backdrop'):
            assert marker in css.text, marker
        assert c.get('/api/conversations', headers=_headers()).json() == []
        assert c.get('/api/memory', headers=_headers()).json() == {'items': []}

def test_frontend_followup_report_markers():
    """票 14：任务跟进报告卡——静态 marker 守门（js 渲染/重载/LLM 上下文双保险过滤 + css 卡片样式）。"""
    with TestClient(create_app(_settings('web14report'))) as c:
        js = c.get('/app.js')
        assert js.status_code == 200
        for marker in ('reloadConversationMessages', 'role === "report"', 'report-tag',
                       'm.role === "user" || m.role === "assistant"'):
            assert marker in js.text, marker
        css = c.get('/style.css')
        assert css.status_code == 200
        for marker in ('.msg.report', '.report-tag'):
            assert marker in css.text, marker


_JUMP_DRIVER_JS = r"""(async () => {
  await loadVocabulary();  // #92：清单先装载（manifest 由测试注入真后端发布面）
  // T9 sits past the top-30 results window: T2 + 35 newer reported tasks ahead of it
  for (let i = 0; i < 35; i++) TASKS.push({ task_id: "Z" + i, status: "reported", engine: "codex", instruction: "z" + i });
  TASKS.push({ task_id: "T9", status: "completed", engine: "jarvis", instruction: "jump target", result: "jumped" });
  const wrap = document.getElementById("wrap");
  const scrollCalls = [];
  wrap.scrollTo = (o) => { scrollCalls.push(o && o.top); };
  const sivCalls = [];
  const _origById = document.getElementById;
  document.getElementById = (id) => {
    const el = _origById(id);
    if (el && !el._sivWrapped) { el._sivWrapped = true; el.scrollIntoView = () => { sivCalls.push(el.id); }; }
    return el;
  };
  state.panel = "chat";
  switchPanel("results"); // tab path: keeps scrolling wrap to top
  await new Promise((r) => setTimeout(r, 30));
  const topAfterTab = scrollCalls[scrollCalls.length - 1];
  const callsBeforeJump = scrollCalls.length;
  switchPanel("results", { jumpTo: "T9" }); // jump path: no top scroll; caller renders + locates
  await refreshResults("T9");
  const noTopOnJump = scrollCalls.length === callsBeforeJump;
  const el = _origById("res-T9");
  const landed = sivCalls[sivCalls.length - 1] === "res-T9";
  const flash = !!(el && el.classList.contains("res-flash"));
  const anchor = !!(el && el.dataset.taskId === "T9");
  process.stdout.write(JSON.stringify({ topAfterTab, noTopOnJump, landed, flash, anchor, exists: !!el }));
  process.exit(!!el && topAfterTab === 0 && noTopOnJump && landed && flash && anchor ? 0 : 1);
})().catch((e) => { process.stdout.write("DRIVER_FAIL " + String(e)); process.exit(2); });"""


def test_frontend_result_jump_markers():
    """'View Result' jump markers: settled grouping (incl. transient 'completed') comes from the
    backend vocabulary manifest (#92, GET /api/vocabulary — no JS mirror); jumpTo mode skips top
    scroll; result cards anchor via data-task-id; out-of-top-30 backfill; res-flash highlight;
    the results tab still scrolls to top."""
    with TestClient(create_app(_settings("web15jump"))) as c:
        js = c.get("/app.js")
        assert js.status_code == 200
        for marker in (
            '"/api/vocabulary"',
            "loadVocabulary",
            'switchPanel("results", { jumpTo: ev.task_id })',
            "card.dataset.taskId = t.task_id",
            "res-flash",
            "const jump = opts && opts.jumpTo",
            'if (name === "results" && !jump) refreshResults()',
        ):
            assert marker in js.text, marker
        css = c.get("/style.css")
        assert css.status_code == 200
        for marker in (".res-flash", "@keyframes res-flash"):
            assert marker in css.text, marker


def _vocabulary_manifest(name: str) -> dict:
    """读真后端词表清单（#92）：DOM 桩 driver 注入它，保证前端消费真实发布面。"""
    with TestClient(create_app(_settings(name))) as c:
        r = c.get("/api/vocabulary", headers=_headers())
        assert r.status_code == 200, r.text
        return r.json()


def _vocab_inject(manifest: dict) -> str:
    """DOM 桩 manifest 注入行（桩 fetch 的 /api/vocabulary 分支读取该全局量）。"""
    return "globalThis.VOCAB_MANIFEST = " + json.dumps(manifest, ensure_ascii=False) + ";"


def test_results_jump_to_task_item():
    """'View Result' jump behavior (DOM-stub driver): the results tab still scrolls to top; jumpTo mode does not,
    and after rendering, res-T9 (outside the top-30 window) is located by exact task_id and flash-highlighted."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable; cannot run DOM-stub regression")
    src = Path(__file__).resolve().parents[1].joinpath("web", "app.js").read_text(encoding="utf-8")
    inject = _vocab_inject(_vocabulary_manifest("web15jumpdrv"))
    d = os.path.join(BASE, "dom-result-jump")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    with open(os.path.join(d, "driver.js"), "w", encoding="utf-8") as f:
        f.write(_DOM_STUB_JS + "\n" + src + "\n" + inject + "\n" + _JUMP_DRIVER_JS)
    proc = subprocess.run([node, os.path.join(d, "driver.js")], check=False, capture_output=True, text=True, timeout=30)
    out = (proc.stdout or "").strip()
    assert proc.returncode == 0, f"driver failed rc={proc.returncode} out={out} err={proc.stderr}"
    rep = json.loads(out)
    assert rep["topAfterTab"] == 0, "tab switch to results must still scroll to top: " + out
    assert rep["noTopOnJump"], "jumpTo mode must not trigger scroll-to-top: " + out
    assert rep["exists"], "res-T9 card must exist after jump render: " + out
    assert rep["landed"], "must scrollIntoView res-T9 (exact task_id match): " + out
    assert rep["flash"], "located card must get res-flash highlight: " + out
    assert rep["anchor"], "card must carry data-task-id anchor: " + out


# ---------- #51：引擎可见性状态条（静态标记 + DOM 桩回归） ----------

def test_engine_strip_static_markers():
    """#51：index.html 容器 + app.js 拉取/置灰标记 + style.css chips 样式齐备。"""
    with TestClient(create_app(_settings("web51strip"))) as c:
        html = c.get("/").text
        assert 'id="engine-strip"' in html
        js = c.get("/app.js").text
        for marker in ('"/api/engines"', "refreshEngines", "未安装", "未挂载", "engine-chip"):
            assert marker in js, marker
        css = c.get("/style.css").text
        for marker in (".engine-strip", ".engine-chip", ".engine-chip.off", ".engine-chip.idle"):
            assert marker in css, marker


_ENGINES_DRIVER_JS = r"""(async () => {
  await refreshEngines();
  const strip = document.getElementById("engine-strip");
  const chips = (strip.children || []).map((c) => ({ text: c.textContent, cls: c.className }));
  const by = (n) => chips.find((c) => c.text.indexOf(n + " ") === 0);
  const jarvis = by("jarvis"), codex = by("codex"), opencode = by("opencode"), cline = by("cline");
  const ok = chips.length === 4
    && !!jarvis && jarvis.cls.indexOf("off") < 0 && jarvis.text.indexOf("就绪") >= 0
    && !!codex && codex.text.indexOf("0.178.0") >= 0 && codex.cls.indexOf("off") < 0
    && !!opencode && opencode.cls.indexOf("idle") >= 0 && opencode.text.indexOf("未挂载") >= 0
    && !!cline && cline.cls.indexOf("off") >= 0 && cline.text.indexOf("未安装") >= 0;
  process.stdout.write(JSON.stringify({ ok, chips }));
  process.exit(ok ? 0 : 1);
})().catch((e) => { process.stdout.write("DRIVER_FAIL " + String(e)); process.exit(2); });"""


def test_engine_strip_renders_states_with_uninstalled_grayed():
    """#51（DOM 桩 driver）：四态渲染——就绪带版本 / 就绪无版本 / 已装未挂载 idle /
    未安装 off 置灰 + 「未安装」标签（非错误展示）。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable; cannot run DOM-stub regression")
    src = Path(__file__).resolve().parents[1].joinpath("web", "app.js").read_text(encoding="utf-8")
    d = os.path.join(BASE, "dom-engines")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    with open(os.path.join(d, "driver.js"), "w", encoding="utf-8") as f:
        f.write(_DOM_STUB_JS + "\n" + src + "\n" + _ENGINES_DRIVER_JS)
    proc = subprocess.run([node, os.path.join(d, "driver.js")], check=False,
                          capture_output=True, text=True, timeout=30)
    out = (proc.stdout or "").strip()
    assert proc.returncode == 0, (
        f"driver failed rc={proc.returncode} out={out} err={proc.stderr}"
    )
    rep = json.loads(out)
    assert rep["ok"], "engine strip state rendering wrong: " + out


# ---------- #92：状态词表清单（后端唯一发布点，JS 只渲染不再手工镜像） ----------

def test_vocabulary_endpoint_publishes_backend_tables():
    """#92：清单与后端单一来源逐表对齐——终态集/活动集引 task_manager，
    可暂停集由 _ISSUE_TRANSITIONS 的 PAUSED 迁出推导（与 repo_config 判定同源），
    settled 分组 = 终态 + 瞬态 completed（展示策略）；挂既有 Bearer 鉴权。"""
    with TestClient(create_app(_settings("web92vocab"))) as c:
        assert c.get("/api/vocabulary").status_code == 401  # 不新开无鉴权面
        r = c.get("/api/vocabulary", headers=_headers())
        assert r.status_code == 200, r.text
        v = r.json()
    assert set(v["task_terminal_states"]) == TASK_TERMINAL_STATES
    assert set(v["task_display"]["active"]) == TASK_ACTIVE_STATES
    assert set(v["task_display"]["settled"]) == TASK_TERMINAL_STATES | {"completed"}
    expected_stoppable = {s for s, t in _ISSUE_TRANSITIONS.items() if "PAUSED" in t}
    assert set(v["factory_stoppable_states"]) == expected_stoppable
    # 既有三码标签不变（旧 JS REASON_LABEL 原值）；新码登记处即此表
    assert vocabulary.WAIT_REASON_LABELS == v["wait_reason_labels"]
    assert v["wait_reason_labels"]["blacklist"] == "黑名单拦截"
    assert v["wait_reason_labels"]["restart_reconciliation"] == "重启核对"
    assert v["wait_reason_labels"]["jarvis_interrupt"] == "Jarvis HITL 审批点"
    # 恢复标签：键钉住 recovery_view 输出枚举（枚举变化即失败，强制登记标签）
    assert set(v["recovery_labels"]["outcome"]) == {"in-flight", "released", "escalated"}
    action_labels = v["recovery_labels"]["action"]
    assert set(action_labels) == {"none", "machine-working", "human-intervention"}
    # 漂移护栏：_suggested_action 的全部输出都有标签（新枚举词未登记 → 红）
    for st in ("WAITING_HUMAN", "RECOVERING", "RECOVERY_VERIFYING", None, "SOMETHING_NEW"):
        assert _suggested_action(st) in action_labels, st
    # #112：agent 状态标签经清单发布（登记处 = 本模块 AGENT_STATUS_LABELS；
    # 前端 agentStatusLabel 零改动消费。键集与 catalog 单一来源的一致性由专测锁定）
    assert v["agent_status_labels"] == vocabulary.AGENT_STATUS_LABELS
    assert set(v["agent_status_labels"]) == set(AGENT_STATUSES)


def test_agent_status_labels_keyset_matches_catalog():
    """#112 护栏：AGENT_STATUS_LABELS 键集 == catalog.AGENT_STATUSES（单一来源）。

    新增 agent 状态未登记标签 → 红（强制同步登记处，防手抄漂移）；反向同理：
    登记了 catalog 没有的状态 → 红。文案建议值见 issue #112（改文案须 PR 说明）。
    """
    assert frozenset(vocabulary.AGENT_STATUS_LABELS) == frozenset(AGENT_STATUSES)


def test_app_js_has_no_manual_mirror_sets():
    """#92 验收：app.js 零手工镜像集合/标签表——分类表只经 /api/vocabulary 消费；
    recovery 渲染收成单一渲染器 recoveryDiagHtml。"""
    with TestClient(create_app(_settings("web92grep"))) as c:
        js = c.get("/app.js").text
        for gone in ("TERMINAL = new Set", "ACTIVE = new Set", "FACTORY_STOPPABLE",
                     "REASON_LABEL", "RECOVERY_OUTCOME_LABELS", "RECOVERY_ACTION_LABELS",
                     "factoryDiagHtml"):
            assert gone not in js, gone
        for marker in ('"/api/vocabulary"', "loadVocabulary", "recoveryDiagHtml",
                       "ensureVocabulary"):
            assert marker in js, marker


_VOCAB_E2E_DRIVER_JS = r"""(async () => {
  await loadVocabulary();
  // 模拟后端新登记的等待原因码：审批卡必须渲染其后端标签，不再「来源：未知」
  const card = approvalCard({
    run_id: "R1", task_id: "T1", wait_reason: "codex_hitl",
    pending_op: { pending_op: { kind: "write", path: "D:\\secret", detail: "d" } },
  });
  const html = card.innerHTML;
  const labeled = html.indexOf("Codex HITL 审批点") >= 0
    && html.indexOf("来源：codex_hitl") < 0;
  const noUnknown = html.indexOf("未知") < 0;
  // 对照 1：既有码经清单仍有原标签（行为不变）；对照 2：表外码如实回退不造假
  const legacy = srcLabel("blacklist");
  const fallback = srcLabel("never_registered_code");
  process.stdout.write(JSON.stringify({ labeled, noUnknown, legacy, fallback }));
  process.exit(labeled && noUnknown && legacy === "黑名单拦截"
    && fallback === "来源：never_registered_code" ? 0 : 1);
})().catch((e) => { process.stdout.write("DRIVER_FAIL " + String(e)); process.exit(2); });"""


def test_wait_reason_new_code_end_to_end_gets_label():
    """#92 端到端（本单价值所在）：后端登记新 wait-reason 码 → /api/vocabulary
    自动发布 → 前端装载清单 → 审批卡渲染新标签（JS 零改动），不再「来源：未知」。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable; cannot run DOM-stub regression")
    vocabulary.WAIT_REASON_LABELS["codex_hitl"] = "Codex HITL 审批点"
    try:
        manifest = _vocabulary_manifest("web92e2e")
    finally:
        vocabulary.WAIT_REASON_LABELS.pop("codex_hitl", None)
    # 后端半程：新码经端点自动发布（无需改任何前端代码）
    assert manifest["wait_reason_labels"]["codex_hitl"] == "Codex HITL 审批点"
    src = Path(__file__).resolve().parents[1].joinpath("web", "app.js").read_text(encoding="utf-8")
    inject = _vocab_inject(manifest)
    d = os.path.join(BASE, "dom-vocab")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    with open(os.path.join(d, "driver.js"), "w", encoding="utf-8") as f:
        f.write(_DOM_STUB_JS + "\n" + src + "\n" + inject + "\n" + _VOCAB_E2E_DRIVER_JS)
    proc = subprocess.run([node, os.path.join(d, "driver.js")], check=False,
                          capture_output=True, text=True, timeout=30)
    out = (proc.stdout or "").strip()
    assert proc.returncode == 0, f"driver failed rc={proc.returncode} out={out} err={proc.stderr}"
    rep = json.loads(out)
    assert rep["labeled"], "new wait-reason code must render its backend label: " + out
    assert rep["noUnknown"], "approval card must not render 「来源：未知」: " + out
    assert rep["legacy"] == "黑名单拦截", "existing code label must not regress: " + out
    assert rep["fallback"] == "来源：never_registered_code", \
        "unregistered code must fall back honestly: " + out


# ---------- #93：Agent 目录面板（消费票 02 端点 + #92 词表清单，零新后端） ----------

def test_frontend_agent_catalog_markers():
    """#93/#127：Agent 目录面板——入口 tab + 面板容器（index.html）+ app.js 对
    /api/agents 有真实消费（列表/审批/拒绝/启停，grep 可证）+ 状态标签消费词表
    清单字段；#127：操作按钮只按后端 actions 清单渲染（动作→按钮外观表 +
    清单消费，清单缺失不渲染按钮）——静态 marker 守门，DOM 桩行为回归见
    test_agent_catalog_panel_four_operations。"""
    with TestClient(create_app(_settings("web93agents"))) as c:
        html = c.get("/").text
        for marker in ('data-panel="agents"', 'id="panel-agents"', 'id="agent-list"',
                       'id="btn-refresh-agents"'):
            assert marker in html, marker
        js = c.get("/app.js").text
        for marker in ('api("/api/agents")', "refreshAgents", "renderAgents", "agentCard",
                       "agentAction", "agentStatusLabel", "agentStatusLabels",
                       # #127：按钮按后端 actions 清单渲染（外观表 + 清单消费 + data-act 绑定）
                       "AGENT_ACTION_BUTTONS", "a.actions", 'data-act="'):
            assert marker in js, marker
        css = c.get("/style.css").text
        assert ".agent-group-head" in css


_AGENT_PANEL_DRIVER_JS = r"""(async () => {
  const realFetch = globalThis.fetch;
  const posts = [];
  globalThis.fetch = async (p, o) => {
    if (o && o.method) { posts.push(String(p)); return { ok: true, status: 200, json: async () => ({}) }; }
    if (String(p) === "/api/agents") {
      return { ok: true, status: 200, json: async () => ({ agents: AGENTS_FIXTURE }) };
    }
    return realFetch(p, o);
  };
  await loadVocabulary();  // 真后端清单注入：#112 已发布 agent_status_labels 七态（不再模拟）
  switchPanel("agents");   // tab 路径：面板切换 → refreshAgents 全量渲染
  await new Promise((r) => setTimeout(r, 30));
  const box = document.getElementById("agent-list");
  const kids = box.children || [];
  const heads = kids.filter((k) => k.className.indexOf("agent-group-head") >= 0);
  const cards = kids.filter((k) => k.className.indexOf("agent-card") >= 0);
  const grouped = heads.length === 3 && cards.length === 4;  // 三状态 → 三组头 + 四卡（含无 actions 的 ghost 卡）
  const h0 = heads.length ? heads[0].innerHTML : "";
  const h2 = heads.length === 3 ? heads[2].innerHTML : "";
  const vocabLabel = h0.indexOf("待审批") >= 0;             // 登记码 → 中文（真清单，#112 后端发布）
  const disabledLabel = h2.indexOf("已停用") >= 0;          // #112：disabled 由回退原码转为登记中文
  // 表外码如实回退原状态码，不造假标签（同 #92 srcLabel 对照纪律）
  const fallbackRaw = agentStatusLabel("never_registered_code") === "never_registered_code";
  const cardOf = (aid) => cards.find((c) => c.innerHTML.indexOf(aid) >= 0);
  const cNew = cardOf("codex:newone"), cWork = cardOf("codex:worker");
  const cJarvis = cardOf("jarvis:default"), cGhost = cardOf("codex:ghost");
  // 按钮只按后端 actions 清单渲染（#127）：清单内按钮齐备，清单外按钮不出现
  const newoneOps = !!cNew && cNew.innerHTML.indexOf('data-act="approve"') >= 0
    && cNew.innerHTML.indexOf('data-act="reject"') >= 0
    && cNew.innerHTML.indexOf('data-act="disable"') >= 0
    && cNew.innerHTML.indexOf('data-act="enable"') < 0;
  const workerToggle = !!cWork && cWork.innerHTML.indexOf('data-act="enable"') >= 0
    && cWork.innerHTML.indexOf('data-act="disable"') < 0;   // 已停用 → 开关位显「启用」
  // #127 本单价值：available 内建（jarvis:default）清单无 approve → 不再显示
  // 「审批通过」（再批必 409）；reject/启停仍在清单内照常渲染
  const jarvisNoApprove = !!cJarvis && cJarvis.innerHTML.indexOf('data-act="approve"') < 0
    && cJarvis.innerHTML.indexOf('data-act="reject"') >= 0
    && cJarvis.innerHTML.indexOf('data-act="disable"') >= 0;
  // fail-closed：无 actions 字段的卡片不渲染任何操作按钮（好过必败按钮）
  const ghostFailClosed = !!cGhost && cGhost.innerHTML.indexOf("data-act=") < 0;
  // 四操作各打各的端点（agent_id 经 encodeURIComponent，冒号 → %3A，同 tasks/approvals 纪律）
  await agentAction("codex:newone", "approve");
  await agentAction("codex:newone", "reject");
  await agentAction("codex:worker", "disable");
  await agentAction("jarvis:default", "enable");
  const want = ["/api/agents/codex%3Anewone/approve", "/api/agents/codex%3Anewone/reject",
    "/api/agents/codex%3Aworker/disable", "/api/agents/jarvis%3Adefault/enable"];
  const opsOk = want.every((w) => posts.indexOf(w) >= 0);
  process.stdout.write(JSON.stringify({ grouped, vocabLabel, disabledLabel, fallbackRaw, newoneOps, workerToggle, jarvisNoApprove, ghostFailClosed, opsOk, posts }));
  process.exit(grouped && vocabLabel && disabledLabel && fallbackRaw && newoneOps && workerToggle && jarvisNoApprove && ghostFailClosed && opsOk ? 0 : 1);
})().catch((e) => { process.stdout.write("DRIVER_FAIL " + String(e)); process.exit(2); });"""

_AGENT_FIXTURE_JS = r"""const AGENTS_FIXTURE = [
  { agent_id: "codex:newone", engine: "codex", engine_profile_id: "newone", name: "New One",
    description: "user profile", source_scope: "user", source_id: "newone",
    invocation_mode: "delegated_only", discovery_status: "pending_review",
    trust_state: "pending", override: {}, effective_status: "pending_review",
    actions: ["approve", "reject", "disable"] },
  { agent_id: "jarvis:default", engine: "jarvis", engine_profile_id: "default", name: "Jarvis 默认",
    source_scope: "builtin", source_id: "default", invocation_mode: "direct",
    discovery_status: "available", trust_state: "trusted", override: {}, effective_status: "available",
    actions: ["reject", "disable"] },
  { agent_id: "codex:worker", engine: "codex", engine_profile_id: "worker", name: "Codex Worker",
    source_scope: "builtin", source_id: "worker", invocation_mode: "delegated_only",
    discovery_status: "available", trust_state: "trusted",
    override: { enabled: false, alias: null, extra_capabilities: [], routing_priority: 0,
                auto_route_allowed: false },
    effective_status: "disabled",
    actions: ["reject", "enable"] },
  // #127 fail-closed 对照：故意不带 actions 字段（如旧后端/字段缺口）→ 无操作按钮
  { agent_id: "codex:ghost", engine: "codex", engine_profile_id: "ghost", name: "Ghost",
    source_scope: "user", source_id: "ghost", invocation_mode: "direct",
    discovery_status: "available", trust_state: "pending", override: {}, effective_status: "available" },
];"""


def test_agent_catalog_panel_four_operations():
    """#93/#127（DOM 桩 driver）：列表按状态分组渲染 + 审批/拒绝/启停四操作各打各的
    /api/agents 端点 + 按钮只按后端 actions 清单渲染（#127）：available 内建不显
    「审批通过」（再批必 409），无 actions 字段的卡片不渲染任何操作按钮
    （fail-closed）；状态标签消费词表清单 agent_status_labels——#112 后端已真实
    发布七态，本测用真清单端到端验证「登记 → 发布 → 前端零改动渲染中文」；
    表外码如实回退原状态码（不造假标签）。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable; cannot run DOM-stub regression")
    src = Path(__file__).resolve().parents[1].joinpath("web", "app.js").read_text(encoding="utf-8")
    manifest = _vocabulary_manifest("web93drv")
    # #112 前此处模拟注入 agent_status_labels（字段缺口，后端另单）；现已收口——
    # 真清单直用，disabled 等七态均渲染后端中文标签；回退对照改用表外码（driver 内）
    d = os.path.join(BASE, "dom-agents")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    with open(os.path.join(d, "driver.js"), "w", encoding="utf-8") as f:
        f.write(_DOM_STUB_JS + "\n" + src + "\n" + _vocab_inject(manifest)
                + "\n" + _AGENT_FIXTURE_JS + "\n" + _AGENT_PANEL_DRIVER_JS)
    proc = subprocess.run([node, os.path.join(d, "driver.js")], check=False,
                          capture_output=True, text=True, timeout=30)
    out = (proc.stdout or "").strip()
    assert proc.returncode == 0, f"driver failed rc={proc.returncode} out={out} err={proc.stderr}"
    rep = json.loads(out)
    assert rep["grouped"], "list must render grouped by status (3 groups + 4 cards): " + out
    assert rep["vocabLabel"], "registered status label must come from the real vocabulary manifest: " + out
    assert rep["disabledLabel"], "newly registered status (disabled) must render its Chinese label: " + out
    assert rep["fallbackRaw"], "unregistered status code must fall back to raw code: " + out
    assert rep["newoneOps"], "pending_review agent card must carry approve/reject/disable actions: " + out
    assert rep["workerToggle"], "disabled agent toggle must offer enable: " + out
    assert rep["jarvisNoApprove"], "available builtin must not offer approve (would 409): " + out
    assert rep["ghostFailClosed"], "agent without actions must render no operation buttons (fail-closed): " + out
    assert rep["opsOk"], "four operations must hit their endpoints: " + out


# ---------- #99 档位可见性（DOM 桩 driver）：行级徽章数据流 + 开启确认框档位提示 ----------
# 徽章数据流：refreshFactory 并行读既有 GET /api/factory/repo/autonomy（不加新后端）
# → factoryRow 渲染徽章；切换档位后刷新即更新；表外码如实回退；读取失败不渲染。
# driver 内将 refreshFactoryDashboard / refreshFactoryCampaigns 置 no-op：两者属
# 兄弟子系统（监控台/战役区，目标元素不在最小 DOM 桩内），与徽章数据流无关，
# 隔离掉以免最小桩下的无关 unhandled rejection 掩盖本用例断言。
_TIER_BADGE_DRIVER_JS = r"""(async () => {
  refreshFactoryDashboard = async () => {};
  refreshFactoryCampaigns = async () => {};
  const TIERS = { tier: "ai-first", fail: false };
  globalThis.fetch = async (path) => {
    _fetchCalls.push(String(path));
    const p = String(path);
    if (p.indexOf("/api/factory/status") === 0) {
      return { ok: true, status: 200, json: async () => ({
        projects: [{ repo_id: "owner/repo", base_ref: "master", enabled: true,
                     issue_counts: { BLOCKED: 1 }, blocked_issues: [] }],
      }) };
    }
    if (p.indexOf("/api/factory/repo/autonomy") === 0) {
      if (TIERS.fail) return { ok: false, status: 500, text: async () => "boom" };
      return { ok: true, status: 200, json: async () => ({
        repo_id: "owner/repo",
        config: { tier: TIERS.tier, tier_explicit: true, max_parallel: null },
      }) };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };
  const rowHtml = async () => {
    await refreshFactory();
    const box = document.getElementById("factory-list");
    return box.children.length ? box.children[0].innerHTML : "";
  };
  const h1 = await rowHtml();
  const badgeAi = h1.indexOf("factory-tier-badge") >= 0
    && h1.indexOf("AI 先判（ai-first）") >= 0;
  TIERS.tier = "human";                       // 切换档位
  const h2 = await rowHtml();                 // 刷新即更新
  const badgeHuman = h2.indexOf("人决策（human）") >= 0
    && h2.indexOf("AI 先判") < 0;
  TIERS.tier = "weird-tier";                  // 表外码：如实显示原码不造假标签
  const h3 = await rowHtml();
  const badgeRaw = h3.indexOf("factory-tier-badge") >= 0
    && h3.indexOf("weird-tier") >= 0;
  TIERS.fail = true;                          // 读取失败：不渲染徽章（fail-soft）
  const h4 = await rowHtml();
  const badgeOmitted = h4.indexOf("factory-tier-badge") < 0;
  const ok = badgeAi && badgeHuman && badgeRaw && badgeOmitted;
  process.stdout.write(JSON.stringify({ badgeAi, badgeHuman, badgeRaw, badgeOmitted }));
  process.exit(ok ? 0 : 1);
})().catch((e) => { process.stdout.write("DRIVER_FAIL " + String(e)); process.exit(2); });"""


def test_factory_tier_badge_data_flow():
    """#99：档位徽章数据流——读既有 autonomy 端点渲染行级徽章；切换档位后
    刷新即更新；表外码如实回退（#92 纪律）；读取失败不渲染（fail-soft）。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable; cannot run DOM-stub regression")
    src = Path(__file__).resolve().parents[1].joinpath("web", "app.js").read_text(encoding="utf-8")
    d = os.path.join(BASE, "dom-tier-badge")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    with open(os.path.join(d, "driver.js"), "w", encoding="utf-8") as f:
        f.write(_DOM_STUB_JS + "\n" + src + "\n" + _TIER_BADGE_DRIVER_JS)
    proc = subprocess.run([node, os.path.join(d, "driver.js")], check=False,
                          capture_output=True, text=True, timeout=30)
    out = (proc.stdout or "").strip()
    assert proc.returncode == 0, f"driver failed rc={proc.returncode} out={out} err={proc.stderr}"
    rep = json.loads(out)
    assert rep["badgeAi"], "initial tier badge missing/wrong: " + out
    assert rep["badgeHuman"], "badge not updated after tier switch + refresh: " + out
    assert rep["badgeRaw"], "unknown tier code must render raw (no fabricated label): " + out
    assert rep["badgeOmitted"], "autonomy read failure must omit badge (fail-soft): " + out


# 开启确认框档位提示：full 档明确告知「失败 issue 将自主终止」（共识 2）；
# 各档带标签+描述；表外码如实；读取失败降级如实提示、不阻断开启。
_TIER_CONFIRM_DRIVER_JS = r"""(async () => {
  const cases = [
    { tier: "full", want: ["全托管（full）", "失败 issue 将自主终止", "零人工决策点"] },
    { tier: "ai-first", want: ["AI 先判（ai-first）", "高置信自动处置", "低置信升级人工"] },
    { tier: "human", want: ["人决策（human）", "一切升级人工"] },
    { tier: "weird-tier", want: ["weird-tier"] },
    { tier: null, fail: true, want: ["自治档位读取失败"] },
  ];
  let allOk = true;
  const report = [];
  for (const c of cases) {
    globalThis.fetch = async (path) => {
      _fetchCalls.push(String(path));
      const p = String(path);
      if (p.indexOf("/api/factory/repo/issues") === 0) {
        return { ok: true, status: 200, json: async () => ({ issues: [] }) };
      }
      if (p.indexOf("/api/factory/repo/autonomy") === 0) {
        if (c.fail) return { ok: false, status: 500, text: async () => "boom" };
        return { ok: true, status: 200, json: async () => ({
          repo_id: "owner/repo",
          config: { tier: c.tier, tier_explicit: true, max_parallel: null },
        }) };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    };
    const before = _createdEls.length;
    factoryConfirmStart("owner/repo");  // 等待确认按钮点击，不 await（driver 不点）
    await new Promise((r) => setTimeout(r, 50));
    const dlg = _createdEls.slice(before)
      .filter((e) => e.tagName === "dialog").pop();
    const html = dlg ? dlg.innerHTML : "";
    const missing = c.want.filter((w) => html.indexOf(w) < 0);
    report.push({ tier: String(c.tier), ok: missing.length === 0, missing });
    if (missing.length) allOk = false;
  }
  process.stdout.write(JSON.stringify({ allOk, report }));
  process.exit(allOk ? 0 : 1);
})().catch((e) => { process.stdout.write("DRIVER_FAIL " + String(e)); process.exit(2); });"""


def test_factory_confirm_start_shows_tier_notice():
    """#99：开启工厂确认框带档位信息——full 档明确告知「失败 issue 将自主
    终止」；表外码如实回退；autonomy 读取失败降级如实提示。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable; cannot run DOM-stub regression")
    src = Path(__file__).resolve().parents[1].joinpath("web", "app.js").read_text(encoding="utf-8")
    d = os.path.join(BASE, "dom-tier-confirm")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    with open(os.path.join(d, "driver.js"), "w", encoding="utf-8") as f:
        f.write(_DOM_STUB_JS + "\n" + src + "\n" + _TIER_CONFIRM_DRIVER_JS)
    proc = subprocess.run([node, os.path.join(d, "driver.js")], check=False,
                          capture_output=True, text=True, timeout=30)
    out = (proc.stdout or "").strip()
    assert proc.returncode == 0, f"driver failed rc={proc.returncode} out={out} err={proc.stderr}"
    rep = json.loads(out)
    assert rep["allOk"], "confirm-start dialog must carry tier notice: " + out