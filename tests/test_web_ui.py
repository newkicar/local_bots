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
    _listeners: {},
    children: [],
    style: { cssText: "" },
    dataset: {},
    value: "",
    scrollTop: 0,
    scrollHeight: 0,
    clientHeight: 0,
    addEventListener(type, fn) {
      // #168：记录监听器（driver 可直接触发 click 等事件；原 no-op 语义不变）
      (el._listeners[type] = el._listeners[type] || []).push(fn);
    },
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
  "factory-dashboard", // #168：监控台容器（refreshFactoryDashboard 挂载点）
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
# 兄弟子系统（监控台/战役区），与徽章数据流无关（#168 起 factory-dashboard 容器
# 已入最小 DOM 桩，隔离仍保留：避免无关刷新路径掩盖本用例断言）。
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


# ---------- #168 工厂监控台重做（DOM 桩 driver）：代理工作台 / Issue 流水线 / 自动刷新 ----------
# 固定快照 fixture 覆盖验收口径：3 运行中角色 + 1 卡滞 + 1 等待审批 + 1 已完成 + 1 外部来源；
# 1 正常流水线 issue（developing）+ 1 阻塞 issue（不硬塞流水线）+ 1 完成 issue；
# PR checks 通过/失败/缺失三态；worktree 占用；时间线含表外 kind（原样保留）。
_FACTORY_FIXTURE_JS = r"""function _fdashAllText(el) {
  let t = (el._text || "") + " " + (el._html || "");
  (el.children || []).forEach((c) => { t += " " + _fdashAllText(c); });
  return t;
}
const FDASH_SNAP = {
  generated_at: "2026-12-30T08:00:00+00:00",
  conversation: null,
  stall_threshold_min: 30,
  summary: { running_agents: 4, active_issues: 1, attention_count: 2,
             waiting_ci_or_review: 0, breaker_active: false,
             generated_at: "2026-12-30T08:00:00+00:00" },
  event_coverage: "complete",
  repos: [],
  task_status: { active: 3, queued: 1 },
  issues: [
    { issue_id: "iss-dev", repo_id: "owner/repo", gh_issue_number: 101,
      state: "DEVELOPING", state_label: "开发中", completed: false, waiting: false,
      stage: "developing", stage_label: "开发", stage_index: 1,
      last_event_at: "2026-12-30T07:50:00+00:00",
      waiting_reason: null, next_action: "开发任务完成后提 PR",
      waiting_view: null, recovery: {}, pr_number: null, head_sha: null,
      retry_count: 0, upstreams: [], blocked_evidence: null,
      dev_task: { task_id: "task-dev", status: "running", status_label: "运行中",
                  agent_id: "codex:dev-1", engine: "codex", run_id: "run-1",
                  branch: "feature/issue-101", worktree: "wt-101",
                  updated_at: "2026-12-30T07:55:00+00:00", retry_count: 0 },
      review_task: { task_id: null, pr_number: null, head_sha: null } },
    { issue_id: "iss-blocked", repo_id: "owner/repo", gh_issue_number: 102,
      state: "BLOCKED", state_label: "已阻塞", completed: false, waiting: false,
      stage: "blocked", stage_label: "阻塞", stage_index: null,
      last_event_at: "2026-12-30T06:00:00+00:00",
      waiting_reason: "恢复预算耗尽，等待人工", next_action: "人工解除阻塞或调整预算",
      waiting_view: { last_event_at: "2026-12-30T06:00:00+00:00", stalled_suspected: true },
      recovery: { state: "awaiting_human" }, pr_number: null, head_sha: null,
      retry_count: 2, upstreams: [], blocked_evidence: "merge_conflict",
      dev_task: { task_id: null, status: "unknown", status_label: "未知",
                  agent_id: null, engine: null, run_id: null,
                  branch: null, worktree: null, updated_at: null, retry_count: 0 },
      review_task: { task_id: null, pr_number: null, head_sha: null } },
    { issue_id: "iss-done", repo_id: "owner/repo", gh_issue_number: 100,
      state: "DONE", state_label: "已完成", completed: true, waiting: false,
      stage: "done", stage_label: "完成", stage_index: null,
      last_event_at: "2026-12-29T10:00:00+00:00",
      waiting_reason: null, next_action: null,
      waiting_view: null, recovery: {}, pr_number: 99, head_sha: "abc1234def",
      retry_count: 0, upstreams: [], blocked_evidence: null,
      dev_task: { task_id: "task-old", status: "reported", status_label: "已上报",
                  agent_id: "codex:dev-1", engine: "codex", run_id: "run-0",
                  branch: "feature/issue-100", worktree: null,
                  updated_at: "2026-12-29T10:00:00+00:00", retry_count: 0 },
      review_task: { task_id: "task-rev", pr_number: 99, head_sha: "abc1234def" } },
  ],
  agents: [
    { issue_id: "iss-dev", state: "DEVELOPING", state_label: "开发中", active: true,
      roles: [
        { role: "dev", task_id: "task-dev", status: "running", status_label: "运行中",
          agent_id: "codex:dev-1", stalled: false, issue_number: 101,
          issue_title: "开发任务甲", source: "factory",
          started_at: "2026-12-30T07:00:00+00:00",
          updated_at: "2026-12-30T07:55:00+00:00", elapsed_seconds: 3600,
          last_activity_at: "2026-12-30T07:55:00+00:00",
          attention: false, attention_reason: null,
          current_action: null, last_heartbeat_at: null },
        { role: "planner", task_id: "task-plan", status: "running", status_label: "运行中",
          agent_id: "codex:planner-1", stalled: false, issue_number: 101,
          issue_title: "开发任务甲", source: "factory",
          started_at: "2026-12-30T06:30:00+00:00",
          updated_at: "2026-12-30T07:50:00+00:00", elapsed_seconds: 5400,
          last_activity_at: "2026-12-30T07:50:00+00:00",
          attention: false, attention_reason: null,
          current_action: null, last_heartbeat_at: null },
      ] },
    { issue_id: "iss-stall", state: "DEVELOPING", state_label: "开发中", active: true,
      roles: [
        { role: "dev", task_id: "task-stall", status: "running", status_label: "运行中",
          agent_id: "codex:stall-1", stalled: true, issue_number: 103,
          issue_title: "卡滞任务乙", source: "factory",
          started_at: "2026-12-30T05:00:00+00:00",
          updated_at: "2026-12-30T05:10:00+00:00", elapsed_seconds: 10800,
          last_activity_at: "2026-12-30T05:10:00+00:00",
          attention: true, attention_reason: "stalled",
          current_action: null, last_heartbeat_at: null },
      ] },
    { issue_id: "iss-approval", state: "PR_OPEN", state_label: "PR已开", active: true,
      roles: [
        { role: "reviewer", task_id: "task-rev2", status: "waiting-approval",
          status_label: "等待审批", agent_id: "codex:rev-1", approval_pending: true,
          stalled: false, issue_number: 104, issue_title: "评审任务丙",
          source: "factory", started_at: "2026-12-30T07:20:00+00:00",
          updated_at: "2026-12-30T07:40:00+00:00", elapsed_seconds: 1200,
          last_activity_at: "2026-12-30T07:40:00+00:00",
          attention: true, attention_reason: "waiting_approval",
          current_action: null, last_heartbeat_at: null },
      ] },
    { issue_id: "iss-done", state: "DONE", state_label: "已完成", active: false,
      roles: [
        { role: "dev", task_id: "task-old", status: "reported", status_label: "已上报",
          agent_id: "codex:dev-1", stalled: false, issue_number: 100,
          issue_title: "历史任务", source: "factory",
          started_at: "2026-12-29T09:00:00+00:00",
          updated_at: "2026-12-29T10:00:00+00:00", elapsed_seconds: 3600,
          last_activity_at: "2026-12-29T10:00:00+00:00",
          attention: false, attention_reason: null,
          current_action: null, last_heartbeat_at: null },
      ] },
    { issue_id: "iss-ext", state: "DEVELOPING", state_label: "开发中", active: true,
      roles: [
        { role: "external", task_id: null, status: "running", status_label: "运行中",
          agent_id: "worker-9", stalled: false, issue_number: 105,
          issue_title: "外部代理丁", source: "opencode",
          started_at: "2026-12-30T07:30:00+00:00",
          updated_at: "2026-12-30T07:58:00+00:00", elapsed_seconds: 1680,
          last_activity_at: "2026-12-30T07:58:00+00:00",
          attention: false, attention_reason: null,
          current_action: null, last_heartbeat_at: null },
      ] },
  ],
  worktrees: [
    { worktree_id: "wt-101", issue_id: "iss-dev", path: "D:\\ws\\wt-101",
      branch: "feature/issue-101", state: "active",
      created_at: "2026-12-30T06:00:00+00:00",
      updated_at: "2026-12-30T07:00:00+00:00", repo_id: "owner/repo",
      lease_holder: "iss-dev", occupied: true, git_state: "unknown" },
  ],
  approvals: [
    { approval_id: "ap-1", kind: "shell", path: "rm -rf build", task_id: "task-rev2",
      issue_id: "iss-approval", agent_id: "codex:rev-1", task_status: "waiting-approval",
      waited_minutes: 20, timed_out: false, wait_reason: "shell_write",
      wait_requested_at: "2026-12-30T07:40:00+00:00", timeout_at: null },
  ],
  prs: [
    { repo_id: "owner/repo", pr_number: 99, head_sha: "abc1234def567",
      state: "MERGED", state_label: "合并中", merge_id: "m-1",
      checks: { status: "passed", reason: null, checks: [],
                fetched_at: "2026-12-30T07:00:00+00:00" } },
    { repo_id: "owner/repo", pr_number: 98, head_sha: "deadbeef123",
      state: "PR_OPEN", state_label: "PR已开", merge_id: null,
      checks: { status: "failed", reason: null, checks: [],
                fetched_at: "2026-12-30T07:00:00+00:00" } },
    { repo_id: "owner/repo", pr_number: 97, head_sha: null,
      state: "unknown", state_label: null, merge_id: null, checks: null },
  ],
};
/* 空快照降级 fixture：summary/task_status 缺失、各列表为空 → 一律「未知」/显式空态 */
const FDASH_EMPTY_SNAP = {
  generated_at: null, conversation: null, stall_threshold_min: null,
  summary: null, event_coverage: null, repos: [], issues: [], agents: [],
  worktrees: [], approvals: [], prs: [], task_status: null,
};
const FDASH_TL = {
  events: [
    { event_id: 1, object_id: "iss-dev", kind: "task_created", from_state: null,
      to_state: "DEVELOPING", ts: "2026-12-30T07:00:00+00:00", lane: null,
      result_parsed: null },
    { event_id: 2, object_id: "iss-blocked", kind: "weird_kind_xyz",
      from_state: "REVIEWING", to_state: "BLOCKED",
      ts: "2026-12-30T06:00:00+00:00", lane: "recovery", result_parsed: null },
  ],
  next_cursor: null,
};"""

