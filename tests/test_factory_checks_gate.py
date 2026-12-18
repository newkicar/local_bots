"""#7 Part 2 CI 来源身份门禁（checks_gate）纯函数测试。

覆盖：
- _coerce_app_id 归一矩阵（bool/float/非数字串拒收，数字串接受）；
- run_app_id / required_app_map fail-soft 归一（不可表示 → None/""）；
- classify_run 来源身份优先于 SHA/conclusion（wrong-app/no-app）；
- evaluate_checks 旧路径零影响（app_ids=None 不看来源）与
  app 门禁桶序（桶序固定、桶内名排序）。
"""
from __future__ import annotations

import pytest

from app.factory.checks_gate import (
    _coerce_app_id,
    classify_run,
    evaluate_checks,
    required_app_map,
    run_app_id,
)

APP = 43
OTHER = 44
SHA = "head-abc"


def _run(name: str, conclusion: str | None, app: int | None,
         head_sha: str = SHA, run_id: int = 1,
         completed: str = "2026-12-16T00:00:00Z",
         status: str | None = None) -> dict:
    r: dict = {"id": run_id, "check_run_id": run_id, "name": name,
               "conclusion": conclusion, "head_sha": head_sha,
               "completed_at": completed}
    if app is not None:
        r["app"] = {"id": app}
    if status is not None:
        r["status"] = status
    return r


class TestCoerceAppId:
    @pytest.mark.parametrize("value,expected", [
        (43, 43), (0, 0), ("43", 43), (True, None), (False, None),
        (4.5, None), ("abc", None), (None, None), (["43"], None),
    ])
    def test_matrix(self, value, expected):
        assert _coerce_app_id(value) == expected


class TestRunAppId:
    def test_normal(self):
        assert run_app_id(_run("ci", "success", APP)) == APP

    def test_str_id(self):
        assert run_app_id(_run("ci", "success", "44")) == 44

    def test_missing_app(self):
        assert run_app_id(_run("ci", "success", None)) is None

    def test_app_not_dict(self):
        assert run_app_id({"app": "x"}) is None

    def test_bool_id(self):
        assert run_app_id({"app": {"id": True}}) is None

    def test_non_dict_run(self):
        assert run_app_id("garbage") is None
        assert run_app_id(None) is None


class TestRequiredAppMap:
    def test_str_list(self):
        assert required_app_map(["ci", "build"]) == {
            "ci": None, "build": None}

    def test_dict_entries(self):
        assert required_app_map(
            [{"name": "ci", "app_id": APP}, {"name": "build"}]
        ) == {"ci": APP, "build": None}

    def test_bad_app_id_none(self):
        assert required_app_map([{"name": "ci", "app_id": True}]) == {
            "ci": None}

    def test_missing_name_empty_key(self):
        assert required_app_map([{"app_id": APP}]) == {"": APP}

    def test_none_empty_non_list(self):
        assert required_app_map(None) == {}
        assert required_app_map([]) == {}
        assert required_app_map("ci") == {}


class TestClassifyRun:
    def test_missing(self):
        assert classify_run(None, SHA) == "missing"

    def test_success(self):
        assert classify_run(_run("ci", "success", APP), SHA) is None

    def test_no_app(self):
        assert classify_run(_run("ci", "success", None), SHA,
                           expected_app=APP) == "no-app"

    def test_wrong_app(self):
        assert classify_run(_run("ci", "success", OTHER), SHA,
                           expected_app=APP) == "wrong-app"

    def test_wrong_app_beats_stale_and_failure(self):
        run = _run("ci", "failure", OTHER, head_sha="stale")
        assert classify_run(run, SHA, expected_app=APP) == "wrong-app"

    def test_legacy_path_ignores_app(self):
        assert classify_run(_run("ci", "success", None), SHA) is None
        assert classify_run(_run("ci", "success", OTHER), SHA) is None


class TestEvaluateChecksAppGate:
    def test_legacy_path_zero_impact(self):
        runs = [_run("ci", "success", None), _run("build", "success", APP)]
        verdict = evaluate_checks({"ci", "build"}, runs,
                                  expected_sha=SHA)
        assert verdict["ok"] is True
        assert verdict["detail"] == "ok;required=2"

    def test_match_passes(self):
        verdict = evaluate_checks(
            {"ci"}, [_run("ci", "success", APP)],
            expected_sha=SHA, app_ids={"ci": APP})
        assert verdict["ok"] is True
        assert verdict["problems"] == {"ci": None}
        assert verdict["detail"] == "ok;required=1"

    def test_unconfigured_refused_even_success(self):
        verdict = evaluate_checks(
            {"ci"}, [_run("ci", "success", APP)],
            expected_sha=SHA, app_ids={"ci": None})
        assert verdict["ok"] is False
        assert verdict["problems"] == {"ci": "app-unconfigured"}
        assert verdict["detail"] == "app-unconfigured=ci"

    def test_wrong_app_and_no_app(self):
        verdict = evaluate_checks(
            {"ci", "other"},
            [_run("ci", "success", OTHER),
             _run("other", "success", None)],
            expected_sha=SHA, app_ids={"ci": APP, "other": APP})
        assert verdict["problems"] == {"ci": "wrong-app",
                                       "other": "no-app"}
        assert verdict["detail"] == "wrong-app=ci;no-app=other"

    def test_rerun_latest_app_wins(self):
        runs = [
            _run("ci", "success", APP, run_id=1,
                 completed="2026-12-15T00:00:00Z"),
            _run("ci", "success", OTHER, run_id=2,
                 completed="2026-12-16T00:00:00Z"),
        ]
        verdict = evaluate_checks({"ci"}, runs, expected_sha=SHA,
                                  app_ids={"ci": APP})
        assert verdict["problems"] == {"ci": "wrong-app"}

    def test_multi_name_bucket_order(self):
        runs = [
            _run("a", "failure", APP),
            _run("b", None, APP, status="in_progress"),
            _run("c", "skipped", APP),
            _run("d", "success", APP, head_sha="stale"),
            _run("f", "success", OTHER),
            _run("g", "success", None),
        ]
        verdict = evaluate_checks(
            {"a", "b", "c", "d", "e", "f", "g"}, runs,
            expected_sha=SHA,
            app_ids={"a": APP, "b": APP, "c": APP, "d": APP,
                     "e": None, "f": APP, "g": APP})
        assert verdict["problems"] == {
            "a": "failed", "b": "pending", "c": "nonpass",
            "d": "sha-mismatch", "e": "app-unconfigured",
            "f": "wrong-app", "g": "no-app"}
        assert verdict["detail"] == (
            "failed=a;pending=b;nonpass=c;sha-mismatch=d;"
            "wrong-app=f;no-app=g;app-unconfigured=e")

    def test_missing_run_candidate(self):
        verdict = evaluate_checks({"ci"}, [], expected_sha=SHA,
                                  app_ids={"ci": APP})
        assert verdict["problems"] == {"ci": "missing"}
        assert verdict["detail"] == "missing=ci"
