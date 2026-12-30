## 改动与验收条件

- 改动原因：
- 可观察的通过条件：

## 验证

- `python scripts/check.py --fast` 结果：
- 全量测试结果（涉及行为改动时）：
- CI 证据产物或本地证据路径：（填 `evidence/pr-<issue编号>/`；CI 证据门禁自动校验，生成与自验命令链见 AGENTS.md「PR 证据生成与自验」）
- 独立复核人及复跑结果：

## 规则与例外

- 关联的规则 ID、历史问题或回归用例：
- 同类错误是否已记入 `docs/agent-mistakes.md`：
- 临时例外的原因、批准人和到期时间：（走例外通道时须同时提交 `evidence/exception.json`：`{"reason", "approver", "expires_at": "YYYY-MM-DD"}`，CI 机器校验该标记，合格放行并打印警告，过期失效）