_FACTORY_RENDER_DRIVER_JS = r"""(async () => {
  await ensureVocabulary();
  let SNAP = FDASH_SNAP;
  globalThis.fetch = async (path) => {
    _fetchCalls.push(String(path));
    const p = String(path);
    if (p.indexOf("/api/factory/dashboard/timeline") === 0) {
      return { ok: true, status: 200, json: async () => FDASH_TL };
    }
    if (p.indexOf("/api/factory/dashboard") === 0) {
      return { ok: true, status: 200, json: async () => SNAP };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };
  await refreshFactoryDashboard();
  const box = document.getElementById("factory-dashboard");
  const sec = (id) => box.children.filter((x) => x.id === id)[0] || null;
  const text = _fdashAllText(box);
  // 状态条 + KPI：消费 summary（attention_count=2 → 「需要关注」）
  const st = sec("fdash-status");
  const bar = st ? st.children[0] : null;
  const kpiGrid = st ? st.children[1] : null;
  const kpi = (i) => (kpiGrid && kpiGrid.children[i] ? kpiGrid.children[i].innerHTML : "");
  const statusOk = !!bar && bar.innerHTML.indexOf("需要关注") >= 0
    && bar.innerHTML.indexOf("最后刷新") >= 0;
  const kpiOk = kpi(0).indexOf("运行中代理") >= 0 && kpi(0).indexOf(">4<") >= 0
    && kpi(1).indexOf("进行中 Issue") >= 0 && kpi(1).indexOf(">1<") >= 0
    && kpi(2).indexOf("需要关注") >= 0 && kpi(2).indexOf(">2<") >= 0
    && kpi(3).indexOf("等待 CI / 评审") >= 0 && kpi(3).indexOf(">0<") >= 0;
  // 代理工作台：6 张角色卡；当前动作/心跳契约字段 null → 如实文案；外部来源徽标
  const ag = sec("fdash-agents");
  const cards = ag ? ag.children[1] : null;
  const agentOk = !!cards && cards.children.length === 6
    && text.indexOf("暂无动作上报") >= 0
    && text.indexOf("代理 codex:dev-1") >= 0
    && text.indexOf("#101 开发任务甲") >= 0
    && text.indexOf("关注：卡滞") >= 0
    && text.indexOf("关注：等待审批") >= 0
    && text.indexOf("opencode") >= 0        // #170：外部来源徽章如实显示 source 原值
    && text.indexOf("<b>外部代理</b>") >= 0  // #170：role=external → 中文角色标签
    && text.indexOf("1 小时 0 分钟") >= 0
    && text.indexOf("心跳 无") >= 0;
  // Issue 流水线：六阶段（当前高亮/过往完成色/未到置灰）；阻塞不硬塞流水线
  const issText = _fdashAllText(sec("fdash-issues"));
  const pipeOk = issText.indexOf("fdash-stage done") >= 0
    && issText.indexOf("fdash-stage cur") >= 0
    && issText.indexOf("fdash-stage todo") >= 0
    && issText.indexOf("规划") >= 0 && issText.indexOf("提 PR") >= 0
    && issText.indexOf("评审") >= 0 && issText.indexOf("CI") >= 0
    && issText.indexOf("合并") >= 0
    && (issText.match(/fdash-pipe/g) || []).length === 1;
  const blockedOk = issText.indexOf("fdash-flag bad") >= 0
    && issText.indexOf("恢复预算耗尽，等待人工") >= 0
    && issText.indexOf("人工解除阻塞或调整预算") >= 0
    && issText.indexOf("fdash-flag ok") >= 0;   // 完成 issue 醒目标签
  // PR / CI：通过/失败/缺失三态；Worktree：占用 + git 实况不猜
  const prText = _fdashAllText(sec("fdash-prs"));
  const prOk = prText.indexOf("CI 通过") >= 0 && prText.indexOf("CI 失败") >= 0
    && prText.indexOf("CI 未知") >= 0;
  const wtText = _fdashAllText(sec("fdash-worktrees"));
  const wtOk = wtText.indexOf("占用") >= 0 && wtText.indexOf("feature/issue-101") >= 0
    && wtText.indexOf("git 实况 未知") >= 0;
  // 审批保留 + 时间线可读（表外 kind 原样保留）
  const apOk = _fdashAllText(sec("fdash-approvals")).indexOf("shell") >= 0;
  const tlText = fdash.tlHead ? _fdashAllText(fdash.tlHead) : "";
  const tlOk = tlText.indexOf("创建任务") >= 0 && tlText.indexOf("weird_kind_xyz") >= 0
    && tlText.indexOf("恢复") >= 0;
  // 全量渲染无 undefined / NaN
  const clean = text.indexOf("undefined") < 0 && text.indexOf("NaN") < 0;
  // 降级：空快照（summary=null、列表全空）→ 「未知」+ 显式空态，仍无 undefined/NaN
  SNAP = FDASH_EMPTY_SNAP;
  await refreshFactoryDashboard();
  const text2 = _fdashAllText(box);
  const degradeOk = text2.indexOf("未知") >= 0 && text2.indexOf("暂无监控数据") >= 0
    && text2.indexOf("暂无代理活动") >= 0
    && text2.indexOf("undefined") < 0 && text2.indexOf("NaN") < 0;
  const ok = statusOk && kpiOk && agentOk && pipeOk && blockedOk && prOk && wtOk
    && apOk && tlOk && clean && degradeOk;
  process.stdout.write(JSON.stringify({ statusOk, kpiOk, agentOk, pipeOk, blockedOk,
    prOk, wtOk, apOk, tlOk, clean, degradeOk }));
  process.exit(ok ? 0 : 1);
})().catch((e) => { process.stdout.write("DRIVER_FAIL " + String(e) + " " + String(e && e.stack)); process.exit(2); });"""


