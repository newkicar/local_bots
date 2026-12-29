"""公共时钟单一 owner（#94 卫生批）：全库时间戳格式只此一处。

纪律：task_manager / conversations / agents.catalog / factory.store 原有
4 份私有 `_now` 定义全部归并到本模块 `now_iso()`——UTC ISO-8601 字符串
格式的 owner 唯一，跨模块私入 `_now` 清零；注入 clock 的类（TaskManager /
ResultApplier / ApprovalGate / AgentCatalog）缺省一律引本函数。
"""
from __future__ import annotations

from datetime import UTC, datetime


def now_iso() -> str:
    """当前 UTC 时间 → ISO-8601 字符串（本库唯一时间戳格式 owner）。"""
    return datetime.now(UTC).isoformat()
