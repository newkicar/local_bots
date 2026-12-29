"""#70 机器门禁与战役汇总纯函数（零 I/O、可独立测试）。

覆盖共识：
- 12 证据门禁的机器判定一部分：复现命令白名单校验（validate_evidence_argv，
  防命令注入 / 路径逃逸；实际复跑在 campaign 编排器经可注入执行器完成）。
- 15 协调者汇总：根因去重（保留所有发现者）、按严重度排序、三分类、
  阻断项 / 优先修复 / 后续改进、总体结论、覆盖盲区、发布建议。
- 17 缺陷外化：dedup_key 计算（根因去重键 + issue 正文防重标记）。
- 3 合并前门禁：确认 CRITICAL → blocking；确认 HIGH → warning（只警告）。

分类规则（classify_defect，证据优先 + 保守降级）：
1. suspected_environment → environment（环境阻塞，不外化）；
2. 性能 / 并发维度 → risk（共识 13：默认只判风险）；
3. 证据未经协调者复跑验证 → risk（复跑跑不通）；
4. 复现步骤或证据为空 → risk（共识：无复现证据不定罪）；
5. 其余 → confirmed。
"""
from __future__ import annotations

import hashlib
import re
from typing import Any

from app.factory.testing.models import (
    RISK_ONLY_DIMENSIONS,
    SEVERITIES,
    is_test_path,
    normalize_rel_path,
    severity_rank,
)

#: 复现命令白名单前缀（argv 数组形态；绝不走 shell）
_EVIDENCE_ARGV_PREFIXES: tuple[tuple[str, ...], ...] = (
    ("python", "-m", "pytest"),
    ("python3", "-m", "pytest"),
    ("pytest",),
)

#: pytest 选项形态（-x / --timeout=60 等；不含 shell 元字符即可）
_OPTION_RE = re.compile(r"^-{1,2}[A-Za-z0-9_-]+(=[^\s;&|<>]*)?$")


def _evidence_head(argv: list[str]) -> tuple[str, ...] | None:
    for prefix in _EVIDENCE_ARGV_PREFIXES:
        if tuple(argv[:len(prefix)]) == prefix:
            return prefix
    return None


def _valid_evidence_args(args: list[str]) -> bool:
    for arg in args:
        if arg.startswith("-"):
            if not _OPTION_RE.match(arg):
                return False
            continue
        if not is_test_path(arg):
            return False
        p = normalize_rel_path(arg)
        if (p.startswith("/") or "\\" in arg or ":" in arg
                or ".." in p.split("/")):
            return False
    return True


def validate_evidence_argv(argv: Any) -> list[str] | None:
    """校验报告声明的复现命令：合法返回 argv 副本，非法返回 None（判未验证）。

    纪律：只接受 pytest 形态命令；实参只允许 pytest 选项或测试路径
    （相对路径、无 ..、无盘符/UNC）；绝不接受 shell 字符串。
    """
    if not isinstance(argv, list) or not argv:
        return None
    if not all(isinstance(a, str) and a.strip() for a in argv):
        return None
    argv = [a.strip() for a in argv]
    head = _evidence_head(argv)
    if head is None:
        return None
    if not _valid_evidence_args(argv[len(head):]):
        return None
    return argv


def classify_defect(defect: dict[str, Any], dimension: str, *,
                    evidence_verified: bool) -> tuple[str, str | None]:
    """单缺陷三分类：返回 (classification, 降级原因)；confirmed 时原因为 None。"""
    if defect.get("suspected_environment") is True:
        return "environment", None
    if dimension in RISK_ONLY_DIMENSIONS:
        return "risk", "性能/并发维度默认只判风险"
    if not evidence_verified:
        return "risk", "证据未在干净 worktree 复跑验证"
    reproduction = str(defect.get("reproduction") or "").strip()
    evidence = str(defect.get("evidence") or "").strip()
    if not reproduction or not evidence:
        return "risk", "无复现证据（复现步骤或证据缺失）"
    return "confirmed", None


def defect_dedup_key(repo_id: str, root_cause: str | None,
                     title: str | None) -> str:
    """根因去重键：repo + 根因（缺失时回落标题归一化）的短哈希。

    同一根因跨维度 / 跨战役命中同一键 → 汇总去重 + 建 issue 前防重。
    """
    basis = (root_cause or "").strip().lower()
    if not basis:
        basis = re.sub(r"\s+", " ", (title or "").strip().lower())
    digest = hashlib.sha1(f"{repo_id}\n{basis}".encode()).hexdigest()
    return f"swarm-test:{digest[:16]}"


def _norm_severity(value: Any) -> str:
    sev = str(value or "").strip().upper()
    return sev if sev in SEVERITIES else "LOW"


