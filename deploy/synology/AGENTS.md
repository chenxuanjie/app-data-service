# 群晖 Compose 维护约定

- 群晖基础项目沿用 `postgresql-database`，本机维护文件为 `.local/nas/postgresql-database.base.compose.yml`，包含 PostgreSQL 和 PowerSync。
- 群晖 API 项目名为 `postgresql-database-api`，本机维护文件为 `.local/nas/postgresql-database.api.compose.yml`，包含 FastAPI 和 maintenance profile 下的一次性 migrate 服务。
- 在本仓库主工作区就地维护以上两份文件。原 `.local/nas/postgresql-database.compose.yml` 用于首次切换前核对和回退。其他交付文件和测试 Compose 只用于查阅。若 NAS 上有本地未收录的改动，先比较并保留实际生效的设置。
- API 日常更新使用 `ghcr.io/chenxuanjie/app-data-service:nas` 和 `pull_policy: always`。保留现有项目名、数据卷、挂载、网络和账号配置。需要改动这些配置时，按用户授权的范围处理。
- PowerSync 沿用基础 Compose 中固定的上游镜像。当前同步规则嵌在 `services.powersync.environment.POWERSYNC_CONFIG_B64` 的 `sync_config.content` 中；规则变更必须更新这份基础 Compose。只改同步规则时保留编码配置中的数据库连接、签名认证及其他参数，按需仅重建 PowerSync 服务。若规则依赖新表，先确认 API 数据库迁移成功。
- 完整 Compose 含私有配置，由 `.local/` 的 Git 忽略规则保护。验证时使用 `docker compose config --quiet`，不要在日志或聊天中输出完整 YAML、凭据或展开后的配置。

## 从现有项目切换

1. 保存群晖当前项目的 YAML 和数据库备份，确认 PostgreSQL 健康。用 `docker network inspect postgresql-database_default --format '{{.Name}}'` 和 `docker volume inspect postgresql-database_board_library_data postgresql-database_app_release_data_board_game_agent --format '{{.Name}}'` 核对三项资源。若名称不同，按旧 API 容器的实际挂载和网络更新两份文件再切换。
2. 在现有项目中停掉并移除旧的 `api` 容器，使宿主端口 `18280` 可重新绑定。终端用 `docker compose -p postgresql-database -f <旧项目YAML路径> rm -s -f api`。保留数据卷、PostgreSQL、PowerSync 和默认网络。此时 API 有短暂停机。
3. 将基础 Compose 应用到原 `postgresql-database` 项目。保留原项目目录和数据库挂载，确认 PostgreSQL 健康。另建 `postgresql-database-api` 项目，选用单独的项目目录并导入 API Compose。API 加入原 `postgresql-database_default` 网络并挂载原数据卷。原网络中的 `postgres`、`powersync` 和 `api` 服务名继续可用。
4. 用配套 deploy-api.sh 执行并删除一次性迁移容器，等待 API 健康检查通过，检查 PowerSync 健康状态和客户端同步。仅在新环境首装时按 PostgreSQL、API、PowerSync 的顺序启动，API 需要预先存在的两个数据卷。

之后更新 API 时，把 deploy-api.sh 放到 API Compose 旁并执行 sh deploy-api.sh。脚本先拉取 api/migrate 同版本镜像，通过 docker compose run --rm -T --no-deps migrate 完成迁移与登记，成功后先 stop api、rm api，再 up api，以正式名称创建新容器，保留数据卷。迁移容器结束后删除，日志和失败退出码由脚本保留。API 环境不包含迁移凭据。同步规则变化时，另行更新基础 Compose 并按服务范围应用 PowerSync 配置；不重建 PostgreSQL。需回退项目布局时，先停止并移除新项目的 API 容器，再把保存的原 YAML 应用回原项目，继续使用原数据卷。数据库迁移的回退按数据库备份方案处理。
