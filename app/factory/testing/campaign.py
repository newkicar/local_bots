"""#70 测试战役编排器 CampaignOrchestrator（FactoryScheduler 的兄弟模块）。

职责（issue #70 共识落地）：
- fan-out：按仓库配置开启的维度建 run，每 run 独立 worktree（钉 target_sha）
  + 独立 tester 身份 + 独立任务派发；滚动并发走 testing config（默认 2），
  与开发流滚动额度完全独立（共识 8）。
- 机器门禁：diff 范围（只许测试路径 + 报告目录，越界判 run 无效，共识 11）、
  证据复跑（协调者在验证 worktree 复跑报告声明的 pytest 命令，跑不通把
  confirmed 降级 risk，共识 12；命令白名单校验防注入）。
- 汇总：根因去重 + 严重度排序 + 三分类 + 盲区 + 发布建议（gates.build_summary，
  共识 15）；缺陷台账 (campaign, dedup_key) 唯一，重启重汇总不重复。
- 外化：确认缺陷建 GitHub issue（先查台账 + 扫 open issue 防重，共识 17；
  标签失败回落无标签重试）；tests-only PR（只含测试代码，经 git show 提取
  组装，中间分支永不 push）。
- 触发：合并后审计（post_merge_hook 异步派发）+ 手动 API；合并前门禁
  （campaign_gate：确认 CRITICAL 阻断、HIGH 警告，共识 3）。
- 重启恢复：pending 重新泵送、running 对账任务状态、summarizing 幂等重汇总。

纪律：本模块不做任何 git push（中间分支）；唯一 push 点是 tests-only PR
分支（campaign 收尾、内容只含测试代码）；所有机器动作写 factory_event 审计。
"""
from __future__ import annotations

import asyncio
import json
import logging
import subprocess
from pathlib import Path
from typing import Any

from app.agents.catalog import resolve_factory_engine
from app.factory.github import GhError, GitHubGateway, redact_secrets
from app.factory.scheduler import compute_sandbox_root
from app.factory.testing.gates import (
    build_summary,
    classify_defect,
    defect_dedup_key,
    gate_verdict_from_defects,
    group_defects,
    validate_evidence_argv,
)
from app.factory.testing.identities import tester_agent_id
from app.factory.testing.models import (
    DIMENSIONS,
    MODES,
    RISK_ONLY_DIMENSIONS,
    SEVERITIES,
    SHA_RE,
    diff_scope_violations,
    extract_test_files,
    normalize_rel_path,
    parse_report,
    test_instruction,
)
from app.factory.worktrees import GitRunner, SubprocessGitRunner, WorktreeError

logger = logging.getLogger(__name__)

#: 任务终态（run 终态路由；cancelled/rejected 同样计入，共识：终态即推进；
#: reported = completed 的下游迁移（GET /api/tasks/{id} 读取触发 / followup），
#: 对账与事件路由必须同收，否则 view-first 读取后重启对账漏跑）
TERMINAL_TASK_STATES = frozenset(
    {"completed", "reported", "failed", "cancelled", "rejected"})

#: 战役/ run 终态（run 已终态则重复回调幂等忽略）
_RUN_TERMINAL = frozenset({"reported", "invalid", "failed"})

#: 证据复跑超时（秒）与输出尾部保留长度
EVIDENCE_TIMEOUT_S = 600.0
_TAIL_LEN = 300

#: 缺陷外化标签（仓库未建标签时 gh 报错 → 回落无标签重试，严重度已入标题）
EXTERNALIZE_LABEL_BASE = "swarm-test"

#: 缺陷 issue 正文防重标记（跨战役同根因去重扫描）
DEDUP_MARKER = "swarm-test-dedup"


class CampaignError(RuntimeError):
    """测试战役领域错误（参数/配置/仓库状态不满足）。"""


def _short(campaign_id: str) -> str:
    """CAM-xxxxxxxxxxxx → xxxxxxxxxxxx（分支/路径命名用）。"""
    return campaign_id.removeprefix("CAM-")


def _norm_severity(value: Any) -> str:
    sev = str(value or "").strip().upper()
    return sev if sev in SEVERITIES else "LOW"


