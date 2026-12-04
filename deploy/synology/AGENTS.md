# 群晖 Compose 维护约定

- 群晖基础项目沿用 `postgresql-database`，本机维护文件为 `.local/nas/postgresql-database.base.compose.yml`，包含 PostgreSQL 和 PowerSync。
- 群晖 API 项目名为 `postgresql-database-api`，本机维护文件为 `.local/nas/postgresql-database.api.compose.yml`。用户于 2026-12-04 改回单容器方案，使用 `app-data serve` 先迁移再启动 FastAPI，不再创建 migrate 服务或提供外部部署脚本。
- 在本仓库主工作区就地维护以上两份文件。原 `.local/nas/postgresql-database.compose.yml` 用于首次切换前核对和回退。其他交付文件和测试 Compose 只用于查阅。若 NAS 上有本地未收录的改动，先比较并保留实际生效的设置。
- API 日常更新使用 `ghcr.io/chenxuanjie/app-data-service:nas` 和 `pull_policy: always`。保留现有项目名、数据卷、挂载、网络和账号配置。需要改动这些配置时，按用户授权的范围处理。
- PowerSync 沿用基础 Compose 中固定的上游镜像。当前同步规则嵌在 `services.powersync.environment.POWERSYNC_CONFIG_B64` 的 `sync_config.content` 中；规则变更必须更新这份基础 Compose。只改同步规则时保留编码配置中的数据库连接、签名认证及其他参数，按需仅重建 PowerSync 服务。若规则依赖新表，先确认 API 数据库迁移成功。
- 完整 Compose 含私有配置，由 `.local/` 的 Git 忽略规则保护。验证时使用 `docker compose config --quiet`，不要在日志或聊天中输出完整 YAML、凭据或展开后的配置。

## 从现有项目切换

1. 保存群晖当前项目的 YAML 和数据库备份，确认 PostgreSQL 健康。用 `docker network inspect postgresql-database_default --format '{{.Name}}'` 和 `docker volume inspect postgresql-database_board_library_data postgresql-database_app_release_data_board_game_agent --format '{{.Name}}'` 核对三项资源。若名称不同，按旧 API 容器的实际挂载和网络更新两份文件再切换。
2. 在现有项目中停掉并移除旧的 `api` 容器，使宿主端口 `18280` 可重新绑定。终端用 `docker compose -p postgresql-database -f <旧项目YAML路径> rm -s -f api`。保留数据卷、PostgreSQL、PowerSync 和默认网络。此时 API 有短暂停机。
3. 将基础 Compose 应用到原 `postgresql-database` 项目。保留原项目目录和数据库挂载，确认 PostgreSQL 健康。另建 `postgresql-database-api` 项目，选用单独的项目目录并导入 API Compose。API 加入原 `postgresql-database_default` 网络并挂载原数据卷。原网络中的 `postgres`、`powersync` 和 `api` 服务名继续可用。
4. 构建并启动 API 项目，等待 API 健康检查通过，检查 PowerSync 健康状态和客户端同步。仅在新环境首装时按 PostgreSQL、API、PowerSync 的顺序启动，API 需要预先存在的两个数据卷。

之后更新 API 时，在群晖移除旧 API 项目容器并保留镜像、外部网络和数据卷，再构建、启动。单纯停止后重建仍会触发 Compose 的临时命名，已知群晖版本可能错误保留临时名称。`app-data serve` 在同一容器内使用迁移账号执行数据库迁移与应用登记，连接暂时失败时持续重试，每次连接和 SQL 等待仍有独立超时；认证、配置或迁移 SQL 错误明确失败，禁止继续启动 API。迁移成功后移除进程环境中的迁移凭据，通过 exec 运行单 worker Uvicorn；API 工厂阶段同样等待数据库暂时恢复。Compose/容器配置本身仍包含迁移 URL，运行数据库账号保持无 DDL 权限。同步规则变化时，另行更新基础 Compose 并按服务范围应用 PowerSync 配置；不重建 PostgreSQL。数据库迁移的回退按数据库备份方案处理。
