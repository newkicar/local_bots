"""#164 flaky 治理验证：tests/test_lifespan_guard.py 连续 20 次单跑，记录每次结果。

用法（worktree 内）：python evidence/pr-164/guard_loop.py
输出：evidence/pr-164/guard_loop_results.txt（逐次结果 + 汇总）。
注意：结果直接写证据目录（不写 tests/tmp_workspace/——conftest 会话级清理会
在每次 pytest 会话启动时清空该目录，放那里会被下一轮 pytest 清掉）。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

N = 20
HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OUT = HERE / "guard_loop_results.txt"
PYTEST = [sys.executable, "-m", "pytest", "tests/test_lifespan_guard.py", "-q", "-p", "no:cacheprovider"]

lines = []
fails = 0
for i in range(1, N + 1):
    r = subprocess.run(PYTEST, check=False, capture_output=True, text=True, cwd=ROOT)
    last = [ln for ln in r.stdout.strip().splitlines() if ln.strip()][-1]
    lines.append(f"run {i:02d}: exit={r.returncode} | {last}")
    if r.returncode != 0:
        fails += 1
        lines.append(r.stdout[-2000:])

lines.append(f"SUMMARY: {N - fails}/{N} runs passed, {fails} failed")
OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
print("\n".join(lines))