class CampaignOrchestrator:
    """多维度测试战役编排：fan-out → 门禁 → 汇总 → 外化 → tests-only PR。"""

    def __init__(self, store: Any, gateway: GitHubGateway, worktrees: Any,
                 task_manager: Any, *,
                 git_runner: GitRunner | None = None,
                 engine: str | None = None) -> None:
        self._store = store
        self._gateway = gateway
        self._worktrees = worktrees
        self._task_manager = task_manager
        self._git = git_runner or SubprocessGitRunner()
        self._engine = resolve_factory_engine(engine)

    # ---------- 触发入口 ----------

    async def start_campaign(self, repo_id: str, target_sha: str, *,
                             mode: str | None = None,
                             trigger_source: str = "manual") -> dict[str, Any]:
        """创建战役并泵送首批 run；同 repo+sha 已有活动战役则跳过（幂等）。"""
        sha = (target_sha or "").strip()
        if not SHA_RE.match(sha):
            raise CampaignError(f"非法目标 SHA：{target_sha!r}")
        proj = await self._store.get_project(repo_id)
        if proj is None:
            raise CampaignError(f"project not registered: {repo_id}")
        flags = await self._store.get_feature_flags(repo_id)
        if flags.get("enabled") is not True:
            raise CampaignError(f"仓库 {repo_id} 工厂开关未启用（fail-closed）")
        config = await self._store.get_testing_config(repo_id)
        use_mode = mode or config["default_mode"]
        if use_mode not in MODES:
            raise CampaignError(f"非法模式：{use_mode!r}")
        # 去重：同 repo+sha 已有非 failed 战役 → 不重复起（重启/重复回调安全）
        for c in await self._store.list_campaigns(repo_id, limit=100):
            if c["target_sha"] == sha and c["state"] != "failed":
                logger.info("campaign dedup: %s already exists for %s@%s",
                            c["campaign_id"], repo_id, sha)
                return {"campaign": c, "runs": [], "skipped": "duplicate"}
        dims = [d for d in DIMENSIONS if config["dimensions"].get(d)]
        if not dims:
            raise CampaignError(f"仓库 {repo_id} 未开启任何测试维度")
        campaign = await self._store.create_campaign(
            repo_id, sha, use_mode, trigger_source)
        await self._store.append_event(
            "campaign", campaign["campaign_id"], None, "running",
            idem_key=f"campaign-created:{campaign['campaign_id']}",
            result=(f"repo={repo_id};sha={sha[:12]};mode={use_mode};"
                    f"trigger={trigger_source};dims={','.join(dims)}"))
        runs = [await self._store.create_campaign_run(
            campaign["campaign_id"], repo_id, d) for d in dims]
        await self._pump(campaign)
        return {"campaign": campaign, "runs": runs, "skipped": None}

    async def maybe_start_post_merge(self, repo_id: str,
                                     target_sha: str) -> None:
        """合并后审计入口（post_merge_hook 调用）：永不抛、后台派发。"""
        try:
            proj = await self._store.get_project(repo_id)
            if proj is None:
                return
            config = await self._store.get_testing_config(repo_id)
            if config["post_merge_audit"] is not True:
                return
            sha = (target_sha or "").strip()
            if not SHA_RE.match(sha):
                return
            for c in await self._store.list_campaigns(repo_id, limit=100):
                if c["target_sha"] == sha and c["state"] != "failed":
                    return  # 同 sha 已有战役（含 done）→ 不重复审计
            asyncio.create_task(self.start_campaign(
                repo_id, sha, trigger_source="post-merge"))
        except Exception:
            logger.exception("post-merge campaign trigger failed for %s",
                             repo_id)

    # ---------- 泵送与派发 ----------

    async def _pump(self, campaign: dict[str, Any]) -> None:
        """按 testing config 并发上限泵送 pending run（独立额度，热生效）。"""
        repo_id = campaign["repo_id"]
        try:
            config = await self._store.get_testing_config(repo_id)
        except KeyError:
            return
        limit = int(config["concurrency"])
        runs = await self._store.list_campaign_runs(campaign["campaign_id"])
        running = sum(1 for r in runs if r["state"] == "running")
        for run in runs:
            if running >= limit:
                break
            if run["state"] != "pending":
                continue
            dispatched = await self._dispatch_run(campaign, run)
            if dispatched:
                running += 1
        # 派发失败可能已使全部 run 终态（无任务回调可触发收尾）→ 就地判定
        await self._maybe_finalize(campaign["campaign_id"])

    async def _dispatch_run(self, campaign: dict[str, Any],
                            run: dict[str, Any]) -> bool:
        """单 run 派发：worktree（钉 SHA）→ tester 任务 → 台账。"""
        repo_id = campaign["repo_id"]
        dim = run["dimension"]
        run_id = run["run_id"]
        try:
            proj = await self._store.get_project(repo_id)
            if proj is None:
                raise CampaignError(f"project not registered: {repo_id}")
            short = _short(campaign["campaign_id"])
            branch = f"factory/test/{short}-{dim}"
            path = str(Path(proj["worktree_root"]) / f"test-{short}-{dim}")
            rec = await self._worktrees.create(
                run_id, branch, path, campaign["target_sha"],
                proj["local_clone_path"])
            instruction = test_instruction(
                repo_id=repo_id, campaign_id=campaign["campaign_id"],
                run_id=run_id, dimension=dim, sha=campaign["target_sha"],
                worktree_path=rec["path"], branch=branch,
                mode=campaign["mode"],
                budget=int((await self._store.get_testing_config(
                    repo_id))["case_budget"]),
                report_rel_path=f".swarm-test/report-{dim}.json")
            task = await self._task_manager.create_task(
                instruction=instruction,
                engine=self._engine,
                workspace=rec["path"],
                sandbox_root=compute_sandbox_root(
                    proj["local_clone_path"], proj["worktree_root"]),
                writes_authorized=True,
                agent_id=tester_agent_id(self._engine, dim),
            )
            await self._store.update_campaign_run(
                run_id, state="running", task_id=task["task_id"],
                branch=branch, worktree_path=rec["path"])
            await self._store.append_event(
                "campaign_run", run_id, "pending", "running",
                idem_key=f"run-dispatch:{run_id}",
                result=(f"task_id={task['task_id']};branch={branch};"
                        f"dimension={dim}"))
            return True
        except (CampaignError, WorktreeError, KeyError) as exc:
            tail = redact_secrets(str(exc))[-120:]
            await self._store.update_campaign_run(
                run_id, state="failed", verdict="failed")
            await self._store.append_event(
                "campaign_run", run_id, "pending", "failed",
                idem_key=f"run-dispatch-failed:{run_id}",
                result=f"dimension={dim};{tail}")
            logger.warning("campaign run dispatch failed (%s): %s",
                           run_id, tail)
            return False

    # ---------- 任务终态路由 ----------

    async def on_task_state(self, event: dict[str, Any]) -> None:
        """main._notify 转发入口：任务终态 → run 收集/失败 → 战役收尾判定。"""
        if not isinstance(event, dict) or event.get("type") != "task_state":
            return
        to = event.get("to")
        if to not in TERMINAL_TASK_STATES:
            return
        task_id = event.get("task_id")
        if not task_id:
            return
        run = await self._store.find_run_by_task(task_id)
        if run is None or run["state"] in _RUN_TERMINAL:
            return  # 非战役任务 / 已终态（幂等）
        campaign = await self._store.get_campaign(run["campaign_id"])
        if campaign is None or campaign["state"] not in ("running",
                                                          "summarizing"):
            return
        if to in ("completed", "reported"):
            await self._collect_run(campaign, run)
        else:
            await self._fail_run(campaign, run, f"task-{to}")
        # 终态释放额度 → 补位下一个 pending（_pump 尾部含收尾判定）
        await self._pump(campaign)

    async def _collect_run(self, campaign: dict[str, Any],
                           run: dict[str, Any]) -> None:
        """任务 completed/reported：diff 范围门禁 → 报告解析 → 证据复跑 → 缺陷落账。"""
        run_id = run["run_id"]
        dim = run["dimension"]
        repo_id = campaign["repo_id"]
        wt = run["worktree_path"]
        try:
            if not wt:
                await self._invalid_run(campaign, run, "invalid",
                                        "run 无 worktree 路径")
                return
            diff = await self._git.run(
                ["-C", wt, "diff", "--name-only",
                 campaign["target_sha"], "HEAD"])
            if not diff.ok:
                await self._fail_run(
                    campaign, run,
                    f"git-diff-failed:{redact_secrets(diff.stderr or '')[-80:]}")
                return
            files = [normalize_rel_path(x) for x in diff.stdout.splitlines()
                     if x.strip()]
            if not files:
                await self._invalid_run(campaign, run, "invalid",
                                        "agent 未提交任何改动")
                return
            violations = diff_scope_violations(files)
            if violations:
                await self._invalid_run(
                    campaign, run, "invalid-scope",
                    "越界文件：" + ",".join(violations[:5]))
                return
            report_text = await asyncio.to_thread(
                self._read_report, wt, dim)
            report, err = parse_report(report_text)
            if err is not None:
                await self._invalid_run(campaign, run, "invalid-report", err)
                return
            test_files = extract_test_files(files)
            evidence_ok, note = await self._verify_evidence(
                campaign, run, report)
            recorded = 0
            for d in report.get("defects") or []:
                if not isinstance(d, dict):
                    continue
                cls, reason = classify_defect(d, dim,
                                              evidence_verified=evidence_ok)
                key = defect_dedup_key(repo_id, d.get("root_cause"),
                                       d.get("title"))
                await self._store.record_defect(
                    campaign["campaign_id"], repo_id,
                    dedup_key=key, severity=_norm_severity(d.get("severity")),
                    classification=cls,
                    title=str(d.get("title") or "").strip() or "(未命名缺陷)",
                    run_id=run_id, dimension=dim,
                    root_cause=str(d.get("root_cause") or "").strip(),
                    detail_json=json.dumps(
                        {"expected": d.get("expected"),
                         "actual": d.get("actual"),
                         "reproduction": d.get("reproduction"),
                         "evidence": d.get("evidence"),
                         "fix_direction": d.get("fix_direction"),
                         "demote_reason": reason}, ensure_ascii=False))
                recorded += 1
            await self._store.update_campaign_run(
                run_id, state="reported", verdict="valid",
                report_json=json.dumps(
                    {"report": report, "evidence_verified": evidence_ok,
                     "verify_note": note}, ensure_ascii=False),
                test_files=json.dumps(test_files))
            await self._store.append_event(
                "campaign_run", run_id, run["state"], "reported",
                idem_key=f"run-collected:{run_id}",
                result=(f"dimension={dim};defects={recorded};"
                        f"evidence_verified={int(evidence_ok)};"
                        f"test_files={len(test_files)}"))
        except Exception as exc:
            logger.exception("campaign run collect crashed (%s)", run_id)
            await self._fail_run(
                campaign, run, f"collect-crash:{redact_secrets(str(exc))[-80:]}")

    @staticmethod
    def _read_report(worktree_path: str, dimension: str) -> str | None:
        try:
            p = Path(worktree_path) / ".swarm-test" / f"report-{dimension}.json"
            return p.read_text(encoding="utf-8")
        except OSError:
            return None

    async def _invalid_run(self, campaign: dict[str, Any],
                           run: dict[str, Any], verdict: str,
                           reason: str) -> None:
        """run 判无效（范围越界 / 无提交 / 报告非法），计盲区不阻塞其他 run。"""
        await self._store.update_campaign_run(
            run["run_id"], state="invalid", verdict=verdict)
        await self._store.append_event(
            "campaign_run", run["run_id"], run["state"], "invalid",
            idem_key=f"run-invalid:{run['run_id']}",
            result=(f"dimension={run['dimension']};verdict={verdict};"
                    f"{redact_secrets(reason)[-120:]}"))
        logger.info("campaign run %s invalid (%s): %s",
                    run["run_id"], verdict, reason)

    async def _fail_run(self, campaign: dict[str, Any],
                        run: dict[str, Any], reason: str) -> None:
        await self._store.update_campaign_run(
            run["run_id"], state="failed", verdict="failed")
        await self._store.append_event(
            "campaign_run", run["run_id"], run["state"], "failed",
            idem_key=f"run-failed:{run['run_id']}",
            result=f"dimension={run['dimension']};"
                   f"{redact_secrets(reason)[-120:]}")

    # ---------- 证据门禁（机器复跑） ----------

    async def _verify_evidence(self, campaign: dict[str, Any],
                               run: dict[str, Any],
                               report: dict[str, Any]) -> tuple[bool, str]:
        """证据复跑：验证 worktree（base=run 分支）复跑报告声明的 pytest 命令。

        返回 (是否通过验证, 备注)。只影响 confirmed 定档（跑不通降级 risk），
        永不使 run 本身失败。无待验证缺陷 → 直接通过（不建验证 worktree）。
        """
        repo_id = campaign["repo_id"]
        dim = run["dimension"]
        confirmable = [
            d for d in (report.get("defects") or [])
            if isinstance(d, dict)
            and str(d.get("reproduction") or "").strip()
            and str(d.get("evidence") or "").strip()
            and d.get("suspected_environment") is not True
            and dim not in RISK_ONLY_DIMENSIONS
        ]
        if not confirmable:
            return True, "无待验证证据（缺陷均缺复现材料或属风险维度）"
        argv = validate_evidence_argv(
            (report.get("test_code") or {}).get("command_argv"))
        if argv is None:
            return False, "command_argv 缺失或不在白名单（python/pytest 形态）"
        proj = await self._store.get_project(repo_id)
        if proj is None:
            return False, "project not registered"
        short = _short(campaign["campaign_id"])
        verify_key = f"verify-{run['run_id']}"
        vbranch = f"factory/test/{short}-{dim}-verify"
        vpath = str(Path(proj["worktree_root"]) / f"testv-{short}-{dim}")
        try:
            await self._worktrees.create(
                verify_key, vbranch, vpath, run["branch"],
                proj["local_clone_path"])
        except WorktreeError as exc:
            return False, f"验证 worktree 创建失败：{redact_secrets(str(exc))[-80:]}"
        try:
            rc, tail = await _run_argv(argv, cwd=vpath,
                                       timeout=EVIDENCE_TIMEOUT_S)
            if rc in (0, 1):
                return True, f"复跑通过 rc={rc}"
            return False, f"复跑未通过 rc={rc}；{tail[-120:]}"
        finally:
            try:
                await self._worktrees.remove(verify_key, vpath,
                                             proj["local_clone_path"])
            except (WorktreeError, KeyError) as exc:
                logger.warning("verify worktree cleanup pending (%s): %s",
                               verify_key, exc)

    # ---------- 战役收尾：汇总 / 外化 / tests-only PR ----------

    async def _maybe_finalize(self, campaign_id: str) -> None:
        runs = await self._store.list_campaign_runs(campaign_id)
        if not runs or any(r["state"] not in _RUN_TERMINAL for r in runs):
            return  # 还有 run 未终态 → 等下一次回调
        campaign = await self._store.get_campaign(campaign_id)
        if campaign is None or campaign["state"] != "running":
            return
        await self._finalize(campaign)

    async def _finalize(self, campaign: dict[str, Any]) -> None:
        """汇总 → 外化 → tests-only PR → done；汇总失败 → failed。"""
        cid = campaign["campaign_id"]
        try:
            await self._store.set_campaign_state(cid, "summarizing")
            await self._store.append_event(
                "campaign", cid, "running", "summarizing",
                idem_key=f"campaign-summarizing:{cid}")
        except Exception:
            logger.exception("campaign %s enter summarizing failed", cid)
            return
        try:
            runs = await self._store.list_campaign_runs(cid)
            reports: dict[str, dict[str, Any]] = {}
            evidence_ok: dict[str, bool] = {}
            for r in runs:
                raw = r.get("report_json")
                if not raw:
                    continue
                try:
                    wrapper = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(wrapper.get("report"), dict):
                    reports[r["run_id"]] = wrapper["report"]
                    evidence_ok[r["run_id"]] = bool(
                        wrapper.get("evidence_verified"))
            defect_rows = await self._store.list_defects(campaign_id=cid)
            grouped = group_defects(campaign["repo_id"], defect_rows)
            summary = build_summary(
                campaign=campaign, runs=runs, defects=grouped,
                reports=reports, evidence_ok=evidence_ok)
            await self._store.set_campaign_state(
                cid, summary_json=json.dumps(summary, ensure_ascii=False))
        except Exception as exc:
            logger.exception("campaign %s summarize failed", cid)
            await self._store.set_campaign_state(cid, "failed")
            await self._store.append_event(
                "campaign", cid, "summarizing", "failed",
                idem_key=f"campaign-summarize-failed:{cid}",
                result=redact_secrets(str(exc))[-120:])
            return
        # 外化各自兜底：失败记事件但不推翻战役结论
        await self._externalize_confirmed(campaign)
        pr = await self._create_tests_pr(campaign)
        pr_number = pr["number"] if pr else None
        pr_url = pr["url"] if pr else None
        try:
            await self._store.set_campaign_state(
                cid, "done", pr_number=pr_number, pr_url=pr_url)
            await self._store.append_event(
                "campaign", cid, "summarizing", "done",
                idem_key=f"campaign-done:{cid}",
                result=(f"pr={pr_number or 'none'};"
                        f"conclusion={summary.get('conclusion', '?')}"))
        except Exception:
            logger.exception("campaign %s finalize write failed", cid)

    async def _externalize_confirmed(self, campaign: dict[str, Any]) -> None:
        """确认缺陷外化（失败记事件，不推翻战役结论）。"""
        cid = campaign["campaign_id"]
        try:
            config = await self._store.get_testing_config(campaign["repo_id"])
            if config["externalize"]:
                rows = await self._store.list_defects(
                    campaign_id=cid, classification="confirmed")
                for row in rows:
                    if row.get("gh_issue_url"):
                        continue
                    await self._externalize_defect(campaign, row)
        except Exception as exc:
            logger.exception("campaign %s externalize failed", cid)
            await self._store.append_event(
                "campaign", cid, "summarizing", "summarizing",
                idem_key=f"campaign-externalize-failed:{cid}",
                result=redact_secrets(str(exc))[-120:])

    async def _externalize_defect(self, campaign: dict[str, Any],
                                  defect: dict[str, Any]) -> None:
        """确认缺陷建 GitHub issue：台账去重 → open issue 扫描去重 → 建单。"""
        repo = campaign["repo_id"]
        key = defect["dedup_key"]
        existing = await self._store.find_defect_by_dedup(repo, key)
        if existing is not None and existing.get("gh_issue_url"):
            await self._store.set_defect_issue(
                defect["defect_id"], existing["gh_issue_number"],
                existing["gh_issue_url"])
            return
        marker = f"{DEDUP_MARKER}: {key}"
        try:
            issues = await self._gateway.list_open_issues(repo, limit=200)
        except GhError as exc:
            logger.warning("defect dedup scan failed (%s): %s", key, exc)
            issues = []
        for iss in issues:
            body = str(iss.get("body") or "")
            if marker in body:
                url = str(iss.get("html_url") or "")
                number = int(iss.get("number") or 0)
                if url and number:
                    await self._store.set_defect_issue(
                        defect["defect_id"], number, url)
                    return
        detail = {}
        try:
            detail = json.loads(defect.get("detail_json") or "{}")
        except json.JSONDecodeError:
            detail = {}
        sev = str(defect.get("severity") or "LOW").upper()
        title = f"[{EXTERNALIZE_LABEL_BASE}][{sev}] {defect['title']}"
        body_lines = [
            f"<!-- {marker} -->",
            (f"**来源**：测试战役 {campaign['campaign_id']}"
             f"（维度 {defect.get('dimension') or '?'}，run "
             f"{defect.get('run_id') or '?'}）"),
            f"**目标**：{repo} @ {campaign['target_sha'][:12]}",
            f"**严重度**：{sev}（机器门禁确认）",
            f"**预期**：{detail.get('expected') or '未提供'}",
            f"**实际**：{detail.get('actual') or '未提供'}",
            f"**复现步骤**：{detail.get('reproduction') or '未提供'}",
            f"**证据**：{detail.get('evidence') or '未提供'}",
            f"**修复方向**：{detail.get('fix_direction') or '未提供'}",
            f"**根因**：{defect.get('root_cause') or '未提供'}",
        ]
        labels = [EXTERNALIZE_LABEL_BASE, f"severity-{sev.lower()}"]
        try:
            url = await self._gateway.create_issue(
                repo, title, "\n".join(body_lines), labels=labels)
        except GhError:
            # 标签不存在等 → 回落无标签重试（严重度已在标题，信息不丢）
            url = await self._gateway.create_issue(
                repo, title, "\n".join(body_lines))
        number = int(url.rstrip("/").rsplit("/", 1)[-1])
        await self._store.set_defect_issue(defect["defect_id"], number, url)
        await self._store.append_event(
            "campaign_defect", defect["defect_id"], None, "externalized",
            idem_key=f"defect-issue:{defect['defect_id']}",
            result=f"issue={number};dedup={key}")

    @staticmethod
    def _collect_test_files(runs: list[dict[str, Any]]) -> dict[str, str]:
        """reported run 的测试文件 → 来源 run 分支映射。"""
        file_branch: dict[str, str] = {}
        for r in runs:
            if r["state"] != "reported" or not r.get("test_files"):
                continue
            try:
                files = json.loads(r["test_files"])
            except json.JSONDecodeError:
                continue
            for f in files:
                file_branch.setdefault(normalize_rel_path(f), r["branch"])
        return file_branch

    async def _materialize_test_files(self, campaign: dict[str, Any],
                                      proj: dict[str, Any],
                                      file_branch: dict[str, str],
                                      wt: str) -> bool:
        """从各 run 分支提取测试文件写入 PR worktree 并 commit。"""
        cid = campaign["campaign_id"]
        for rel, run_branch in file_branch.items():
            show = await self._git.run(
                ["-C", proj["local_clone_path"], "show",
                 f"{run_branch}:{rel}"])
            if not show.ok:
                logger.warning("tests-pr: git show %s:%s failed",
                               run_branch, rel)
                continue
            dest = Path(wt) / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(dest.write_text, show.stdout,
                                    encoding="utf-8")
        add = await self._git.run(["-C", wt, "add", "-A"])
        if not add.ok:
            return False
        commit = await self._git.run(
            ["-C", wt, "commit", "-m",
             f"test(swarm): 测试战役 {cid} 汇总测试代码"])
        return commit.ok  # 无内容可提交 → False（理论不可达：文件已写出）

    @staticmethod
    def _tests_pr_body(campaign: dict[str, Any]) -> str:
        cid = campaign["campaign_id"]
        try:
            summary = json.loads(campaign.get("summary_json") or "{}")
        except json.JSONDecodeError:
            summary = {}
        return (
            f"## 蜂群测试战役 {cid}（{campaign['repo_id']} @ "
            f"{campaign['target_sha'][:12]}）\n\n"
            f"- 结论：**{summary.get('conclusion', '?')}**\n"
            f"- 缺陷：{json.dumps(summary.get('defect_counts', {}), ensure_ascii=False)}\n"
            f"- 建议：{summary.get('recommendation', '见汇总')}\n\n"
            f"本 PR 只含测试代码（机器编排，无人工改动业务源码）。\n")

    async def _create_tests_pr(self, campaign: dict[str, Any]) -> dict | None:
        """组装 tests-only PR：run 分支提取测试文件 → 钉 SHA 分支 → push → PR。

        只含测试代码（报告目录 .swarm-test/ 不入 PR）；无测试代码 → 不建 PR。
        """
        cid = campaign["campaign_id"]
        if campaign.get("pr_number") is not None:
            return None  # 重启重入：PR 已建
        runs = await self._store.list_campaign_runs(cid)
        file_branch = self._collect_test_files(runs)
        if not file_branch:
            return None
        proj = await self._store.get_project(campaign["repo_id"])
        if proj is None:
            return None
        short = _short(cid)
        branch = f"factory/test-pr/{cid}"
        path = str(Path(proj["worktree_root"]) / f"test-pr-{short}")
        ledger_key = f"pr-{cid}"
        try:
            rec = await self._worktrees.create(
                ledger_key, branch, path, campaign["target_sha"],
                proj["local_clone_path"])
        except WorktreeError as exc:
            logger.warning("tests-pr worktree failed (%s): %s", cid, exc)
            return None
        wt = rec["path"]
        if not await self._materialize_test_files(
                campaign, proj, file_branch, wt):
            return None
        try:
            push = await self._git.run(
                ["-C", wt, "push", "-u", "origin", branch])
            if not push.ok:
                await self._store.append_event(
                    "campaign_pr", cid, None, "push-failed",
                    idem_key=f"tests-pr-push-failed:{cid}",
                    result=redact_secrets(push.stderr or "")[-120:])
                return None
            pr = await self._gateway.create_pr(
                campaign["repo_id"],
                title=f"[swarm-test] 测试战役 {cid} 汇总测试",
                head=branch, base=proj["default_branch"],
                body=self._tests_pr_body(campaign))
            await self._store.append_event(
                "campaign_pr", cid, None, "created",
                idem_key=f"tests-pr-created:{cid}",
                result=f"pr={pr['number']};files={len(file_branch)}")
            return pr
        except GhError as exc:
            logger.warning("tests-pr create failed (%s): %s", cid, exc)
            await self._store.append_event(
                "campaign_pr", cid, None, "failed",
                idem_key=f"tests-pr-failed:{cid}",
                result=redact_secrets(str(exc))[-120:])
            return None

    # ---------- 合并前门禁 ----------

    async def gate_verdict(self, repo_id: str,
                           head_sha: str) -> dict[str, Any] | None:
        """合并前门禁判定：配置关 / 无已完成战役 → None（放行，不因缺失阻断）。

        有已完成战役 → 确认 CRITICAL 入 blocking、确认 HIGH 入 warning。
        """
        try:
            config = await self._store.get_testing_config(repo_id)
        except KeyError:
            return None
        if config["pre_merge_gate"] is not True:
            return None
        sha = (head_sha or "").strip()
        target = None
        for c in await self._store.list_campaigns(repo_id, limit=100):
            if c["target_sha"] == sha and c["state"] == "done":
                target = c
                break
        if target is None:
            return None
        rows = await self._store.list_defects(
            campaign_id=target["campaign_id"])
        verdict = gate_verdict_from_defects(rows)
        verdict["campaign_id"] = target["campaign_id"]
        return verdict

    # ---------- 重启恢复 ----------

    async def recover_on_startup(self) -> None:
        """启动核对：running 战役泵送 pending + 对账 running run 任务状态；
        summarizing 战役幂等重收尾。失败战役不自动重开（保守）。"""
        try:
            for state in ("running", "summarizing"):
                for campaign in await self._store.list_campaigns(state=state,
                                                                 limit=100):
                    if state == "running":
                        runs = await self._store.list_campaign_runs(
                            campaign["campaign_id"])
                        for run in runs:
                            if (run["state"] == "running"
                                    and run.get("task_id")):
                                task = await self._task_manager.get_task(
                                    run["task_id"])
                                status = (task or {}).get("status")
                                if status in TERMINAL_TASK_STATES:
                                    await self.on_task_state(
                                        {"type": "task_state",
                                         "task_id": run["task_id"],
                                         "to": status})
                        await self._pump(campaign)
                    else:
                        await self._finalize(campaign)
        except Exception:
            logger.exception("campaign recovery failed")

    # ---------- 只读面板 ----------

    async def panel(self, repo_id: str | None = None,
                    limit: int = 20) -> list[dict[str, Any]]:
        """网页面板只读视图：战役 + run 摘要 + 缺陷计数 + 结论。"""
        campaigns = await self._store.list_campaigns(repo_id, limit=limit)
        out: list[dict[str, Any]] = []
        for c in campaigns:
            runs = await self._store.list_campaign_runs(c["campaign_id"])
            defects = await self._store.list_defects(
                campaign_id=c["campaign_id"])
            counts = {"total": len(defects), "confirmed": 0, "risk": 0,
                      "environment": 0}
            for d in defects:
                key = d.get("classification")
                if key in counts:
                    counts[key] += 1
            summary = None
            try:
                summary = json.loads(c.get("summary_json") or "null")
            except json.JSONDecodeError:
                summary = None
            out.append({
                "campaign_id": c["campaign_id"],
                "repo_id": c["repo_id"],
                "target_sha": c["target_sha"],
                "mode": c["mode"],
                "trigger_source": c["trigger_source"],
                "state": c["state"],
                "created_at": c["created_at"],
                "pr_number": c.get("pr_number"),
                "pr_url": c.get("pr_url"),
                "conclusion": (summary or {}).get("conclusion"),
                "defect_counts": counts,
                "runs": [{"run_id": r["run_id"], "dimension": r["dimension"],
                          "state": r["state"], "verdict": r.get("verdict")}
                         for r in runs],
            })
        return out

    async def detail(self, campaign_id: str) -> dict[str, Any] | None:
        """战役详情（API 用）：campaign + runs + defects + summary。"""
        campaign = await self._store.get_campaign(campaign_id)
        if campaign is None:
            return None
        runs = await self._store.list_campaign_runs(campaign_id)
        defects = await self._store.list_defects(campaign_id=campaign_id)
        try:
            summary = json.loads(campaign.get("summary_json") or "null")
        except json.JSONDecodeError:
            summary = None
        return {"campaign": campaign, "runs": runs, "defects": defects,
                "summary": summary}


async def _run_argv(argv: list[str], *, cwd: str,
                    timeout: float) -> tuple[int, str]:
    """线程池同步 Popen 跑复现命令（argv 数组、绝不 shell；Windows proactor
    的 create_subprocess_exec 报 WinError 5，同 SubprocessGitRunner 先例）。

    返回 (returncode, 输出尾部)。spawn 失败 → -2；超时 → -1（kill 后回收）。
    """
    def _spawn() -> tuple[int, str]:
        try:
            p = subprocess.Popen(
                argv, cwd=cwd,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except (FileNotFoundError, PermissionError, OSError) as exc:
            return -2, str(exc)[-120:]
        try:
            out, err = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            try:
                p.communicate(timeout=10)
            except Exception:  # noqa: BLE001  # kill 后回收失败无需处置
                logger.debug("evidence kill 后回收失败：%s", argv[:2])
            return -1, "evidence command timed out"
        text = ((err or b"").decode("utf-8", "replace")
                + (out or b"").decode("utf-8", "replace"))
        return p.returncode, text.strip()[-_TAIL_LEN:]

    return await asyncio.to_thread(_spawn)
