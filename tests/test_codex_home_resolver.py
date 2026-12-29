"""#95 验收：用户级 CODEX_HOME 单点解析——发现面/执行面三口径一致。

三口径：未设置（回退 ~/.codex）、~ 形态（expanduser）、相对路径形态（锚 CWD）。
历史分裂脑（#95）：发现面带 expanduser、执行面不带，~ 形态两面静默分歧；
本文件 ~ 形态用例即该 bug 的回归护栏——执行面若丢 expanduser，
Path("~/...") 成相对路径（CWD 下无此目录）→ 物化静默跳过 → 断言红。

纪律：
- 假用户主目录：monkeypatch USERPROFILE/HOME → tests/tmp_workspace 自建目录，
  ~ 展开与缺省回退（Path.home()）都落假 home，绝不读写真实 ~/.codex；
- 本机 pytest WinError-5 中毒：自建 tests/tmp_workspace/，禁 tmp_path/tempfile；
- monkeypatch 自动还原 env，不污染其它测试；用例结束清理自建目录。
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from app.adapters.codex import CodexAdapter
from app.agents.codex_discovery import CodexUserDiscoveryProvider
from app.agents.discovery import DISCOVERY_OK
from app.codex_home import resolve_codex_home

BASE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests", "tmp_workspace"
)

_AGENT_TOML = (
    "name = \"cx95\"\n"
    "description = \"cx95 probe agent\"\n"
    "developer_instructions = \"noop\"\n"
)
_CONFIG_TOML = "[m]\nmodel = \"cx95-probe\"\n"

_FORMS = ("unset", "tilde", "relative")


def _makedirs(*parts: str) -> Path:
    """自建目录（先清残留，WinError 183 防线）；返回 Path。"""
    d = Path(BASE, *parts)
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    return d


def _apply_form(monkeypatch, form: str) -> Path:
    """按口径布置 CODEX_HOME（并把 ~ / Path.home() 重定向到假主目录），
    返回两面都应解析到的用户主目录（已建好，待 seeding）。"""
    fake = _makedirs("cx95_fakehome", form)
    monkeypatch.setenv("USERPROFILE", str(fake))  # Windows：expanduser/Path.home 基准
    monkeypatch.setenv("HOME", str(fake))  # POSIX CI：同语义基准
    if form == "unset":
        monkeypatch.delenv("CODEX_HOME", raising=False)
        home = fake / ".codex"
    elif form == "tilde":
        home = fake / "cx95_home"
        monkeypatch.setenv("CODEX_HOME", "~/cx95_home")
    else:  # relative：相对 pytest CWD（repo 根）的路径
        home = _makedirs("cx95_user", form)
        monkeypatch.setenv("CODEX_HOME", os.path.relpath(home, Path.cwd()))
        return home
    home.mkdir(parents=True)
    return home


def _seed_user_home(home: Path) -> None:
    """在用户主目录播种两面观察点：agents/*.toml（发现面）+ config.toml（执行面）。
    两标记文件只存在于本目录 → 任一面读到即证明其根 = home。"""
    (home / "agents").mkdir(parents=True, exist_ok=True)
    (home / "agents" / "cx95.toml").write_text(_AGENT_TOML, encoding="utf-8", newline="")
    (home / "config.toml").write_text(_CONFIG_TOML, encoding="utf-8", newline="")


# ---------- resolver 单点规范化（三口径 + 空串） ----------
def test_resolver_unset_falls_back_to_dot_codex(monkeypatch):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    assert resolve_codex_home() == Path.home() / ".codex"


def test_resolver_empty_string_falls_back(monkeypatch):
    """空串与未设置同归缺省（历史两处均为 truthy 判定，语义保持）。"""
    monkeypatch.setenv("CODEX_HOME", "")
    assert resolve_codex_home() == Path.home() / ".codex"


def test_resolver_tilde_form_expands_to_absolute(monkeypatch):
    fake = _makedirs("cx95_fakehome", "unit_tilde")
    monkeypatch.setenv("USERPROFILE", str(fake))
    monkeypatch.setenv("HOME", str(fake))
    monkeypatch.setenv("CODEX_HOME", "~/cx95_unit")
    got = resolve_codex_home()
    assert got == (fake / "cx95_unit").resolve()
    assert got.is_absolute() and "~" not in str(got)


def test_resolver_relative_form_anchors_to_cwd(monkeypatch):
    rel = os.path.join("tests", "tmp_workspace", "cx95_unit_rel")
    monkeypatch.setenv("CODEX_HOME", rel)
    got = resolve_codex_home()
    assert got.is_absolute()
    assert got == (Path.cwd() / rel).resolve()


# ---------- 三口径 × 两面一致性（票面验收核心） ----------
@pytest.mark.parametrize("form", _FORMS)
async def test_three_forms_discovery_and_execution_agree(monkeypatch, form):
    """同一 env 形态下：发现面（env → agents 发现）与执行面（env → 配置面物化）
    必须解析到同一用户主目录；任一面偏离单点 resolver（重新自解析/丢
    expanduser/丢绝对化）本用例即红。"""
    home = _apply_form(monkeypatch, form)
    _seed_user_home(home)
    task_home = _makedirs("cx95_taskhome", form)
    try:
        # 发现面：未注入 codex_home → 走 env resolver；agent 被发现 = 根指向 home
        prov = CodexUserDiscoveryProvider()
        res = await prov.discover("user")
        assert res.status == DISCOVERY_OK
        assert [a["agent_id"] for a in res.agents] == ["codex:cx95"], (
            f"{form} 形态发现面未在读 {home} → 两面分歧")
        assert prov._agents_dir().parent.resolve() == home.resolve()

        # 执行面：任务 home 物化；config.toml/agents 只存在于 home →
        # 物化成功 = 执行面读的根就是 home（_prepare_thread_home 单点解析）
        adapter = CodexAdapter(cli="codex")
        adapter._prepare_thread_home(task_home)
        assert (task_home / "config.toml").read_bytes() == _CONFIG_TOML.encode("utf-8"), (
            f"{form} 形态执行面未物化 {home}/config.toml → 两面分歧")
        assert (task_home / "agents" / "cx95.toml").is_file()
    finally:
        for d in (home, task_home, Path(BASE, "cx95_fakehome", form)):
            shutil.rmtree(d, ignore_errors=True)
