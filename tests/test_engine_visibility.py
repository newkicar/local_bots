"""#51 验收：/api/engines 引擎可见性 API（探测缝注入，不依赖宿主机安装状态）。

验收对照：
- 四引擎全可见：installed（探测缝）/ mounted（装配结果）/ cli_path / cli_version；
- 未安装 → installed=false + cli_path/cli_version=null（不报错、不起子进程）；
- jarvis（Python 包型）→ cli_path/cli_version 恒 null；
- codex 版本优先取 lifespan 校验的 cli_metadata；其余 CLI 引擎 best-effort
  --version（fake shim 钉选版本，确定性）；读取失败 → null（绝不阻断、绝不抛）；
- 鉴权同其它 API（401）；显式未挂载引擎 422 + 可用引擎建议行为不变（#47）。

锚点模式沿用 tests/test_engine_registry.py（_settings/_ProbeSpy/_fake_specs，
自建 tests/tmp_workspace，禁 tmp_path；WinError-5 纪律同票 01）。
"""
from __future__ import annotations

import os

from fastapi.testclient import TestClient

from app.adapters.registry import EngineSpec
from app.main import create_app
from tests.fakes import FakeEngine, make_fake_cli
from tests.test_engine_registry import (
    BASE,
    _fake_specs,
    _headers,
    _ProbeSpy,
    _settings,
    _spy_for,
)


def _version_shims(name: str) -> tuple[str, str]:
    """两个钉选版本号的 fake CLI shim（opencode=2.6.7 / cline=1.2.3），确定性断言用。"""
    oc = make_fake_cli(os.path.join(BASE, name, "fake_opencode_cli"), version="2.6.7")
    cl = make_fake_cli(os.path.join(BASE, name, "fake_cline_cli"), version="1.2.3")
    return oc, cl


def _bad_version_cli(name: str) -> str:
    """输出了无版本号且非零退出的 fake CLI（跨平台 shim，同 make_fake_cli 纪律）。"""
    d = os.path.join(BASE, name)
    os.makedirs(d, exist_ok=True)
    if os.name == "nt":
        shim = os.path.join(d, "bad_cli.cmd")
        with open(shim, "w", encoding="utf-8") as f:
            f.write("echo no-version-here\nexit /b 1\n")
        return shim
    shim = os.path.join(d, "bad_cli.sh")
    with open(shim, "w", encoding="utf-8") as f:
        f.write("#!/usr/bin/env python3\nprint('no-version-here')\nraise SystemExit(1)\n")
    os.chmod(shim, 0o755)
    return shim


def _full_specs(opencode_target: str, cline_target: str,
                *, cline_build: bool = True) -> tuple[EngineSpec, ...]:
    """四引擎规格表：全部有 FakeEngine 构造器（mounted 语义确定，不随宿主/#48 变化）。"""
    return (
        EngineSpec("codex", "cli", lambda ctx: ctx.codex_cli, lambda ctx: FakeEngine()),
        EngineSpec("jarvis", "python", lambda ctx: "jarvis", lambda ctx: FakeEngine()),
        EngineSpec("opencode", "cli", lambda ctx: opencode_target, lambda ctx: FakeEngine()),
        EngineSpec("cline", "cli", lambda ctx: cline_target,
                   (lambda ctx: FakeEngine()) if cline_build else None),
    )


def _get(c: TestClient) -> dict[str, dict]:
    r = c.get("/api/engines", headers=_headers())
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"engines"}
    return {e["name"]: e for e in body["engines"]}


def test_engines_api_requires_auth():
    settings = _settings("vis_auth")
    spy = _spy_for(settings, set())
    with TestClient(create_app(settings, engine_registry=spy.registry(_fake_specs()))) as c:
        assert c.get("/api/engines").status_code == 401
        assert c.get("/api/engines", headers=_headers()).status_code == 200


def test_all_four_installed_and_mounted():
    """四引擎全装 + 全有构造器 → installed/mounted 全 true；
    jarvis 无 CLI 信息；codex 用 lifespan 校验结果；opencode/cline 版本 best-effort。"""
    settings = _settings("vis_all4")
    oc, cl = _version_shims("vis_all4")
    spy = _ProbeSpy({settings.ld_codex_cli, "jarvis", oc, cl})
    app = create_app(settings, engine_registry=spy.registry(_full_specs(oc, cl)))
    with TestClient(app) as c:
        by = _get(c)
    assert set(by) == {"codex", "jarvis", "opencode", "cline"}
    for name, e in by.items():
        assert e["installed"] is True, name
        assert e["mounted"] is True, name
    # jarvis：Python 包型 → CLI 信息恒 null
    assert by["jarvis"]["cli_path"] is None and by["jarvis"]["cli_version"] is None
    # codex：lifespan validate_cli 已写 cli_metadata → 解析后路径 + 版本（不再起子进程）
    assert by["codex"]["cli_version"] == "0.178.0"
    assert by["codex"]["cli_path"]
    # opencode / cline：best-effort --version（fake shim 钉选版本）
    assert by["opencode"]["cli_path"] == oc and by["opencode"]["cli_version"] == "2.6.7"
    assert by["cline"]["cli_path"] == cl and by["cline"]["cli_version"] == "1.2.3"


