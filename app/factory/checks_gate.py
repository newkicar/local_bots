"""判绿门禁：必需检查集合显式声明 + fail-closed 判定（#2 P0）。

判定语义（issue #2 验收框）：
- 必需检查集合由调用方显式传入（store 的 required_checks 列）；未配置
  由调用方拒绝（本模块不做默认猜测）。
- 仅"必需名 ∩ 实际 runs"参与判定；非必需检查的失败/异常不阻断。
- 同名检查与重跑（re-run 产生多条记录）按 (completed_at, check_run_id)
  取最新一条；其 SHA 不匹配（stale，非当前 head 的结论）一律不采信。
- 每个必需名归入一个桶：
  - None（success）          唯一放行；
  - "failed"（failure / cancelled / timed_out）终态失败 → 可熔断；
  - "pending"（queued / in_progress）未结束 → 等待，不采信；
  - "nonpass"（skipped / stale / neutral）非成功终态 → 拒绝；
  - "sha-mismatch"  head_sha 与期望 SHA 不符（含 head_sha 缺失）→ 不采信；
  - "missing"       必需名在任何 run 中不存在 → 拒绝；
  - "unknown"       conclusion 非空但不在已知集合 → 拒绝（不猜）。
  - #7 Part 2 来源身份门禁（app_ids 给定时生效）：
      "wrong-app"          run 的来源 app id 与期望不符 → 不采信（防别的
                           app 来源的同名检查结论被误判绿）；
      "no-app"             run 无可表示的来源 app id → 不采信；
      "app-unconfigured"   必需名未配置期望 app id → 拒绝（fail-closed：
                           来源身份未声明，既不判绿也不熔断）。
- 返回 {"ok", "problems", "detail"}；ok=True 当且仅当所有必需名桶为
  None；detail 形如 "ok;required=N" 或 "failed=ci;pending=build"。
"""
from __future__ import annotations

from typing import Any

PENDING_STATUSES = frozenset({"queued", "in_progress"})
TERMINAL_FAILURE_CONCLUSIONS = frozenset(
    {"failure", "cancelled", "timed_out"})
TERMINAL_NONPASS_CONCLUSIONS = frozenset({"skipped", "stale", "neutral"})


def _run_order_key(run: dict[str, Any]) -> tuple[str, int]:
    """重跑排序键：completed_at（缺省回退 started_at）+ check run 的 id。

    取最新一条：先比时间戳，同刻比 run id（gh api check-runs 字段为
    ``id``；兼容 FakeGh 的 ``check_run_id`` 键）。
    """
    anchor = str(run.get("completed_at") or run.get("started_at") or "")
    return (anchor, int(run.get("id") or run.get("check_run_id") or 0))


def latest_runs_for(
    required: set[str], runs: list[dict[str, Any]],
) -> dict[str, dict[str, Any] | None]:
    """每个必需名取最新一条 run（重跑取新）；无候选 → None（missing）。"""
    latest: dict[str, dict[str, Any] | None] = {}
    for name in required:
        candidates = [r for r in runs if r.get("name") == name]
        latest[name] = max(candidates, key=_run_order_key) if candidates else None
    return latest


