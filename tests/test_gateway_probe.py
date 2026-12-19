"""票 15：mimo2codex 网关探测组件测试（自包含，不依赖调度器/store 接线）。

覆盖 在线 / 宕机 / 恢复 / 钩子禁用 四条路径 + fail-closed 初始态、
TTL 与强制重探、HTTP 状态码记录、连接级失败脱敏、宕机自启钩子
每宕机窗口仅触发一次的语义。
"""
from __future__ import annotations

import http.server
import json
import os
import sys
import threading
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from app.factory.gateway_probe import UNREACHABLE_DETAIL, GatewayProbe


def _make_handler(initial_up: bool) -> type[http.server.BaseHTTPRequestHandler]:
    """GET 探测端点 handler：up=200（{"data": []}），down=503。"""
    class Handler(http.server.BaseHTTPRequestHandler):
        up = initial_up
        hits = 0

        def do_GET(self) -> None:
            type(self).hits += 1
            if type(self).up:
                body = json.dumps({"data": []}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(503)
                self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    return Handler


@pytest.fixture
def up_server():
    handler = _make_handler(True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, handler
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


@pytest.fixture
def dead_port() -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(True))
    port = server.server_address[1]
    server.server_close()
    return port


@pytest.fixture
def probe_dir():
    base = Path(__file__).resolve().parent / "tmp_workspace" / "gateway_probe"
    os.makedirs(base, exist_ok=True)
    d = base / uuid.uuid4().hex[:8]
    os.makedirs(d, exist_ok=True)
    return d


class TestProbePaths:
    """在线 / 宕机 / 恢复 / 钩子禁用 四路径 + fail-closed 与 TTL 语义。"""

    async def test_initial_state_fail_closed(self):
        p = GatewayProbe(probe_url="http://127.0.0.1:9")
        assert p.state == {"up": False, "detail": "未探测", "checked_at": None}
        assert p.hook_enabled is False

    async def test_check_ttl_and_refresh(self, up_server):
        server, handler = up_server
        p = GatewayProbe(probe_url=f"http://127.0.0.1:{server.server_address[1]}/v1/models")
        snap = await p.check()
        assert snap["up"] is True
        assert snap["detail"] == "HTTP 200"
        assert handler.hits == 1
        await p.check()  # TTL 内不重探
        assert handler.hits == 1
        forced = await p.check(max_age_s=0)
        assert forced["up"] is True
        assert handler.hits == 2

    async def test_down_records_http_code(self, up_server):
        server, handler = up_server
        handler.up = False
        p = GatewayProbe(probe_url=f"http://127.0.0.1:{server.server_address[1]}/v1/models")
        snap = await p.probe_once()
        assert snap["up"] is False
        assert snap["detail"] == "HTTP 503"

    async def test_unreachable_detail_redacted(self, dead_port):
        p = GatewayProbe(probe_url=f"http://127.0.0.1:{dead_port}")
        snap = await p.probe_once()
        assert snap["up"] is False
        assert snap["detail"] == UNREACHABLE_DETAIL
        assert str(dead_port) not in snap["detail"]

    async def test_run_cycle_transitions_without_hook(self, up_server):
        server, handler = up_server
        p = GatewayProbe(probe_url=f"http://127.0.0.1:{server.server_address[1]}/v1/models")
        res1 = await p.run_cycle()
        assert res1["up"] is True
        assert res1["prev_up"] is False
        assert res1["hook_fired"] is False
        handler.up = False
        res2 = await p.run_cycle()
        assert res2["up"] is False
        assert res2["prev_up"] is True
        assert res2["hook_fired"] is False
        handler.up = True
        res3 = await p.run_cycle()
        assert res3["up"] is True
        assert res3["prev_up"] is False

    async def test_hook_fires_once_per_down_window(self, up_server, probe_dir):
        server, handler = up_server
        marker = probe_dir / "hook_fired.txt"
        inner = f"open(r'{marker}','w').write('x')"
        cmd = f'{sys.executable} -c "{inner}"'
        p = GatewayProbe(probe_url=f"http://127.0.0.1:{server.server_address[1]}/v1/models",
                         startup_command=cmd, hook_wait_s=15.0)
        assert p.hook_enabled is True
        first = await p.run_cycle()
        assert first["up"] is True
        assert first["hook_fired"] is False
        handler.up = False
        threading.Timer(1.5, lambda: setattr(handler, "up", True)).start()
        second = await p.run_cycle()
        assert second["hook_fired"] is True
        assert second["up"] is True  # 恢复窗口内网关已回来
        assert marker.exists()
        third = await p.run_cycle()
        assert third["hook_fired"] is False  # armed-once，同窗口仅一次

    async def test_hook_armed_once_on_dead_gateway(self, dead_port):
        p = GatewayProbe(probe_url=f"http://127.0.0.1:{dead_port}",
                         startup_command="echo ok", hook_wait_s=0.5)
        first = await p.run_cycle()
        assert first["up"] is False
        assert first["prev_up"] is False
        assert first["hook_fired"] is True  # fire-and-forget，不等恢复
        second = await p.run_cycle()
        assert second["hook_fired"] is False