def test_none_installed_all_null_no_raise():
    """全缺席 → 全 installed/mounted false + cli_path/cli_version null（不抛、不探测版本）。"""
    settings = _settings("vis_none")
    spy = _spy_for(settings, set())
    app = create_app(settings, engine_registry=spy.registry(
        _full_specs("opencode", "cline")))
    with TestClient(app) as c:
        by = _get(c)
    assert set(by) == {"codex", "jarvis", "opencode", "cline"}
    for name, e in by.items():
        assert e == {"name": name, "installed": False, "mounted": False,
                     "cli_path": None, "cli_version": None}, name


def test_installed_but_unmounted_visible():
    """装了但无构造器（#47 基线 cline 形态）→ installed=true / mounted=false，CLI 信息仍可见。"""
    settings = _settings("vis_unmounted")
    oc, cl = _version_shims("vis_unmounted")
    spy = _ProbeSpy({settings.ld_codex_cli, "jarvis", oc, cl})
    app = create_app(settings, engine_registry=spy.registry(
        _full_specs(oc, cl, cline_build=False)))
    with TestClient(app) as c:
        by = _get(c)
    assert by["cline"]["installed"] is True and by["cline"]["mounted"] is False
    assert by["cline"]["cli_version"] == "1.2.3"  # 版本可见性与挂载解耦
    assert by["codex"]["mounted"] is True and by["opencode"]["mounted"] is True


def test_engines_injection_mounted_reflects_injected_assembly():
    """engines 注入（测试缝）→ mounted 反映注入结果；installed 仍来自探测缝。"""
    settings = _settings("vis_inject")
    spy = _spy_for(settings, {"codex", "jarvis"})
    app = create_app(settings, {"fake": FakeEngine()},
                     engine_registry=spy.registry(_full_specs("opencode", "cline")))
    with TestClient(app) as c:
        by = _get(c)
    assert all(e["mounted"] is False for e in by.values())
    assert by["codex"]["installed"] is True and by["jarvis"]["installed"] is True
    assert by["opencode"]["installed"] is False and by["cline"]["installed"] is False
    # engines 注入 → lifespan 不跑 CLI 校验 → codex 走 best-effort（fake CLI 确定性版本）
    assert by["codex"]["cli_version"] == "0.178.0"
    assert by["jarvis"]["cli_path"] is None


def test_version_probe_failure_degrades_to_null():
    """CLI 在位但 --version 读不出版本号（噪声输出 + 非零退出）→ cli_version=null，API 仍 200。"""
    settings = _settings("vis_nover")
    bad = _bad_version_cli("vis_nover")
    spy = _ProbeSpy({settings.ld_codex_cli, "jarvis", bad})
    app = create_app(settings, engine_registry=spy.registry(_full_specs(bad, "cline")))
    with TestClient(app) as c:
        by = _get(c)
    assert by["opencode"]["installed"] is True
    assert by["opencode"]["cli_path"] == bad
    assert by["opencode"]["cli_version"] is None
    assert by["codex"]["cli_version"] == "0.178.0"  # 其余引擎不受影响


def test_explicit_unmounted_engine_422_unchanged():
    """#47 行为不变：显式未挂载引擎 → 422 + 可用引擎建议；/api/engines 同屏可见其缺席。"""
    settings = _settings("vis_422")
    spy = _spy_for(settings, {"jarvis"})
    app = create_app(settings, engine_registry=spy.registry(_fake_specs()))
    with TestClient(app) as c:
        r = c.post("/api/tasks", json={"instruction": "x", "engine": "cline"},
                   headers=_headers())
        assert r.status_code == 422
        detail = r.json()["detail"]
        assert "未挂载" in detail and "jarvis" in detail
        by = _get(c)
    assert by["cline"]["installed"] is False and by["cline"]["mounted"] is False
    assert by["jarvis"]["installed"] is True and by["jarvis"]["mounted"] is True
