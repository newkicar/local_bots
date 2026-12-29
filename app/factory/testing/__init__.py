"""#70 蜂群测试战役子系统（FactoryScheduler 的兄弟模块）。

- models：维度 / 严重度 / 三分类 / 配置缺省与校验 / 工作单模板（纯函数）
- gates：机器门禁与协调者汇总纯函数（diff 范围 / 证据命令 / 分类 / 去重）
- identities：coordinator / tester:<dimension> 身份（仿 captain 模式登记）
- campaign：CampaignOrchestrator 编排器（fan-out / 门禁 / 汇总 / 外化 / PR）

复用工厂冻结模块：FactoryStore（台账）/ GitHubGateway（gh 唯一出口）/
WorktreeManager（钉 SHA 独立 worktree）/ TaskManager（异步任务面）。
"""