def _coerce_app_id(value: Any) -> int | None:
    """把 CI 来源 app 的 id 归一为 int；不可表示 → None（fail-closed，不猜）。

    bool 是 int 子类但拒收（True/False 不是 app id）；数字串（"43"）
    接受；float / 非数字串 / None 拒收。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def run_app_id(run: dict[str, Any] | None) -> int | None:
    """check run 的来源 app id（gh api check-runs JSON 的 app.id 字段）。

    run 非 dict / app 键缺失或非 dict / id 不可表示 → None。
    """
    if not isinstance(run, dict):
        return None
    app = run.get("app")
    if not isinstance(app, dict):
        return None
    return _coerce_app_id(app.get("id"))


def required_app_map(entries: Any) -> dict[str, int | None]:
    """必需检查条目 → {必需名: 期望 app id（None = 未配置）}。

    - str 条目 → 该名为 key、app 为 None（旧式未配置形态）；
    - dict 条目（{"name", "app_id"}）→ name 缺省/非 str → "" 键，
      app_id 缺失/不可归一 → None 值；
    - None / 空 / 非列表 → {}。
    """
    if not isinstance(entries, (list, tuple)):
        return {}
    result: dict[str, int | None] = {}
    for entry in entries:
        if isinstance(entry, str):
            result[entry] = None
        elif isinstance(entry, dict):
            name = entry.get("name")
            key = name if isinstance(name, str) else ""
            result[key] = _coerce_app_id(entry.get("app_id"))
    return result


def classify_run(run: dict[str, Any] | None,
                expected_sha: str | None, *,
                expected_app: int | None = None) -> str | None:
    """单条必需检查判定；None（success）= 放行，其余字符串 = 问题桶。

    expected_app（#7 Part 2 来源身份门禁）：给定时先于 SHA/conclusion
    校验来源 app 身份：
    - "no-app"     run 无可表示的来源 app id → 不采信；
    - "wrong-app"  来源 app id 与期望不符 → 不采信。
    """
    if run is None:
        return "missing"
    if expected_app is not None:
        app_id = run_app_id(run)
        if app_id is None:
            return "no-app"
        if app_id != expected_app:
            return "wrong-app"
    if expected_sha and run.get("head_sha") != expected_sha:
        # stale：该结论不产生于当前 head（含 head_sha 缺失）→ 不采信
        return "sha-mismatch"
    conclusion = run.get("conclusion")
    if conclusion == "success":
        return None
    if conclusion in TERMINAL_FAILURE_CONCLUSIONS:
        return "failed"
    if conclusion in TERMINAL_NONPASS_CONCLUSIONS:
        return "nonpass"
    if conclusion is None and run.get("status") in PENDING_STATUSES:
        return "pending"
    return "unknown"


def evaluate_checks(required: set[str], runs: list[dict[str, Any]], *,
                    expected_sha: str | None = None,
                    app_ids: dict[str, int | None] | None = None
                    ) -> dict[str, Any]:
    """判定必需检查集合；fail-closed：任何非 None 桶 → ok=False。

    app_ids（#7 Part 2 来源身份门禁）：必需名 → 期望 app id。给定时，
    每个必需名按其来源 app 身份判定；app id 未配置（None）→ 直接落
    "app-unconfigured" 桶（先于查 runs：来源身份未声明，fail-closed）。
    app_ids 为 None 时行为与旧路径逐字一致（旧调用零影响）。

    返回 dict：
    - ok：bool，全部必需名放行；
    - problems：{必需名: 问题桶 | None}；
    - detail：审计串——ok 时 "ok;required=N"，否则按桶聚合
      "failed=ci;pending=build"（桶内名排序、桶序固定）。
    """
    latest = latest_runs_for(required, runs)
    if app_ids is None:
        problems = {
            name: classify_run(run, expected_sha)
            for name, run in latest.items()
        }
        order = ("failed", "pending", "nonpass", "sha-mismatch",
                 "missing", "unknown")
    else:
        problems: dict[str, str | None] = {}
        for name in required:
            expected_app = app_ids.get(name)
            if expected_app is None:
                problems[name] = "app-unconfigured"
            else:
                problems[name] = classify_run(
                    latest[name], expected_sha, expected_app=expected_app)
        order = ("failed", "pending", "nonpass", "sha-mismatch",
                 "wrong-app", "no-app", "app-unconfigured",
                 "missing", "unknown")
    ok = all(v is None for v in problems.values())
    if ok:
        detail = f"ok;required={len(required)}"
    else:
        buckets: dict[str, list[str]] = {}
        for name, bucket in problems.items():
            if bucket is not None:
                buckets.setdefault(bucket, []).append(name)
        parts = []
        for bucket in order:
            if bucket in buckets:
                names = "/".join(sorted(buckets[bucket]))
                parts.append(f"{bucket}={names}")
        detail = ";".join(parts)
    return {"ok": ok, "problems": problems, "detail": detail}


__all__ = [
    "PENDING_STATUSES",
    "TERMINAL_FAILURE_CONCLUSIONS",
    "TERMINAL_NONPASS_CONCLUSIONS",
    "_coerce_app_id",
    "classify_run",
    "evaluate_checks",
    "latest_runs_for",
    "required_app_map",
    "run_app_id",
]