def group_defects(repo_id: str,
                  defects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """根因去重分组：同 dedup_key 合并为一组，保留所有发现者（共识 15）。

    组内严重度取最高；分类取「confirmed > risk > environment」
    （只要一个发现者定罪即 confirmed；全环境才 environment）。
    """
    groups: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for d in defects:
        key = d.get("dedup_key") or defect_dedup_key(
            repo_id, d.get("root_cause"), d.get("title"))
        if key not in groups:
            groups[key] = {
                "dedup_key": key,
                "severity": _norm_severity(d.get("severity")),
                "title": str(d.get("title") or "").strip() or "(未命名缺陷)",
                "expected": str(d.get("expected") or ""),
                "actual": str(d.get("actual") or ""),
                "reproduction": str(d.get("reproduction") or ""),
                "evidence": str(d.get("evidence") or ""),
                "fix_direction": str(d.get("fix_direction") or ""),
                "root_cause": str(d.get("root_cause") or "").strip(),
                "classification": d.get("classification") or "risk",
                "demote_reason": d.get("demote_reason"),
                "discoverers": [],
            }
            order.append(key)
        g = groups[key]
        # 严重度取最高；分类取 confirmed > risk > environment
        if severity_rank(d.get("severity")) < severity_rank(g["severity"]):
            g["severity"] = _norm_severity(d.get("severity"))
        rank = {"confirmed": 0, "risk": 1, "environment": 2}
        new_cls = d.get("classification") or "risk"
        if rank.get(new_cls, 1) < rank.get(g["classification"], 1):
            g["classification"] = new_cls
            g["demote_reason"] = d.get("demote_reason")
        discoverer = {"run_id": d.get("run_id"),
                      "dimension": d.get("dimension")}
        if discoverer not in g["discoverers"]:
            g["discoverers"].append(discoverer)
    return [groups[k] for k in order]


def build_summary(*, campaign: dict[str, Any],
                  runs: list[dict[str, Any]],
                  defects: list[dict[str, Any]],
                  reports: dict[str, dict[str, Any]],
                  evidence_ok: dict[str, bool]) -> dict[str, Any]:
    """协调者汇总（共识 15）：阻断项 / 优先修复 / 后续改进 / 结论 / 盲区 / 建议。

    纯函数：输入 = 战役行 + run 台账 + 已分组缺陷 + 各 run 报告 + 证据验证结果。
    """
    confirmed = [d for d in defects if d["classification"] == "confirmed"]
    risks = [d for d in defects if d["classification"] == "risk"]
    environments = [d for d in defects if d["classification"] == "environment"]
    by_sev = lambda lst: sorted(
        lst, key=lambda d: severity_rank(d["severity"]))
    blocking = by_sev([d for d in confirmed if d["severity"] == "CRITICAL"])
    priority = by_sev([d for d in confirmed
                       if d["severity"] in ("HIGH", "MEDIUM")])
    improvements = by_sev([d for d in confirmed if d["severity"] == "LOW"])

    blind_spots: list[dict[str, Any]] = []
    for r in runs:
        dim = r.get("dimension")
        state = r.get("state")
        if state in ("failed", "invalid", "pending", "running"):
            blind_spots.append({
                "dimension": dim, "kind": f"run-{state or 'unknown'}",
                "detail": f"维度 run 未产出有效报告（{r.get('verdict') or state}）"})
            continue
        rep = reports.get(r.get("run_id")) or {}
        for unc in rep.get("uncovered") or []:
            if isinstance(unc, dict):
                blind_spots.append({"dimension": dim,
                                    "kind": "uncovered",
                                    "detail": f"{unc.get('area', '?')}："
                                              f"{unc.get('reason', '未说明')}"})
    if not evidence_ok or not all(evidence_ok.values()):
        unverified = [rid for rid, ok in evidence_ok.items() if not ok]
        if unverified:
            blind_spots.append({"dimension": None, "kind": "evidence-unverified",
                                "detail": f"证据复跑未通过验证的 run："
                                          f"{', '.join(sorted(unverified))}"})

    if blocking:
        conclusion = "release-blocked"
        recommendation = ("存在确认 CRITICAL 缺陷：阻断发布，优先修复后复测。")
    elif any(d["severity"] == "HIGH" for d in confirmed):
        conclusion = "release-caution"
        recommendation = ("存在确认 HIGH 缺陷：可发布但须尽快修复"
                          "（或随下一迭代修复并跟踪）。")
    elif confirmed:
        conclusion = "release-caution"
        recommendation = "存在确认缺陷（MEDIUM/LOW）：可发布，列入修复计划。"
    else:
        conclusion = "release-ready"
        recommendation = ("未发现确认缺陷；风险与环境项见清单，"
                          "建议按盲区补充测试。")

    counts = {"total": len(defects), "confirmed": len(confirmed),
              "risk": len(risks), "environment": len(environments)}
    run_views = [{
        "run_id": r.get("run_id"), "dimension": r.get("dimension"),
        "state": r.get("state"), "verdict": r.get("verdict"),
        "counts": (reports.get(r.get("run_id")) or {}).get("counts"),
        "evidence_verified": evidence_ok.get(r.get("run_id")),
    } for r in runs]
    return {
        "campaign_id": campaign.get("campaign_id"),
        "repo_id": campaign.get("repo_id"),
        "target_sha": campaign.get("target_sha"),
        "mode": campaign.get("mode"),
        "trigger": campaign.get("trigger"),
        "defect_counts": counts,
        "blocking": blocking,
        "priority_fix": priority,
        "improvements": improvements,
        "risks": by_sev(risks),
        "environments": environments,
        "conclusion": conclusion,
        "recommendation": recommendation,
        "blind_spots": blind_spots,
        "runs": run_views,
    }


def gate_verdict_from_defects(
        defects: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """合并前门禁判定（共识 3）：仅确认 CRITICAL 阻断；确认 HIGH 只警告。

    输入 = 该战役缺陷台账行（classification / severity 已定档）。
    无确认缺陷 → blocking 与 warning 均空（门禁放行）。
    """
    blocking: list[dict[str, Any]] = []
    warning: list[dict[str, Any]] = []
    for d in defects:
        if d.get("classification") != "confirmed":
            continue
        sev = str(d.get("severity") or "").upper()
        item = {"defect_id": d.get("defect_id"), "title": d.get("title"),
                "severity": sev}
        if sev == "CRITICAL":
            blocking.append(item)
        elif sev == "HIGH":
            warning.append(item)
    blocking.sort(key=lambda x: str(x.get("defect_id") or ""))
    warning.sort(key=lambda x: str(x.get("defect_id") or ""))
    return {"blocking": blocking, "warning": warning}
