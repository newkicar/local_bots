"""#70 蜂群测试战役——维度 / 严重度 / 配置 / 工作单模板（纯数据与纯函数）。

设计（issue #70 共识 19 条）：
- 7 个维度：默认开 4（功能正确性 / 边界条件 / 异常与恢复 / 回归验证）；
  并发与资源 / 集成验证 / 性能验证默认关、按仓库 opt-in（共识 5/6）。
- 性能 / 并发维度默认只判「风险」（共识 13：连续稳定复现才升级确认，
  单战役内不做自动升级）。
- 边界 / 异常维度的工作单带对抗性思维提示（共识 10）。
- 机器门禁路径白名单：测试 agent 只可写测试路径 + 报告目录
  （.swarm-test/），越界判该 run 无效（共识 11，仿身份门禁，不靠提示词）。
- 配置每仓库持久化（factory_testing_config 表）、热生效（每次战役创建 /
  派发重读，仿 feature_flags 模式）；缺省值即本模块 DEFAULT_TESTING_CONFIG。
- 工作单模板 test_instruction()：按维度生成，禁改业务源码、禁降测试标准。
"""
from __future__ import annotations

import json
import re
from typing import Any

#: 全部维度（顺序即 fan-out 顺序）
DIMENSIONS: tuple[str, ...] = (
    "functional",    # 功能正确性
    "boundary",      # 边界条件
    "exception",     # 异常与恢复
    "regression",    # 回归验证
    "concurrency",   # 并发与资源（opt-in）
    "integration",   # 集成验证（opt-in）
    "performance",   # 性能验证（opt-in）
)

#: 维度中文标签（面板 / 工作单用）
DIMENSION_LABELS: dict[str, str] = {
    "functional": "功能正确性",
    "boundary": "边界条件",
    "exception": "异常与恢复",
    "regression": "回归验证",
    "concurrency": "并发与资源",
    "integration": "集成验证",
    "performance": "性能验证",
}

#: 默认开启维度（共识 5）；其余默认关、按仓库 opt-in（共识 6）
DEFAULT_ON_DIMENSIONS: frozenset[str] = frozenset(
    {"functional", "boundary", "exception", "regression"})

#: 默认只判风险的维度（共识 13：性能/并发噪声大，连续稳定复现才升级确认）
RISK_ONLY_DIMENSIONS: frozenset[str] = frozenset({"performance", "concurrency"})

#: 工作单带对抗性思维提示的维度（共识 10）
ADVERSARIAL_DIMENSIONS: frozenset[str] = frozenset({"boundary", "exception"})

#: 严重度（降序排列）与排序权重
SEVERITIES: tuple[str, ...] = ("CRITICAL", "HIGH", "MEDIUM", "LOW")
_SEVERITY_RANK: dict[str, int] = {s: i for i, s in enumerate(SEVERITIES)}

#: 缺陷三分类（共识 15：确认 / 风险 / 环境）
CLASSIFICATIONS: tuple[str, ...] = ("confirmed", "risk", "environment")

#: 战役模式：当前仅「全面评估」（共识：周期模式暂不做；新模式在此扩展）
MODES: tuple[str, ...] = ("full",)
DEFAULT_MODE: str = "full"

#: 工作单默认用例预算（共识：工作单模板参数；配置 case_budget 可覆盖）
DEFAULT_CASE_BUDGET: int = 40

#: 测试路径白名单（diff 范围门禁）：目录前缀 + 文件名形态
TEST_DIR_PREFIXES: tuple[str, ...] = ("tests/", "test/")
TEST_FILE_PREFIXES: tuple[str, ...] = ("test_",)
TEST_FILE_SUFFIXES: tuple[str, ...] = ("_test.py",)
TEST_SPECIAL_FILENAMES: frozenset[str] = frozenset({"conftest.py"})

#: 报告目录（工作单指定结构化报告落点；门禁放行但不出现在 tests-only PR）
REPORT_DIR_PREFIX: str = ".swarm-test/"

#: 目标 SHA 形态（7..40 位十六进制）
SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")

#: 每仓库测试配置缺省（持久化前与存量库合并的基线；热生效）
DEFAULT_TESTING_CONFIG: dict[str, Any] = {
    # 触发：合并后审计默认开、每仓库可关（共识 1）
    "post_merge_audit": True,
    # 合并前门禁默认关（共识 3）；打开时仅确认 CRITICAL 阻断、HIGH 警告
    "pre_merge_gate": False,
    # 确认缺陷自动建 issue 默认开（共识 17）
    "externalize": True,
    # 测试流独立滚动上限（共识 8：默认 2，不与开发流共享额度）
    "concurrency": 2,
    # 默认模式（共识：全面评估）
    "default_mode": DEFAULT_MODE,
    # 维度开关（默认 4 开 3 关）
    "dimensions": {d: d in DEFAULT_ON_DIMENSIONS for d in DIMENSIONS},
    # 用例预算（工作单参数；缺省 DEFAULT_CASE_BUDGET）
    "case_budget": DEFAULT_CASE_BUDGET,
}