def test_factory_dashboard_renders_workbench_pipeline_and_degrades():
    """#168（DOM 桩 driver）：监控台按固定快照渲染——状态条三态 + summary KPI、
    代理角色卡（当前动作/心跳 null → 如实文案、卡滞/等待审批关注原因、外部来源
    徽标）、Issue 六阶段流水线（当前高亮/过往完成色；阻塞不硬塞、带等待原因与
    下一步）、PR/CI 三态、Worktree 占用、审批与时间线保留（表外 kind 原样）；
    空快照降级「未知」；全程无 undefined/NaN。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable; cannot run DOM-stub regression")
    src = Path(__file__).resolve().parents[1].joinpath("web", "app.js").read_text(encoding="utf-8")
    manifest = _vocabulary_manifest("web168render")
    d = os.path.join(BASE, "dom-fdash-render")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    with open(os.path.join(d, "driver.js"), "w", encoding="utf-8") as f:
        f.write(_DOM_STUB_JS + "\n" + src + "\n" + _vocab_inject(manifest)
                + "\n" + _FACTORY_FIXTURE_JS + "\n" + _FACTORY_RENDER_DRIVER_JS)
    proc = subprocess.run([node, os.path.join(d, "driver.js")], check=False,
                          capture_output=True, text=True, timeout=30)
    out = (proc.stdout or "").strip()
    assert proc.returncode == 0, f"driver failed rc={proc.returncode} out={out} err={proc.stderr}"
    rep = json.loads(out)
    for k, v in rep.items():
        assert v, "factory dashboard render check failed: " + k + " -> " + out


_FACTORY_FILTER_DRIVER_JS = r"""(async () => {
  await ensureVocabulary();
  globalThis.fetch = async (path) => {
    _fetchCalls.push(String(path));
    const p = String(path);
    if (p.indexOf("/api/factory/dashboard/timeline") === 0) {
      return { ok: true, status: 200, json: async () => ({ events: [], next_cursor: null }) };
    }
    if (p.indexOf("/api/factory/dashboard") === 0) {
      return { ok: true, status: 200, json: async () => FDASH_SNAP };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };
  const box = document.getElementById("factory-dashboard");
  const agentsSec = () => box.children.filter((x) => x.id === "fdash-agents")[0];
  const clickFilter = (label) => {
    const bar = agentsSec().children[0];
    const btn = bar.children.filter((b) => b.textContent === label)[0];
    if (!btn) return false;
    (btn._listeners.click || []).forEach((fn) => fn());
    return true;
  };
  const cardCount = () => agentsSec().children[1].children
    .filter((c) => c.className.indexOf("fdash-agent") >= 0).length;
  await refreshFactoryDashboard();
  const allCount = cardCount();                                   // 6 角色卡
  const btnTag = agentsSec().children[0].children[0].tagName;     // 原生 button（键盘可操作）
  const allActive = agentsSec().children[0].children[0].classList.contains("active");
  clickFilter("需要关注");
  const attentionCount = cardCount();                             // 2（卡滞 + 等待审批）
  clickFilter("运行中");
  const runningCount = cardCount();                               // 4
  clickFilter("已完成");
  const doneCount = cardCount();                                  // 1（reported ∈ settled）
  clickFilter("需要关注");
  // 模拟自动刷新（轮询 tick 同一全量重建路径）：筛选与按钮选中态必须保持
  await refreshFactoryDashboard();
  const afterCount = cardCount();
  const btn2 = agentsSec().children[0].children
    .filter((b) => b.textContent === "需要关注")[0];
  const allBtn2 = agentsSec().children[0].children
    .filter((b) => b.textContent === "全部")[0];
  const activePreserved = !!(btn2 && btn2.classList.contains("active"));
  const otherInactive = !!(allBtn2 && !allBtn2.classList.contains("active"));
  // 滚动位置保持：后台刷新（preserve=true）重建后写回 wrap.scrollTop
  const wrap = document.getElementById("wrap");
  wrap.scrollTop = 777;
  await refreshFactoryDashboard(true);
  const scrollKept = wrap.scrollTop === 777;
  const ok = btnTag === "button" && allActive && allCount === 6
    && attentionCount === 2 && runningCount === 4 && doneCount === 1
    && afterCount === 2 && activePreserved && otherInactive && scrollKept;
  process.stdout.write(JSON.stringify({ btnTag, allActive, allCount, attentionCount,
    runningCount, doneCount, afterCount, activePreserved, otherInactive, scrollKept }));
  process.exit(ok ? 0 : 1);
})().catch((e) => { process.stdout.write("DRIVER_FAIL " + String(e) + " " + String(e && e.stack)); process.exit(2); });"""


def test_factory_agent_filter_preserved_across_refresh():
    """#168（DOM 桩 driver）：代理工作台筛选（全部/运行中/需要关注/已完成）——
    原生 button 键盘可操作；筛选结果按 fixture 计数（6/4/2/1）；自动刷新全量
    重建后筛选与按钮选中态保持（state.factoryFilter 不丢）；后台刷新写回滚动
    位置（preserve 路径不打断阅读）。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable; cannot run DOM-stub regression")
    src = Path(__file__).resolve().parents[1].joinpath("web", "app.js").read_text(encoding="utf-8")
    manifest = _vocabulary_manifest("web168filter")
    d = os.path.join(BASE, "dom-fdash-filter")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    with open(os.path.join(d, "driver.js"), "w", encoding="utf-8") as f:
        f.write(_DOM_STUB_JS + "\n" + src + "\n" + _vocab_inject(manifest)
                + "\n" + _FACTORY_FIXTURE_JS + "\n" + _FACTORY_FILTER_DRIVER_JS)
    proc = subprocess.run([node, os.path.join(d, "driver.js")], check=False,
                          capture_output=True, text=True, timeout=30)
    out = (proc.stdout or "").strip()
    assert proc.returncode == 0, f"driver failed rc={proc.returncode} out={out} err={proc.stderr}"
    rep = json.loads(out)
    for k, v in rep.items():
        assert v, "factory filter check failed: " + k + " -> " + out


_FACTORY_FAIL_DRIVER_JS = r"""(async () => {
  await ensureVocabulary();
  let failMode = false;
  globalThis.fetch = async (path) => {
    _fetchCalls.push(String(path));
    const p = String(path);
    if (p.indexOf("/api/factory/dashboard/timeline") === 0) {
      if (failMode) return { ok: false, status: 500, text: async () => "boom" };
      return { ok: true, status: 200, json: async () => FDASH_TL };
    }
    if (p.indexOf("/api/factory/dashboard") === 0) {
      if (failMode) return { ok: false, status: 500, text: async () => "boom" };
      return { ok: true, status: 200, json: async () => FDASH_SNAP };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };
  const box = document.getElementById("factory-dashboard");
  const text = () => _fdashAllText(box);
  // 首次加载即失败：横幅如实提示，无旧数据可留，且无 undefined/NaN
  failMode = true;
  await refreshFactoryDashboard();
  const firstFail = text().indexOf("刷新失败") >= 0
    && text().indexOf("首次加载即失败") >= 0
    && text().indexOf("undefined") < 0 && text().indexOf("NaN") < 0;
  // 恢复成功 → 横幅消失、数据上板
  failMode = false;
  await refreshFactoryDashboard();
  const okAfterRecover = text().indexOf("开发任务甲") >= 0
    && text().indexOf("刷新失败") < 0;
  // 再次失败：保留旧数据 + 「最后成功时间」；时间线旧事件不清空（先取后清）
  failMode = true;
  await refreshFactoryDashboard();
  const t = text();
  const tlText = fdash.tlHead ? _fdashAllText(fdash.tlHead) : "";
  const kept = t.indexOf("开发任务甲") >= 0
    && t.indexOf("刷新失败") >= 0
    && t.indexOf("最后成功时间") >= 0
    && t.indexOf("首次加载即失败") < 0
    && tlText.indexOf("创建任务") >= 0
    && t.indexOf("undefined") < 0 && t.indexOf("NaN") < 0;
  const ok = firstFail && okAfterRecover && kept;
  process.stdout.write(JSON.stringify({ firstFail, okAfterRecover, kept }));
  process.exit(ok ? 0 : 1);
})().catch((e) => { process.stdout.write("DRIVER_FAIL " + String(e) + " " + String(e && e.stack)); process.exit(2); });"""


def test_factory_refresh_failure_keeps_old_data():
    """#168（DOM 桩 driver）：刷新失败纪律——首次加载失败横幅如实（无成功时间
    不说谎）；恢复成功后再失败：旧数据保留在面板 + 「刷新失败，最后成功时间」
    横幅；时间线加载失败不清空旧事件（先取后清）；失败态无 undefined/NaN。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable; cannot run DOM-stub regression")
    src = Path(__file__).resolve().parents[1].joinpath("web", "app.js").read_text(encoding="utf-8")
    manifest = _vocabulary_manifest("web168fail")
    d = os.path.join(BASE, "dom-fdash-fail")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    with open(os.path.join(d, "driver.js"), "w", encoding="utf-8") as f:
        f.write(_DOM_STUB_JS + "\n" + src + "\n" + _vocab_inject(manifest)
                + "\n" + _FACTORY_FIXTURE_JS + "\n" + _FACTORY_FAIL_DRIVER_JS)
    proc = subprocess.run([node, os.path.join(d, "driver.js")], check=False,
                          capture_output=True, text=True, timeout=30)
    out = (proc.stdout or "").strip()
    assert proc.returncode == 0, f"driver failed rc={proc.returncode} out={out} err={proc.stderr}"
    rep = json.loads(out)
    for k, v in rep.items():
        assert v, "factory failure-retention check failed: " + k + " -> " + out


_FACTORY_RACE_DRIVER_JS = r"""(async () => {
  await ensureVocabulary();
  const pending = [];
  globalThis.fetch = async (path) => {
    _fetchCalls.push(String(path));
    const p = String(path);
    if (p.indexOf("/api/factory/dashboard/timeline") === 0) {
      return { ok: true, status: 200, json: async () => ({ events: [], next_cursor: null }) };
    }
    if (p.indexOf("/api/factory/dashboard") === 0) {
      return new Promise((res) => pending.push(res));
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };
  const mk = (repo) => Object.assign({}, FDASH_SNAP, {
    issues: [Object.assign({}, FDASH_SNAP.issues[0], { repo_id: repo })],
  });
  const p1 = refreshFactoryDashboard();   // seq=1：旧响应，后到
  const p2 = refreshFactoryDashboard();   // seq=2：新响应，先到
  pending[1]({ ok: true, status: 200, json: async () => mk("owner/fresh") });
  await p2;
  pending[0]({ ok: true, status: 200, json: async () => mk("owner/stale") });
  await p1;
  const box = document.getElementById("factory-dashboard");
  const t = _fdashAllText(box);
  const fresh = t.indexOf("owner/fresh") >= 0;
  const noStale = t.indexOf("owner/stale") < 0;
  const ok = fresh && noStale;
  process.stdout.write(JSON.stringify({ fresh, noStale }));
  process.exit(ok ? 0 : 1);
})().catch((e) => { process.stdout.write("DRIVER_FAIL " + String(e) + " " + String(e && e.stack)); process.exit(2); });"""


def test_factory_dashboard_discards_stale_response():
    """#168（DOM 桩 driver）：竞态守卫——两次刷新并发、旧响应后到时按序号丢弃，
    面板保持新快照数据（旧数据不得盖新）；时间线同理不踩新重建的容器。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable; cannot run DOM-stub regression")
    src = Path(__file__).resolve().parents[1].joinpath("web", "app.js").read_text(encoding="utf-8")
    manifest = _vocabulary_manifest("web168race")
    d = os.path.join(BASE, "dom-fdash-race")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    with open(os.path.join(d, "driver.js"), "w", encoding="utf-8") as f:
        f.write(_DOM_STUB_JS + "\n" + src + "\n" + _vocab_inject(manifest)
                + "\n" + _FACTORY_FIXTURE_JS + "\n" + _FACTORY_RACE_DRIVER_JS)
    proc = subprocess.run([node, os.path.join(d, "driver.js")], check=False,
                          capture_output=True, text=True, timeout=30)
    out = (proc.stdout or "").strip()
    assert proc.returncode == 0, f"driver failed rc={proc.returncode} out={out} err={proc.stderr}"
    rep = json.loads(out)
    assert rep["fresh"], "newer snapshot must win the render: " + out
    assert rep["noStale"], "stale late response must be discarded: " + out


_FACTORY_POLL_DRIVER_JS = r"""(async () => {
  await ensureVocabulary();
  globalThis.fetch = async (path) => {
    _fetchCalls.push(String(path));
    const p = String(path);
    if (p.indexOf("/api/factory/dashboard") === 0) {
      return { ok: true, status: 200, json: async () => FDASH_SNAP };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };
  const count = (from) => _fetchCalls.slice(from)
    .filter((p) => p.indexOf("/api/factory/dashboard") === 0).length;
  state.panel = "factory";
  let before = _fetchCalls.length;
  pollTick();
  await new Promise((r) => setTimeout(r, 80));
  const onFactory = count(before);
  state.panel = "chat";
  before = _fetchCalls.length;
  pollTick();
  await new Promise((r) => setTimeout(r, 80));
  const offFactory = count(before);
  const ok = onFactory >= 1 && offFactory === 0;
  process.stdout.write(JSON.stringify({ onFactory, offFactory }));
  process.exit(ok ? 0 : 1);
})().catch((e) => { process.stdout.write("DRIVER_FAIL " + String(e) + " " + String(e && e.stack)); process.exit(2); });"""


def test_factory_polling_tick_refreshes_only_on_factory_panel():
    """#168（DOM 桩 driver）：自动刷新选型=10s 轮询（pollTick）——停留在工厂页
    随 tick 拉取监控台快照；切走后面板不再产生工厂请求（无空转高频请求）。
    SSE 为任务域事件、无工厂事件类型，轮询零后端改动，故不选 SSE。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable; cannot run DOM-stub regression")
    src = Path(__file__).resolve().parents[1].joinpath("web", "app.js").read_text(encoding="utf-8")
    manifest = _vocabulary_manifest("web168poll")
    d = os.path.join(BASE, "dom-fdash-poll")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    with open(os.path.join(d, "driver.js"), "w", encoding="utf-8") as f:
        f.write(_DOM_STUB_JS + "\n" + src + "\n" + _vocab_inject(manifest)
                + "\n" + _FACTORY_FIXTURE_JS + "\n" + _FACTORY_POLL_DRIVER_JS)
    proc = subprocess.run([node, os.path.join(d, "driver.js")], check=False,
                          capture_output=True, text=True, timeout=30)
    out = (proc.stdout or "").strip()
    assert proc.returncode == 0, f"driver failed rc={proc.returncode} out={out} err={proc.stderr}"
    rep = json.loads(out)
    assert rep["onFactory"] >= 1, "poll tick on factory panel must refresh dashboard: " + out
    assert rep["offFactory"] == 0, "poll tick off factory panel must not request dashboard: " + out


# issue 详情展开保持：fdash.openIssues + detailCache——自动刷新全量重建后，
# 已展开详情把缓存节点挂回新卡片，且不重新 fetch 详情接口。
_FACTORY_DETAIL_DRIVER_JS = r"""(async () => {
  await ensureVocabulary();
  const DETAIL = {
    issue: { upstreams: [], retry_count: 0, pr_number: null,
             waiting_view: null, recovery: null },
    events: [],
  };
  globalThis.fetch = async (path) => {
    _fetchCalls.push(String(path));
    const p = String(path);
    if (p.indexOf("/api/factory/dashboard/issues/") === 0) {
      return { ok: true, status: 200, json: async () => DETAIL };
    }
    if (p.indexOf("/api/factory/dashboard/timeline") === 0) {
      return { ok: true, status: 200, json: async () => ({ events: [], next_cursor: null }) };
    }
    if (p.indexOf("/api/factory/dashboard") === 0) {
      return { ok: true, status: 200, json: async () => FDASH_SNAP };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };
  const box = document.getElementById("factory-dashboard");
  await refreshFactoryDashboard();
  const issSec = box.children.filter((x) => x.id === "fdash-issues")[0];
  const card = issSec.children[0];                       // iss-dev（列表首项）
  fdashToggleIssue("iss-dev", card);                     // 展开详情
  await new Promise((r) => setTimeout(r, 30));           // 等详情 fetch 落地
  const panel = document.getElementById("fdash-detail-iss-dev");
  const opened = !!(panel && card.children.indexOf(panel) >= 0)
    && _fdashAllText(panel).indexOf("上游依赖") >= 0;
  const detailFetches = _fetchCalls
    .filter((p) => p.indexOf("/api/factory/dashboard/issues/") === 0).length;
  // 自动刷新全量重建：展开状态保持（缓存节点挂回新卡片），不重打详情接口
  await refreshFactoryDashboard();
  const issSec2 = box.children.filter((x) => x.id === "fdash-issues")[0];
  const card2 = issSec2.children[0];
  const panel2 = document.getElementById("fdash-detail-iss-dev");
  const restored = !!(panel2 && card2.children.indexOf(panel2) >= 0
    && panel2.style.display !== "none");
  const noRefetch = _fetchCalls
    .filter((p) => p.indexOf("/api/factory/dashboard/issues/") === 0).length
    === detailFetches;
  // 收起后：刷新不再恢复展开（openIssues 已移除该项）
  fdashToggleIssue("iss-dev", card2);                     // 收起
  await refreshFactoryDashboard();
  const issSec3 = box.children.filter((x) => x.id === "fdash-issues")[0];
  const card3 = issSec3.children[0];
  const collapseOk = card3.children.indexOf(panel2) < 0
    && !fdash.openIssues.has("iss-dev");
  const ok = opened && restored && noRefetch && collapseOk;
  process.stdout.write(JSON.stringify({ opened, restored, noRefetch, collapseOk }));
  process.exit(ok ? 0 : 1);
})().catch((e) => { process.stdout.write("DRIVER_FAIL " + String(e) + " " + String(e && e.stack)); process.exit(2); });"""


def test_factory_issue_detail_expansion_survives_refresh():
    """#168（DOM 桩 driver）：issue 详情展开状态在自动刷新全量重建后保持——
    fdash.openIssues 记录展开项，缓存节点直接挂回新卡片（不重打详情接口）；
    收起后不再随刷新恢复。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable; cannot run DOM-stub regression")
    src = Path(__file__).resolve().parents[1].joinpath("web", "app.js").read_text(encoding="utf-8")
    manifest = _vocabulary_manifest("web168detail")
    d = os.path.join(BASE, "dom-fdash-detail")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    with open(os.path.join(d, "driver.js"), "w", encoding="utf-8") as f:
        f.write(_DOM_STUB_JS + "\n" + src + "\n" + _vocab_inject(manifest)
                + "\n" + _FACTORY_FIXTURE_JS + "\n" + _FACTORY_DETAIL_DRIVER_JS)
    proc = subprocess.run([node, os.path.join(d, "driver.js")], check=False,
                          capture_output=True, text=True, timeout=30)
    out = (proc.stdout or "").strip()
    assert proc.returncode == 0, f"driver failed rc={proc.returncode} out={out} err={proc.stderr}"
    rep = json.loads(out)
    for k, v in rep.items():
        assert v, "issue detail expansion check failed: " + k + " -> " + out


# ---------- #168 验证修复：title 属性引号逃逸（esc 纯字符串转义）+ 过期失败不挂横幅 ----------
# 恶意值注入 agent_id / issue_title / 分支 / 路径：渲染后不得产生属性逃逸
# （onmouseover=" / " onload 等事件属性形态不出现），title 值以转义形态完整保留；
# 同时锁定 issue_number=null（「无关联 Issue」）与 issue_title=null（仅编号）两条路径。
_FACTORY_ESC_DRIVER_JS = r"""(async () => {
  await ensureVocabulary();
  const EVIL_ID = 'x" onmouseover="alert(1)';
  const EVIL_TITLE = '标题" onload="x';
  const EVIL_BRANCH = 'feature/x" onmouseover="alert(1)';
  const EVIL_WT_BRANCH = 'feature/wt" onload="x';
  const EVIL_PATH = 'D:\\ws\\" onmouseover="x';
  const snap = Object.assign({}, FDASH_SNAP, {
    agents: [
      { issue_id: "iss-dev", state: "DEVELOPING", state_label: "开发中", active: true,
        roles: [
          { role: "dev", task_id: "t1", status: "running", status_label: "运行中",
            agent_id: EVIL_ID, stalled: false, issue_number: 101,
            issue_title: EVIL_TITLE, source: "factory",
            started_at: null, updated_at: null, elapsed_seconds: null,
            last_activity_at: null, attention: false, attention_reason: null,
            current_action: null, last_heartbeat_at: null },
          { role: "dev", task_id: "t2", status: "running", status_label: "运行中",
            agent_id: "codex:plain-2", stalled: false, issue_number: null,
            issue_title: null, source: "factory",
            started_at: null, updated_at: null, elapsed_seconds: null,
            last_activity_at: null, attention: false, attention_reason: null,
            current_action: null, last_heartbeat_at: null },
          { role: "dev", task_id: "t3", status: "running", status_label: "运行中",
            agent_id: "codex:plain-3", stalled: false, issue_number: 202,
            issue_title: null, source: "factory",
            started_at: null, updated_at: null, elapsed_seconds: null,
            last_activity_at: null, attention: false, attention_reason: null,
            current_action: null, last_heartbeat_at: null },
        ] },
    ],
    issues: [Object.assign({}, FDASH_SNAP.issues[0], {
      dev_task: Object.assign({}, FDASH_SNAP.issues[0].dev_task, { branch: EVIL_BRANCH }),
    })],
    worktrees: [Object.assign({}, FDASH_SNAP.worktrees[0], {
      branch: EVIL_WT_BRANCH, path: EVIL_PATH,
    })],
  });
  globalThis.fetch = async (path) => {
    _fetchCalls.push(String(path));
    const p = String(path);
    if (p.indexOf("/api/factory/dashboard/timeline") === 0) {
      return { ok: true, status: 200, json: async () => ({ events: [], next_cursor: null }) };
    }
    if (p.indexOf("/api/factory/dashboard") === 0) {
      return { ok: true, status: 200, json: async () => snap };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };
  const box = document.getElementById("factory-dashboard");
  await refreshFactoryDashboard();
  // 收集全部 innerHTML（app.js 侧已 esc 的形态）——属性逃逸检查只针对它
  const allHtml = [];
  const walk = (el) => {
    if (el._html) allHtml.push(el._html);
    (el.children || []).forEach(walk);
  };
  walk(box);
  const joined = allHtml.join("\n");
  // 注入形态不得出现：事件属性需要未转义的引号成对；转义后是 &quot;，形态被破坏
  const noEscape = joined.indexOf('onmouseover="') < 0
    && joined.indexOf('" onmouseover') < 0
    && joined.indexOf('onload="') < 0
    && joined.indexOf('" onload') < 0;
  // title 值完整保留为原文（转义形态）：agent_id / issue_title / 分支 / worktree 分支与路径
  const titleKept = joined.indexOf('title="x&quot; onmouseover=&quot;alert(1)"') >= 0
    && joined.indexOf('title="标题&quot; onload=&quot;x"') >= 0
    && joined.indexOf('title="feature/x&quot; onmouseover=&quot;alert(1)"') >= 0
    && joined.indexOf('title="feature/wt&quot; onload=&quot;x"') >= 0
    && joined.indexOf('title="D:\\ws\\&quot; onmouseover=&quot;x"') >= 0;
  const text = _fdashAllText(box);
  // NOTES-4：issue_number=null → 「无关联 Issue」；issue_title=null → 仅编号不崩
  const noIssueCopy = text.indexOf("无关联 Issue") >= 0;
  const numberOnlyCopy = text.indexOf("#202") >= 0;
  const clean = text.indexOf("undefined") < 0 && text.indexOf("NaN") < 0;
  const ok = noEscape && titleKept && noIssueCopy && numberOnlyCopy && clean;
  process.stdout.write(JSON.stringify({ noEscape, titleKept, noIssueCopy, numberOnlyCopy, clean }));
  process.exit(ok ? 0 : 1);
})().catch((e) => { process.stdout.write("DRIVER_FAIL " + String(e) + " " + String(e && e.stack)); process.exit(2); });"""


def test_factory_dashboard_escapes_quotes_in_attributes():
    """#168 验证修复（DOM 桩 driver）：esc() 纯字符串转义引号（" 与 '）后，
    动态值进 title 属性不再可被引号逃逸——恶意 agent_id / issue_title / 分支 /
    路径渲染后无事件属性形态（onmouseover=" / " onload 等），title 值以转义形态
    完整保留；同时锁定 issue_number=null（「无关联 Issue」）与 issue_title=null
    （仅编号）两条渲染路径；全程无 undefined/NaN。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable; cannot run DOM-stub regression")
    src = Path(__file__).resolve().parents[1].joinpath("web", "app.js").read_text(encoding="utf-8")
    manifest = _vocabulary_manifest("web168esc")
    d = os.path.join(BASE, "dom-fdash-esc")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    with open(os.path.join(d, "driver.js"), "w", encoding="utf-8") as f:
        f.write(_DOM_STUB_JS + "\n" + src + "\n" + _vocab_inject(manifest)
                + "\n" + _FACTORY_FIXTURE_JS + "\n" + _FACTORY_ESC_DRIVER_JS)
    proc = subprocess.run([node, os.path.join(d, "driver.js")], check=False,
                          capture_output=True, text=True, timeout=30)
    out = (proc.stdout or "").strip()
    assert proc.returncode == 0, f"driver failed rc={proc.returncode} out={out} err={proc.stderr}"
    rep = json.loads(out)
    for k, v in rep.items():
        assert v, "quote-escape check failed: " + k + " -> " + out


_FACTORY_STALE_FAIL_DRIVER_JS = r"""(async () => {
  await ensureVocabulary();
  const pending = [];
  globalThis.fetch = async (path) => {
    _fetchCalls.push(String(path));
    const p = String(path);
    if (p.indexOf("/api/factory/dashboard/timeline") === 0) {
      return { ok: true, status: 200, json: async () => ({ events: [], next_cursor: null }) };
    }
    if (p.indexOf("/api/factory/dashboard") === 0) {
      return new Promise((res) => pending.push(res));
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };
  const box = document.getElementById("factory-dashboard");
  const text = () => _fdashAllText(box);
  // 阶段一：旧请求（seq=1）后失败，新请求（seq=2）先成功——旧失败不得挂横幅
  const p1 = refreshFactoryDashboard();
  const p2 = refreshFactoryDashboard();
  pending[1]({ ok: true, status: 200, json: async () => FDASH_SNAP });
  await p2;
  pending[0]({ ok: false, status: 500, text: async () => "boom" });
  await p1;
  const t = text();
  const dataKept = t.indexOf("开发任务甲") >= 0;
  const staleNoBanner = t.indexOf("刷新失败") < 0 && t.indexOf("首次加载即失败") < 0;
  // 阶段二：最新请求（seq=3）真失败——横幅必须出现（守卫不得误伤正常失败提示）
  const p3 = refreshFactoryDashboard();
  pending[2]({ ok: false, status: 500, text: async () => "boom" });
  await p3;
  const t2 = text();
  const latestBanner = t2.indexOf("刷新失败") >= 0 && t2.indexOf("最后成功时间") >= 0;
  const clean = t2.indexOf("undefined") < 0 && t2.indexOf("NaN") < 0;
  const ok = dataKept && staleNoBanner && latestBanner && clean;
  process.stdout.write(JSON.stringify({ dataKept, staleNoBanner, latestBanner, clean }));
  process.exit(ok ? 0 : 1);
})().catch((e) => { process.stdout.write("DRIVER_FAIL " + String(e) + " " + String(e && e.stack)); process.exit(2); });"""


def test_factory_stale_failure_does_not_banner():
    """#168 验证修复（DOM 桩 driver）：刷新失败横幅的序号守卫——旧请求在新请求
    成功之后才失败时，不在新数据上挂「刷新失败」横幅（失败事实由最新一次请求的
    结局决定）；最新请求真失败时横幅必须正常出现（守卫不误伤），旧数据保留。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable; cannot run DOM-stub regression")
    src = Path(__file__).resolve().parents[1].joinpath("web", "app.js").read_text(encoding="utf-8")
    manifest = _vocabulary_manifest("web168stalefail")
    d = os.path.join(BASE, "dom-fdash-stalefail")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    with open(os.path.join(d, "driver.js"), "w", encoding="utf-8") as f:
        f.write(_DOM_STUB_JS + "\n" + src + "\n" + _vocab_inject(manifest)
                + "\n" + _FACTORY_FIXTURE_JS + "\n" + _FACTORY_STALE_FAIL_DRIVER_JS)
    proc = subprocess.run([node, os.path.join(d, "driver.js")], check=False,
                          capture_output=True, text=True, timeout=30)
    out = (proc.stdout or "").strip()
    assert proc.returncode == 0, f"driver failed rc={proc.returncode} out={out} err={proc.stderr}"
    rep = json.loads(out)
    for k, v in rep.items():
        assert v, "stale-failure banner check failed: " + k + " -> " + out


# ---------- #169 验证修复：no_heartbeat 前端词条 + 「卡滞」补充行语义分裂 ----------
# fixture 在 #168 基础快照上追加一组两角色：no_heartbeat（stalled=true 回退判定）
# 与 waiting_approval+stalled（补充行唯一合法保留组合）；基础快照的真 stalled 卡
# 作第二对照（关注行「卡滞」、无补充行——原排除条件不变）。
_FACTORY_NOHEARTBEAT_DRIVER_JS = r"""(async () => {
  await ensureVocabulary();
  const SNAP2 = Object.assign({}, FDASH_SNAP, {
    agents: FDASH_SNAP.agents.concat([{
      issue_id: "iss-nh", state: "DEVELOPING", state_label: "开发中", active: true,
      roles: [
        { role: "dev", task_id: "task-nh", status: "running", status_label: "运行中",
          agent_id: "codex:nh-1", stalled: true, issue_number: 106,
          issue_title: "无心跳任务戊", source: "factory",
          started_at: "2026-12-30T05:00:00+00:00",
          updated_at: "2026-12-30T05:10:00+00:00", elapsed_seconds: 10800,
          last_activity_at: "2026-12-30T05:10:00+00:00",
          attention: true, attention_reason: "no_heartbeat",
          current_action: null, last_heartbeat_at: null },
        { role: "reviewer", task_id: "task-wa", status: "waiting-approval",
          status_label: "等待审批", agent_id: "codex:wa-1", approval_pending: true,
          stalled: true, issue_number: 106, issue_title: "无心跳任务戊",
          source: "factory", started_at: "2026-12-30T05:00:00+00:00",
          updated_at: "2026-12-30T05:10:00+00:00", elapsed_seconds: 10800,
          last_activity_at: "2026-12-30T05:10:00+00:00",
          attention: true, attention_reason: "waiting_approval",
          current_action: null, last_heartbeat_at: null },
      ] }]),
  });
  globalThis.fetch = async (path) => {
    _fetchCalls.push(String(path));
    const p = String(path);
    if (p.indexOf("/api/factory/dashboard/timeline") === 0) {
      return { ok: true, status: 200, json: async () => ({ events: [], next_cursor: null }) };
    }
    if (p.indexOf("/api/factory/dashboard") === 0) {
      return { ok: true, status: 200, json: async () => SNAP2 };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };
  await refreshFactoryDashboard();
  const box = document.getElementById("factory-dashboard");
  const ag = box.children.filter((x) => x.id === "fdash-agents")[0];
  const cards = ag ? ag.children[1] : null;
  const cardBy = (aid) => (cards ? cards.children.filter((c) =>
    String(c.innerHTML || "").indexOf(aid) >= 0)[0] : null);
  // no_heartbeat 卡：中文词条（非原词、非「未知」fallback）+ 与时间行「心跳 无」一致
  // + 不渲染「卡滞：超过阈值无活动」补充行（B-3 选择：抑制——关注行已完整表达，
  //   且「卡滞」一词自 #169 起专属停跳语义，双行既重叠又自相矛盾）
  const nh = cardBy("codex:nh-1");
  const nhHtml = nh ? String(nh.innerHTML || "") : "";
  const nhLabel = nhHtml.indexOf("关注：无心跳") >= 0;
  const nhNoRaw = nhHtml.indexOf("no_heartbeat") < 0;
  const nhNoDup = nhHtml.indexOf("卡滞：超过阈值无活动") < 0;
  const nhHbNone = nhHtml.indexOf("心跳 无") >= 0;
  // 对照 1：真停跳（reason=stalled）——关注行「卡滞」、无补充行（原排除条件不变）
  const st = cardBy("codex:stall-1");
  const stHtml = st ? String(st.innerHTML || "") : "";
  const stLabel = stHtml.indexOf("关注：卡滞") >= 0
    && stHtml.indexOf("卡滞：超过阈值无活动") < 0;
  // 对照 2：waiting-approval + stalled=true（补充行唯一合法保留组合）——双行并存
  const wa = cardBy("codex:wa-1");
  const waHtml = wa ? String(wa.innerHTML || "") : "";
  const waTwoLines = waHtml.indexOf("关注：等待审批") >= 0
    && waHtml.indexOf("卡滞：超过阈值无活动") >= 0;
  const allText = _fdashAllText(box);
  const clean = allText.indexOf("undefined") < 0 && allText.indexOf("NaN") < 0;
  const ok = nhLabel && nhNoRaw && nhNoDup && nhHbNone && stLabel && waTwoLines
    && clean;
  process.stdout.write(JSON.stringify({ nhLabel, nhNoRaw, nhNoDup, nhHbNone,
    stLabel, waTwoLines, clean }));
  process.exit(ok ? 0 : 1);
})().catch((e) => { process.stdout.write("DRIVER_FAIL " + String(e) + " " + String(e && e.stack)); process.exit(2); });"""


def test_factory_no_heartbeat_renders_label_without_duplicate_stall_line():
    """#169 验证修复（DOM 桩 driver）：attention_reason=no_heartbeat 的角色卡渲染
    中文词条「关注：无心跳」（非原枚举词、非「未知」fallback），与时间行「心跳 无」
    一致；且不渲染「卡滞：超过阈值无活动」补充行（B-3 选择：抑制——关注行已完整
    表达，「卡滞」一词自 #169 起专属停跳语义）。对照：真 stalled 卡仍显示
    「关注：卡滞」无补充行；waiting-approval+stalled 组合双行并存（补充行不失效）。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable; cannot run DOM-stub regression")
    src = Path(__file__).resolve().parents[1].joinpath("web", "app.js").read_text(encoding="utf-8")
    manifest = _vocabulary_manifest("web169nh")
    d = os.path.join(BASE, "dom-fdash-noheartbeat")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    with open(os.path.join(d, "driver.js"), "w", encoding="utf-8") as f:
        f.write(_DOM_STUB_JS + "\n" + src + "\n" + _vocab_inject(manifest)
                + "\n" + _FACTORY_FIXTURE_JS + "\n" + _FACTORY_NOHEARTBEAT_DRIVER_JS)
    proc = subprocess.run([node, os.path.join(d, "driver.js")], check=False,
                          capture_output=True, text=True, timeout=30)
    out = (proc.stdout or "").strip()
    assert proc.returncode == 0, f"driver failed rc={proc.returncode} out={out} err={proc.stderr}"
    rep = json.loads(out)
    for k, v in rep.items():
        assert v, "no_heartbeat render check failed: " + k + " -> " + out
