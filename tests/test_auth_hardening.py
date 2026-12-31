"""#175 认证加固验收：?token= 查询参数回退仅限 SSE 路由 + 空 token 启动 fail-closed。

覆盖 Issue #175 验收标准（逐条对照）：
1. 非 SSE 接口（/api/tasks、外部代理上报）只带 ?token= 查询参数、无
   Authorization 头 → 401 且零副作用（此前共享 _auth 的回退让 token 可进
   URL/访问日志，且实测可放行落库）；
2. Authorization 头全接口照常（回归，鉴权语义不变）；
3. SSE 路由 /api/events 保留 ?token= 回退（浏览器 EventSource 设不了
   请求头）：正确 token 开流 200、错误 token 401、Authorization 头同容；
4. LD_API_TOKEN 空串/纯空白 → create_app 拒绝启动（RuntimeError），
   不再静默放行无凭证请求（专测钉住）。

纪律：SSE 无限流断言走真 uvicorn 子进程 + httpx 真网络流（TestClient
portal 死锁无限流，同票 07 纪律）；临时目录 os.makedirs 自建
（tests/tmp_workspace/，WinError 5 中毒禁用 tmp_path/tempfile.mkdtemp）；
token 一律测试占位值，不进文档/证据。
"""
from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from tests.fakes import FakeEngine
from tests.test_api_skeleton import _headers, _settings
from tests.test_web_ui import _start_uvicorn, _wait_http

#: 本文件 SSE 专测端口（避开 tests/test_web_ui.py 的 SSE_PORT=18766）
AUTH_SSE_PORT = 18767
REPORT_URL = "/api/factory/external-agents/report"


def _settings_token(name: str, token: str):
    """_settings 同款但 ld_api_token 可指定（#175 空 token fail-closed 专测需要；
    test_api_skeleton._settings 硬编码 test-token，**kw 传入会撞名）。"""
    s = _settings(name)
    s.ld_api_token = token
    return s


# ---------- 1. ?token= 回退仅限 SSE：非 SSE 接口只带查询参数 → 401 ----------

def test_non_sse_endpoints_reject_query_token() -> None:
    """#175 弱点 1：非 SSE 接口只带 ?token=（无 Authorization 头）→ 401 且零副作用。

    牙齿：旧实现（共享回退）下这些请求会 201/200 放行并落库；新实现必须
    全部 401，且任务台账与监控台外部行零写入。"""
    settings = _settings("auth175q")
    with TestClient(create_app(settings, {"fake": FakeEngine()})) as c:
        # 非 SSE 写接口：POST /api/tasks 只带 ?token= → 401
        r = c.post("/api/tasks?token=test-token",
                   json={"instruction": "x", "engine": "fake"})
        assert r.status_code == 401, r.text
        # 非 SSE 读接口：GET /api/tasks 同拒
        assert c.get("/api/tasks?token=test-token").status_code == 401
        # #170 上报接口同拒（其文档口径：token 只放 Authorization 头）
        r = c.post(REPORT_URL + "?token=test-token",
                   json={"session_id": "s1", "source": "opencode", "status": "running"})
        assert r.status_code == 401, r.text
        # 拒绝后零副作用：任务列表空 + 监控台无外部行
        assert c.get("/api/tasks", headers=_headers()).json() == []
        snap = c.get("/api/factory/dashboard", headers=_headers()).json()
        assert [a for a in snap["agents"] if a["issue_id"] is None] == []


# ---------- 2. Authorization 头全接口照常（回归） ----------

def test_bearer_header_auth_still_works() -> None:
    """#175 回归：Authorization 头在任务/上报接口照常放行（鉴权语义不变）。"""
    settings = _settings("auth175h")
    with TestClient(create_app(settings, {"fake": FakeEngine()})) as c:
        r = c.post("/api/tasks", json={"instruction": "x", "engine": "fake"},
                   headers=_headers())
        assert r.status_code == 201, r.text
        tid = r.json()["task_id"]
        assert c.get(f"/api/tasks/{tid}", headers=_headers()).status_code == 200
        r = c.post(REPORT_URL,
                   json={"session_id": "s1", "source": "opencode", "status": "running"},
                   headers=_headers())
        assert r.status_code == 200, r.text


# ---------- 3. SSE 路由保留 ?token= 回退（真 uvicorn 回环） ----------

def test_sse_endpoint_keeps_query_token_fallback() -> None:
    """#175 弱点 1 边界：SSE 路由 /api/events 保留 ?token= 回退。

    正确 token 开流 200 且首帧为 retry 指令；错误 token 401（鉴权在开流
    前即拒，无流可死锁）；Authorization 头同样可用（头优先于查询参数）。
    牙齿：若把回退从 SSE 路由一并移除（过度收紧），开流断言转红。"""
    settings = _settings("auth175sse")
    proc = _start_uvicorn(settings, AUTH_SSE_PORT)
    try:
        _wait_http(AUTH_SSE_PORT)
        with httpx.Client(base_url=f"http://127.0.0.1:{AUTH_SSE_PORT}", timeout=10) as hc:
            # EventSource 同款调用：?token= 查询参数开流
            with hc.stream("GET", "/api/events?token=test-token") as resp:
                assert resp.status_code == 200
                assert next(resp.iter_lines()).startswith("retry:")
            # 错误 token：401（鉴权失败在开流前，无流可死锁）
            assert hc.get("/api/events?token=wrong-token").status_code == 401
            # Authorization 头同容（头优先）
            with hc.stream("GET", "/api/events", headers=_headers()) as resp:
                assert resp.status_code == 200
                assert next(resp.iter_lines()).startswith("retry:")
    finally:
        proc.terminate()
        proc.wait(timeout=10)


# ---------- 4. 空 token 启动 fail-closed（专测） ----------

def test_empty_or_blank_api_token_refuses_startup() -> None:
    """#175 弱点 2：LD_API_TOKEN 空串/纯空白 → create_app 拒绝启动（RuntimeError）。

    此前空 token 让共享 _auth 静默放行所有无凭证请求（#170 审查实测
    200 + 落库）；现在配置错误在启动期即炸，不留半开的应用。
    牙齿：若移除校验（或改为静默放行），pytest.raises 转红。"""
    for bad in ("", "   ", "\t "):
        settings = _settings_token("auth175_empty", bad)
        with pytest.raises(RuntimeError, match="LD_API_TOKEN"):
            create_app(settings)


def test_nonempty_token_starts_normally() -> None:
    """对照组：非空 token（即使与缺省值不同）正常启动、Bearer 头照常放行——
    钉住 fail-closed 校验不误伤正常配置。"""
    settings = _settings_token("auth175_ok", "custom-token")
    with TestClient(create_app(settings, {"fake": FakeEngine()})) as c:
        assert c.get("/api/tasks",
                     headers={"Authorization": "Bearer custom-token"}).status_code == 200