#: 配置补丁可改键（未知键拒绝，防配置漂移）
_CONFIG_BOOL_KEYS = ("post_merge_audit", "pre_merge_gate", "externalize")


def default_testing_config() -> dict[str, Any]:
    """缺省配置的深拷贝（每次调用独立，防共享可变状态）。"""
    return json.loads(json.dumps(DEFAULT_TESTING_CONFIG))


def merge_testing_config(stored: dict[str, Any] | None) -> dict[str, Any]:
    """存量配置与缺省合并（缺省兜底；存量优先；维度表逐维合并）。"""
    merged = default_testing_config()
    if not isinstance(stored, dict):
        return merged
    for key in _CONFIG_BOOL_KEYS:
        if isinstance(stored.get(key), bool):
            merged[key] = stored[key]
    if isinstance(stored.get("concurrency"), int) and not isinstance(
            stored.get("concurrency"), bool):
        merged["concurrency"] = max(1, min(8, stored["concurrency"]))
    if stored.get("default_mode") in MODES:
        merged["default_mode"] = stored["default_mode"]
    if isinstance(stored.get("case_budget"), int) and not isinstance(
            stored.get("case_budget"), bool):
        merged["case_budget"] = max(1, min(500, stored["case_budget"]))
    dims = stored.get("dimensions")
    if isinstance(dims, dict):
        for d in DIMENSIONS:
            if isinstance(dims.get(d), bool):
                merged["dimensions"][d] = dims[d]
    return merged


