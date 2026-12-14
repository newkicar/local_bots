# ADR-0006 钉死 matt-pocock skills 版本：commit SHA + SKILL.md sha256 清单

## 状态
已定案（2026-12-14）

## 决策

software-factory 工厂工单（.scratch/software-factory/issues/）依赖 Matt Pocock 原版 skills
（implement / tdd / code-review / to-spec / to-tickets / software-factory 等）作为开发流程规范。
为防止 skills 内容在工单执行中途静默漂移，将版本钉死如下：

- 来源仓库：https://github.com/mattpocock/skills.git
- 安装位置：C:\Users\uida0712\.agents\skills\matt-pocock-skills（git clone，标准安装，升级即 git pull）
- 钉死 commit：dc4eb4d7e5e8c7a6720fb10d7823984ad11b49bf（main，2026-12-13）
- SKILL.md 数量：40（skills/ 目录下递归统计）

各 SKILL.md 的 sha256（相对 clone 根目录，UTF-8 小写十六进制）：

| sha256 | 路径 |
|---|---|
| 39599fabaf8433a058b77b47331b58d7c3cc09aff878335e57aaea59db7252a2 | skills/engineering/ask-matt/SKILL.md |
| 479120f48d44a2d94a22e23b0fbb3fbb492af03635ca10ea450d716ccfb6bdea | skills/engineering/code-review/SKILL.md |
| 362b0bec828219d9f4b08ca7c466164e67253bdd817359258e60d2e9c5692a8f | skills/engineering/codebase-design/SKILL.md |
| aa87b0ac245c6d1b203c4678eb34dc101af02291448780c55c5e58ccc1619bd7 | skills/engineering/diagnosing-bugs/SKILL.md |
| e841e46f5e60d4117d2c64dedbdf5c2ac12ea7429258e14791600e29371ac1e9 | skills/engineering/domain-modeling/SKILL.md |
| abc0fa7948db18b5fb0e1cc1c522ac5ff47d874e2da1e5df60619d79be11f38b | skills/engineering/grill-with-docs/SKILL.md |
| 767125174bdabbb5805369d64c9edb21f356926460fb5170b85473971cc4195a | skills/engineering/implement-spec/SKILL.md |
| 2e6b1b9c916ca2d91920353be2ee5381b6887a51c4bd5cf19671d199bb5e77bd | skills/engineering/implement/SKILL.md |
| f966ed69e56b37b8b616290a4134ce219bccb07f4f03fc05fa3e410121955533 | skills/engineering/improve-codebase-architecture/SKILL.md |
| 57658baca2e50e9cf98fdb6b74a51f2afd34b71019d516f7c5d45a51a28354b0 | skills/engineering/pr/SKILL.md |
| 46f6d37d50fc65dfc59f30723d8b4128895c009d0b8cce337af8b44d288c99d0 | skills/engineering/prototype/SKILL.md |
| 4422d07f1375712f0ecfadc05e6210bad2880f1d36eab32f62760eed344f935a | skills/engineering/research/SKILL.md |
| 76679a00d4682ecca0519ea478a29f7246555f7ac7852baeaa2a9c7379c52baa | skills/engineering/retro/SKILL.md |
| 6f0babd17a659d4ee375358c9abf600c382773225fd68bc7adf9fa1ef904bcb6 | skills/engineering/setup-matt-pocock-skills/SKILL.md |
| 95afe65b17ea9408373b76eafc4a00a7ad0262e272605e05f45e5e7a30e51cc5 | skills/engineering/tdd/SKILL.md |
| c73a2250beac0479e384f5466e834bb54ce6e30b7f8705e9999ba840d9d59b36 | skills/engineering/to-spec/SKILL.md |
| 63661ca42b9a20bb6f922f01bb96693e0c24670db0ce32f8278fa4c52a01658c | skills/engineering/to-tickets/SKILL.md |
| 797f4371a4cea1b564ecfdc7a603089acf3c023454e47ccb0b3307c62de279f8 | skills/engineering/triage/SKILL.md |
| 6ab6350ac235cdd66143a85c1ce8c698ef88ecd95810f632281101dbb121a580 | skills/engineering/wayfinder/SKILL.md |
| dbefb750eae07d9f8b05ab1084f6acfdda2752df2a6b577c46a505e2bc790164 | skills/engineering/wizard/SKILL.md |
| 740d62356a4176ec7729493730538edc93bcac981231cdb07b95cd01dc6f3e01 | skills/in-progress/chief-of-staff/SKILL.md |
| 24853e92b98dea61e5e6cdfeb929e47f98d61d9ccb21e8bb952f917d29980970 | skills/in-progress/claude-handoff/SKILL.md |
| 38ac316635d244abfdc1526edec49596f9284b36595f5a212fc5983894b6094a | skills/in-progress/loop-me/SKILL.md |
| ecbfea19719c783a249d801d756557dde0654ad1fc92df4d4d0bb1e9b0d70211 | skills/in-progress/perfect-docs/SKILL.md |
| 1be915b4f80c120cff0ebcdd1ba45177d0d144e4fddcc284b2c87d3c79b78eda | skills/in-progress/setup-ts-deep-modules/SKILL.md |
| 73d14e8c425a0b513a034f8a0e4497f33a9314e93c517530324f94dd4038a4dd | skills/in-progress/software-factory/SKILL.md |
| b23f7851987dab7828c83d42df98090ccebff586b64908ce6a5e772440214621 | skills/in-progress/writing-beats/SKILL.md |
| 3be6ffe9386ddd6de8b320c331295953995792fd65d0972aa2a28524ead73e90 | skills/in-progress/writing-fragments/SKILL.md |
| c13cbc364fbceefce654d9a4b0331113ff47efe90ce2523c2de23ecef63fefbd | skills/in-progress/writing-shape/SKILL.md |
| 12d335b84bcf984b213b527014262233f27ffa1eb807db466832ff711b96f41f | skills/misc/git-guardrails-claude-code/SKILL.md |
| 200c11163ecd56d908ec431154e4b452cd6afeb3de91e5b54434f543f0822201 | skills/misc/migrate-to-shoehorn/SKILL.md |
| de28db7a0954db55c11ba1e3cc0fd4c037bf0f5cb8313cb292e319bcce47f424 | skills/misc/scaffold-exercises/SKILL.md |
| e069e6a23069ebdba946d4dea11e5d663c10640c6b14b55c4585c81b1a256ac9 | skills/misc/setup-pre-commit/SKILL.md |
| 19e660207b447acf6ee0d600471c02e549c7aca8fb3ab38fdc2c7056aa442fc8 | skills/productivity/grill-me/SKILL.md |
| 707f369a30a7325c6d5ea5f2fa9248914ccb8e84ef9006702b6ef676304cabdd | skills/productivity/grilling/SKILL.md |
| 950279d4f91df5f3be301a51aab223158972bcceae4b92f48e6e47a9d9d606e9 | skills/productivity/handoff/SKILL.md |
| d9480a846c88bb1151947eb484bab1a8c9a84af4d9ddf1ea0f6fb7fe639cf9b3 | skills/productivity/teach/SKILL.md |
| 77825120815c21400f82e2794faf342d1d1a4ab1493be3fe061857885d26b768 | skills/productivity/to-questionnaire/SKILL.md |
| 95393f96e730b20dabc6b425515cb6292d34bd9a91859a03c2c821e24d321112 | skills/productivity/wait-what/SKILL.md |
| 1c0c4ebf2d221917591144f0ced4fe46dae13301cb3d6d93fc88ecf0dda6aed2 | skills/productivity/writing-for-agents/SKILL.md |

## 升级流程

1. cd C:\Users\uida0712\.agents\skills\matt-pocock-skills; git pull
2. 记录新 commit SHA；重新生成 40 份 SKILL.md 的 sha256 清单
3. 更新本 ADR 的钉死 commit 与清单（新增/删除/修改的 SKILL.md 逐一标注），并核对受影响工单是否仍适用
4. 工厂开发期间（T01–T17）不升级 skills；升级只允许在工单之间进行

## 理由

- 工单以 skill 名称引用流程（如 $mattpocock-skills:implement），内容漂移会改变执行语义
- sha256 清单使任何单文件改动都可被检测（比 commit SHA 更细粒度：即使上游 force-push 同 SHA 也能发现内容变化）
- 不改上游 skills（上游只读；本地安装目录独立 git 管理）

## 后果

- ADR-0006 每次 skills 升级都需人工修订；未修订前视为版本未钉死，工厂工单应暂停依赖新 skills 内容
