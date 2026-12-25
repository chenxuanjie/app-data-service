# 项目约定

- 已完成并经用户确认验收 PostgreSQL + PowerSync + FastAPI 六类业务双向同步，客户端离线优先；版本与验证范围见 docs/releases/0.3.0.md。
- 后续从 develop 另开功能分支；备份、家庭共享、管理后台和自研同步引擎不在本轮范围。
- 不改真实 NAS、账号权限或生产数据，不自动上传或部署。
- 数据库验证必须使用真实 PostgreSQL；SQLite 不能代替。
- 每个请求/连接/锁等待必须有界。金额使用 Decimal/NUMERIC，禁止静默舍入。
- 客户端不能持有数据库账号。数据库运行角色无 DDL/超级用户权限。
- 账号与数据集隔离由服务端授权和 PostgreSQL RLS 共同验证。
- 修改程序、修复缺陷或调整测试/构建脚本后，执行 ruff check、ruff format --check、完整 pytest；数据库测试不得跳过后声称通过。仅构建、打包、导出或推送已有源码不自动追加全量测试，保留产物校验和必要启动冒烟。
- 本机固定方案：Windows PowerShell 发起命令；Ubuntu WSL 运行 Docker/PostgreSQL；Windows 项目 `.venv` 通过 `tools/run_checks.py` 运行 ruff/pytest。预检失败先报告原因，不自动切到 WSL 跑测试或临时安装另一套依赖。
- 长任务采用宽松预算：pytest 2 小时、单镜像构建 4 小时、导入/导出 1 小时；外层包装器和 WSL 租约不能先到期。不因几分钟无输出取消任务。连接、锁等待及生产请求仍使用各自独立的有界预算。
- 普通开发不自动提交 Git；用户于 2026-10-21 要求正式交付前提交，后续正式发布请求包含本次交付必要的相关提交。采用中文 Conventional Commits，不夹带其他任务；修改约束本身不授权提交已有业务改动。
- 按 [Git Flow 约定](docs/git-flow.md) 开发：main 保留发布版本，develop 集成，feature/* 承载阶段工作；未验收功能不合入 main。

## 正式 Docker 交付

- 群晖 `postgresql-database` 项目的本地 Compose 维护规则见 [群晖 Compose 约定](deploy/synology/AGENTS.md)。
- 群晖开发和交付固定维护两份 Compose：`.local/nas/postgresql-database.base.compose.yml` 对应 `postgresql-database`（PostgreSQL、PowerSync）；`.local/nas/postgresql-database.api.compose.yml` 对应 `postgresql-database-api`（单个 API 容器，按用户 2026-12-04 的选择先迁移再启动 FastAPI）。在这两份文件就地更新，保持既有项目、卷、网络与凭据；原合并 Compose 仅供核对和回退。
- API 代码更新沿用 API Compose 和 `:nas` 镜像渠道；新增或调整同步表/规则时，必须同时更新基础 Compose 中 PowerSync 的 `POWERSYNC_CONFIG_B64`，验证后仅重建对应服务。数据库迁移先于依赖新表的同步规则生效，不能把更新 API 镜像视为自动更新 PowerSync 规则；镜像版本未变化时不升级 PostgreSQL/PowerSync 镜像。
- GHCR 只发布 `ghcr.io/chenxuanjie/app-data-service:nas`。任意分支推送（忽略文档/测试）、`api-nas-v*` 标签或手动 `workflow_dispatch` 默认走 `publish-nas`（PR 与手动 `build` 仅验证不推送），经容器冒烟校验后推送 `:nas` 并上传 `api-ghcr-deployment` 交付附件，用镜像摘要与 Git 提交追溯，详见 [GHCR 交付约定](docs/ghcr.md)。

- 按 [提交后构建与交付](C:/Users/win10/.codex/skills/flutter-release-publisher/references/committed-delivery.md) 执行 source gate：先确定版本并提交业务代码、迁移、同步规则、公开配置模板与构建脚本，再从干净工作区构建并验证。
- 推送前检查原提交、源码状态及分包/配套 Compose 的摘要。源码、版本或规则变化后必须提交并重建；不得将现有 dirty 测试镜像补提交或改标签后当作正式包。
- 本地实验允许 dirty，必须标明未提交和测试用途；现有 0.2.0 dirty 包不满足正式交付门禁。秘密、实际私有 Compose、数据库数据和构建产物不入 Git。
- Git commit、Git push、上传和 NAS 部署按各自授权执行；不为通过门禁把未验收功能合入 main。