def _v_bounded_int(key: str, value: Any, lo: int, hi: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{key} 必须为整数")
    if not lo <= value <= hi:
        raise ValueError(f"{key} 需在 {lo}..{hi} 之间")
    return value


def _v_mode(key: str, value: Any) -> str:
    if value not in MODES:
        raise ValueError(
            f"default_mode 非法：{value!r}（可选 {'/'.join(MODES)}）")
    return value


def _v_dimensions(key: str, value: Any) -> dict[str, bool]:
    if not isinstance(value, dict):
        raise TypeError("dimensions 必须为对象（维度 → 布尔）")
    dims: dict[str, bool] = {}
    for d, flag in value.items():
        if d not in DIMENSIONS:
            raise ValueError(f"未知维度：{d!r}")
        if not isinstance(flag, bool):
            raise TypeError(f"维度 {d} 开关必须为布尔")
        dims[d] = flag
    return dims


def _validate_config_value(key: str, value: Any) -> Any:
    """单键校验分发（未知键 → ValueError；类型错 → TypeError/ValueError）。"""
    if key in _CONFIG_BOOL_KEYS:
        if not isinstance(value, bool):
            raise ValueError(f"配置键 {key} 必须为布尔")
        return value
    if key == "concurrency":
        return _v_bounded_int(key, value, 1, 8)
    if key == "case_budget":
        return _v_bounded_int(key, value, 1, 500)
    if key == "default_mode":
        return _v_mode(key, value)
    if key == "dimensions":
        return _v_dimensions(key, value)
    raise ValueError(f"未知配置键：{key!r}")


def validate_config_patch(patch: Any) -> dict[str, Any]:
    """校验配置补丁（端点 422 映射）：只接受已知键与合法值，返回净化补丁。"""
    if not isinstance(patch, dict):
        raise TypeError("配置补丁必须为对象")
    return {key: _validate_config_value(key, value)
            for key, value in patch.items()}


def normalize_rel_path(path: str) -> str:
    """路径归一：反斜杠 → 正斜杠、去前导 ./、去首尾空白（git diff 输出恒为正斜杠）。"""
    p = (path or "").strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def is_test_path(path: str) -> bool:
    """diff 范围门禁：是否测试路径（目录前缀 / 测试文件形态 / conftest）。"""
    p = normalize_rel_path(path)
    if not p:
        return False
    if p.startswith(TEST_DIR_PREFIXES):
        return True
    name = p.rsplit("/", 1)[-1]
    if name in TEST_SPECIAL_FILENAMES:
        return True
    return (name.startswith(TEST_FILE_PREFIXES)
            or name.endswith(TEST_FILE_SUFFIXES)) and name.endswith(".py")


def is_report_path(path: str) -> bool:
    """报告目录（.swarm-test/）：门禁放行，但不得进入 tests-only PR。"""
    return normalize_rel_path(path).startswith(REPORT_DIR_PREFIX)


def diff_scope_violations(files: list[str]) -> list[str]:
    """diff 范围门禁纯函数：返回越界文件（非测试路径且非报告目录）。"""
    return [f for f in files
            if not is_test_path(f) and not is_report_path(f)]


def extract_test_files(files: list[str]) -> list[str]:
    """从 diff 文件集合提取测试代码文件（报告目录排除；保序去重）。"""
    seen: dict[str, None] = {}
    for f in files:
        p = normalize_rel_path(f)
        if is_test_path(p):
            seen.setdefault(p, None)
    return list(seen)


def severity_rank(severity: str | None) -> int:
    """严重度排序权重（未知排最后，保守不夸大）。"""
    return _SEVERITY_RANK.get((severity or "").upper(), len(SEVERITIES))


def parse_report(text: str | None) -> tuple[dict[str, Any] | None, str | None]:
    """解析 tester 结构化报告：返回 (report, 错误原因)。

    最小 schema：dimension / counts / defects 三键必需（缺陷字段缺失按
    证据规则自然降级，不在此处拒绝）；JSON 非法 → (None, 原因)。
    """
    if text is None or not text.strip():
        return None, "报告缺失或为空"
    try:
        report = json.loads(text)
    except json.JSONDecodeError as exc:
        return None, f"报告 JSON 非法：{exc.msg}"
    if not isinstance(report, dict):
        return None, "报告必须为 JSON 对象"
    for key in ("dimension", "counts", "defects"):
        if key not in report:
            return None, f"报告缺少必需键：{key}"
    if not isinstance(report.get("defects"), list):
        return None, "报告 defects 必须为数组"
    return report, None


def test_instruction(*, repo_id: str, campaign_id: str, run_id: str,
                     dimension: str, sha: str, worktree_path: str,
                     branch: str, mode: str, budget: int,
                     report_rel_path: str) -> str:
    """Tester 工作单模板（共识 7/10：按维度生成；边界/异常带对抗性思维）。

    纪律全部写进工作单（执行面仍有机器门禁兜底：diff 范围 + 证据复跑，
    不靠提示词保安全——提示词只负责产出质量）。
    """
    label = DIMENSION_LABELS.get(dimension, dimension)
    lines = [
        f"蜂群测试战役工作单（campaign {campaign_id} / run {run_id}）：",
        (f"1. 角色：{repo_id} 蜂群测试 Tester，维度「{label}」（{dimension}），"
         f"模式「{mode}」。目标 commit 已钉死为 {sha}（基线不可移动，"
         "不 pull、不切分支、不改基线）。"),
        (f"2. 只在 {worktree_path}（分支 {branch}）内工作：不 push、不开 PR、"
         "不碰凭据 / .env / CI 配置。"),
        ("3. 只允许写测试代码（tests/、test/ 目录或 test_*.py、*_test.py、"
         "conftest.py）与报告文件；严禁修改业务源码、严禁降低测试标准"
         "（不许跳过用例、不许弱化断言、不许 mock 掉被测行为）。"
         "越界改动会被机器门禁判该 run 无效。"),
        f"4. 用例预算：本维度建议不超过 {budget} 个用例（宁少而深，勿多而浅）。",
        "5. 编写测试并实际运行（在本 worktree 内执行，记录真实结果），"
        "覆盖本维度的目标面；"
        + ("本维度要求对抗性思维：主动构造极端输入、竞态、故障注入与恢复路径，"
           "站在破坏者角度证伪。 " if dimension in ADVERSARIAL_DIMENSIONS else "")
        + "发现缺陷必须附复现步骤与证据（命令 + 输出摘录），无证据的缺陷会被"
        "机器降级为待验证风险。",
        (f"6. 完成后把结构化报告写入 {worktree_path}/{report_rel_path}"
         "（JSON，UTF-8），schema："
         '{"dimension": "' + dimension + '", "target_sha": "' + sha[:12] + '", '
         '"mode": "' + mode + '", "coverage": "覆盖范围简述", '
         '"counts": {"total": 0, "passed": 0, "failed": 0, "skipped": 0}, '
         '"defects": [{"severity": "CRITICAL|HIGH|MEDIUM|LOW", "title": "缺陷标题", '
         '"expected": "预期", "actual": "实际", "reproduction": "复现步骤", '
         '"evidence": "证据（命令+输出摘录）", "fix_direction": "修复方向", '
         '"root_cause": "根因简述", "suspected_environment": false}], '
         '"uncovered": [{"area": "未覆盖区域", "reason": "原因"}], '
         '"test_code": {"paths": ["tests/..."], "command": "执行命令（人类可读）", '
         '"command_argv": ["python", "-m", "pytest", "tests/..."]}, '
         '"summary": "一段话结论"}'),
        ("7. 完成后本地 commit 全部改动（测试代码 + 报告），"
         "Conventional Commits + 中文描述（例：test(swarm): 边界条件维度测试战役）。"),
    ]
    return "\n".join(lines)
