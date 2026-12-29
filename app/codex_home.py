"""用户级 CODEX_HOME 单点解析（#95）：全仓唯一 CODEX_HOME 环境变量读取点。

历史分裂脑：发现面（app/agents/codex_discovery.py）带 expanduser()，执行面
（app/adapters/codex.py::_prepare_thread_home）不带；用户设
CODEX_HOME=~/某目录 时两面指向不同目录——发现到的 agent 执行时不可见（或
反之），无报错，静默分歧。本模块收口为单点，统一规范化：

- 未设置或空串 → 回退 ~/.codex（Path.home() 基准，本身即绝对路径，不再
  resolve，缺省形态两面与历史行为逐字节一致）；
- ``~`` 形态 → expanduser() 展开到用户主目录；
- 相对路径 → resolve() 锚到调用进程 CWD。与 codex.py::_thread_home 对任务级
  CODEX_HOME 的处理同理：相对路径否则会被子进程按任务 workspace CWD 误解析；
  resolve() 同时折叠 ``..`` 并规范化盘符大小写，两面结果可直接比较。

落点纪律：
- 只依赖 stdlib，app.agents 与 app.adapters 均可合法 import（无跨包耦合、
  无循环、不触 import-linter 引擎内部包禁令）；
- 不落 Settings：CODEX_HOME 非 LD_ 前缀配置项，且必须逐次调用解析（测试以
  monkeypatch 改 env 验证三口径）；get_settings() 为 lru_cache 单例，会把
  值冻结在首次加载；
- 任务级 CODEX_HOME（codex_home_root/<task_id> 子进程 env 注入，#17）是任务
  隔离存储，与本模块无关，不在本单范围。
"""
from __future__ import annotations

import os
from pathlib import Path


def resolve_codex_home() -> Path:
    """解析用户级 CODEX_HOME → 绝对路径；未设置/空串回退 ~/.codex。

    全仓唯一 CODEX_HOME 环境变量读取点（验收 grep 仅此一处命中）。
    发现面与执行面必须经本函数，禁止各自再解析（#95 分裂脑教训）。
    """
    env = os.environ.get("CODEX_HOME")
    if env:
        return Path(env).expanduser().resolve()
    return Path.home() / ".codex"
