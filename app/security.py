"""共享敏感形态正则（单点定义，跨模块复用；#174）。

GitHub 凭据 token 系正则原私有于 factory/github.py（_TOKEN_RE）。#174 独立
验证发现同系裸 token（ghp_/gho_/ghu_/ghs_/ghr_/github_pat_/lsv2_ 开头、无
key= 前缀）漏过 task_manager._sanitize_activity_text 的活动文本脱敏。
task_manager 是底层持久化、factory 是上层网关——直接 import 会形成上层
依赖（且易生日环），故把形态正则下沉到本模块，供双向复用：

- app/factory/github.py::redact_secrets（异常消息脱敏，占位 ***）
- app/task_manager.py::_sanitize_activity_text（活动落库脱敏，占位 [redacted]）

本模块只承载「形态」（正则），不承载占位符——两处占位语义不同，由各调用方
自行替换。#174 编目的其余残余形态（AWS 访问键、postgres 连接串、裸 JWT、
PEM 私钥块、中文键名）属已接受边界，不在此覆盖（见 docs/DECISION_LOG.tsv
privacy-169-activity-boundary 与 issue #174 编目）。
"""
from __future__ import annotations

import re

#: GitHub 凭据 token 系：ghp_（classic PAT）/gho_（OAuth）/ghu_（user-to-server）/
#: ghs_（server-to-server）/ghr_（refresh token）、github_pat_（fine-grained PAT）、
#: lsv2_（refresh token）；本体至少 8 位字母/数字/下划线。
GITHUB_TOKEN_RE = re.compile(r"(?:gh[pousr]_|github_pat_|lsv2_)[A-Za-z0-9_]{8,}")