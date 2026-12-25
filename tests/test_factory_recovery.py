"""工单 #35 工厂恢复子状态测试：machine_transition CAS 台账 + 恢复子状态机。

接缝：FactoryStore 公共 async API（machine_transition / transition_issue /
human_transition / events / get_issue）。
按项目约定禁用 tmp_path / tempfile.mkdtemp（WinError 5 中毒），
使用 tests/tmp_workspace/factory_recovery/ 下真实 SQLite 库（gitignore）。
每个测试共享同一 factory.db 目录但逐测重建（fixture unlink），必须串行
执行（不支持 pytest-xdist 并行）。

子状态机（ADR-0008，_RECOVERY_TRANSITIONS）：
  NULL -(enter-recovering)-> RECOVERING
  RECOVERING -(recover-verify)-> RECOVERY_VERIFYING
  RECOVERY_VERIFYING -(verify-rerun)-> RECOVERING
  NULL/RECOVERING/RECOVERY_VERIFYING -(budget-exhausted |
      root-cause-fatal | verify-failed | restart-orphan-exhausted)-> WAITING_HUMAN
  WAITING_HUMAN -> 终态，无任何机器出口
machine_transition 仅主态 BLOCKED 可调用；台账字段白名单
（attempts_used/attempts_total/last_attempt_ts/last_root_cause）；
幂等键命中时原样返回当前行、不写新事件。
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.factory.store import FactoryStore, IllegalTransition

REPO = "newkicar/local-dots-factory-test"
BASE = Path(__file__).parent / "tmp_workspace" / "factory_recovery"

BUDGET_KEYS = (
    "attempts_used", "attempts_total", "last_attempt_ts", "last_root_cause",
)


@pytest.fixture
async def store() -> FactoryStore:
    os.makedirs(BASE, exist_ok=True)
    db = BASE / "factory.db"
    if db.exists():
        db.unlink()
    s = FactoryStore(db)
    await s.init()
    yield s
    await s.close()


async def _issue_in(
    s: FactoryStore, target_state: str, *, gh: int = 35,
) -> dict:
    """注册 issue 并推进到 target_state（PLANNING / READY / BLOCKED）。"""
    await s.upsert_project(
        repo_id=REPO, name="factory-test", default_branch="master",
        local_clone_path="D:/clone", worktree_root="D:/wt", base_ref="master",
    )
    req = await s.create_request(
        REPO, "batch", spec_ref="spec.md", idem_key=f"req:{gh}")
    issue = await s.register_issue(
        REPO, req["request_id"], gh, idem_key=f"issue:{gh}")
    if target_state != "PLANNING":
        await s.transition_issue(issue["issue_id"], "READY",
                                 idem_key=f"ready:{gh}")
    if target_state == "BLOCKED":
        await s.transition_issue(issue["issue_id"], "BLOCKED",
                                 idem_key=f"blocked:{gh}")
    got = await s.get_issue(issue["issue_id"])
    assert got is not None
    return got


async def _mt(s: FactoryStore, iid: str, to_sub: str, rule: str,
              *, fields: dict | None = None, idem: str) -> dict:
    out = await s.machine_transition(
        iid, recovery_state=to_sub, reason_rule=rule,
        recovery_fields=fields, idem_key=idem)
    assert out is not None
    return out


# 1. 恢复台账列默认值

async def test_recovery_columns_default_null(store):
    i = await _issue_in(store, "BLOCKED", gh=101)
    for k in ("recovery_state", *BUDGET_KEYS):
        assert i[k] is None, f"{k} 默认应为 NULL，实得 {i[k]!r}"
    assert i["state"] == "BLOCKED"


# 2. 主态门禁：仅 BLOCKED 可走机器恢复线

async def test_machine_transition_requires_blocked(store):
    i = await _issue_in(store, "READY", gh=102)
    with pytest.raises(ValueError, match="requires state=BLOCKED"):
        await _mt(store, i["issue_id"], "RECOVERING", "enter-recovering",
                   idem="mt:ready")
    # 主态未被污染
    got = await store.get_issue(i["issue_id"])
    assert got is not None
    assert got["state"] == "READY" and got["recovery_state"] is None


async def test_machine_transition_unknown_issue(store):
    with pytest.raises(KeyError):
        await _mt(store, "ISS-nope", "RECOVERING", "enter-recovering",
                   idem="mt:404")


# 3. 入口 + 台账字段写入

async def test_enter_recovering_writes_budget_fields(store):
    i = await _issue_in(store, "BLOCKED", gh=103)
    out = await _mt(store, i["issue_id"], "RECOVERING", "enter-recovering",
                    fields={"attempts_used": 1, "attempts_total": 3,
                            "last_root_cause": "orphan-task"},
                    idem="mt:enter-103")
    assert out["state"] == "BLOCKED"
    assert out["recovery_state"] == "RECOVERING"
    assert out["attempts_used"] == 1
    assert out["attempts_total"] == 3
    assert out["last_root_cause"] == "orphan-task"
    got = await store.get_issue(i["issue_id"])
    assert got is not None
    assert got["recovery_state"] == "RECOVERING"


# 4. 子状态快乐路径（含重试环）

async def test_substate_happy_path_with_retry(store):
    i = await _issue_in(store, "BLOCKED", gh=104)
    iid = i["issue_id"]
    out = await _mt(store, iid, "RECOVERING", "enter-recovering",
                    fields={"attempts_used": 1, "attempts_total": 3},
                    idem="mt:104-a")
    assert out["recovery_state"] == "RECOVERING"
    out = await _mt(store, iid, "RECOVERY_VERIFYING", "recover-verify",
                    fields={"attempts_used": 2,
                            "last_attempt_ts": "2026-12-24T00:00:00Z"},
                    idem="mt:104-b")
    assert out["recovery_state"] == "RECOVERY_VERIFYING"
    assert out["attempts_used"] == 2
    out = await _mt(store, iid, "RECOVERING", "verify-rerun",
                    fields={"attempts_used": 2}, idem="mt:104-c")
    assert out["recovery_state"] == "RECOVERING"
    out = await _mt(store, iid, "WAITING_HUMAN", "budget-exhausted",
                    fields={"last_root_cause": "budget-exhausted"},
                    idem="mt:104-d")
    assert out["recovery_state"] == "WAITING_HUMAN"


# 5. 终态：WAITING_HUMAN 无机器出口

async def test_waiting_human_is_terminal(store):
    i = await _issue_in(store, "BLOCKED", gh=105)
    iid = i["issue_id"]
    await _mt(store, iid, "WAITING_HUMAN", "root-cause-fatal",
              idem="mt:105-a")
    with pytest.raises(IllegalTransition, match="illegal recovery"):
        await _mt(store, iid, "RECOVERING", "enter-recovering",
                  idem="mt:105-b")
    with pytest.raises(IllegalTransition, match="illegal recovery"):
        await _mt(store, iid, "WAITING_HUMAN", "budget-exhausted",
                  idem="mt:105-c")
    got = await store.get_issue(iid)
    assert got is not None
    assert got["recovery_state"] == "WAITING_HUMAN"


# 6. 子状态跳跃拦截（规则合法但子状态图不允许）

async def test_illegal_substate_jump_blocked(store):
    i = await _issue_in(store, "BLOCKED", gh=106)
    with pytest.raises(IllegalTransition, match="illegal recovery"):
        await _mt(store, i["issue_id"], "RECOVERY_VERIFYING",
                  "recover-verify", idem="mt:106")


# 7. 参数校验（未知规则 / 未知子状态 / 台账字段越权）

async def test_unknown_rule_rejected(store):
    i = await _issue_in(store, "BLOCKED", gh=107)
    with pytest.raises(ValueError, match="unknown machine rule"):
        await _mt(store, i["issue_id"], "RECOVERING", "bogus-rule",
                  idem="mt:107")


async def test_unknown_recovery_state_rejected(store):
    i = await _issue_in(store, "BLOCKED", gh=108)
    with pytest.raises(ValueError, match="unknown recovery state"):
        await _mt(store, i["issue_id"], "BOGUS_SUB", "enter-recovering",
                  idem="mt:108")


async def test_recovery_fields_whitelist_enforced(store):
    i = await _issue_in(store, "BLOCKED", gh=109)
    with pytest.raises(ValueError, match="unknown recovery fields"):
        await _mt(store, i["issue_id"], "RECOVERING", "enter-recovering",
                  fields={"not_a_ledger_key": 1}, idem="mt:109")


# 8. 幂等键：重复回放原样返回，不推进子状态、不写新事件

async def test_idempotent_replay_does_not_advance(store):
    i = await _issue_in(store, "BLOCKED", gh=110)
    iid = i["issue_id"]
    out = await _mt(store, iid, "RECOVERING", "enter-recovering",
                    idem="mt:110")
    assert out["recovery_state"] == "RECOVERING"
    # 同一幂等键携带不同目标回放：必须原样返回当前行
    replay = await _mt(store, iid, "RECOVERY_VERIFYING", "recover-verify",
                       idem="mt:110")
    assert replay["recovery_state"] == "RECOVERING"
    evs = await store.events("machine_transition", iid)
    assert len(evs) == 1


# 9. 人工兜底线逃生：离开 BLOCKED 同步清零恢复台账（子状态仅 BLOCKED 场内）

async def test_human_escape_clears_recovery_ledger(store):
    i = await _issue_in(store, "BLOCKED", gh=111)
    iid = i["issue_id"]
    await _mt(store, iid, "WAITING_HUMAN", "root-cause-fatal",
              idem="mt:111-a")
    out = await store.human_transition(
        iid, "READY", actor="ops", reason="人工复核放行",
        idem_key="ht:111")
    assert out["state"] == "READY"
    # 设计（factory-recovery-design.md §1 场内分区 + ADR-0008）：
    # 人工线迁出 BLOCKED 时，recovery_state 与 4 个台账字段整体清零
    for k in ("recovery_state", *BUDGET_KEYS):
        assert out[k] is None, f"{k} 应随 BLOCKED 迁出清零，实得 {out[k]!r}"
