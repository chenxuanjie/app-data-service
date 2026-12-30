# 桌游业务模块：公开资料与私人同步

2026-10-26，`feature/board-game-business` 开发源码；没有构建新镜像、上传或改动 NAS。账号仍使用公共核心，Zheri 客户端未修改。新增业务均属于 `modules/board_game_agent/`，安装其他应用不需要在认证核心增加业务分支。

## 表和接口

迁移 `0012_board_game_business` 只新增桌游表，不转换或清理旧资料。

- 私人表：`favorites`、`recent_games`、`preferences`、`conversations`、`messages`、`votes`。按 `dataset_id` 归属，RLS 同时检查应用启用状态、固定应用和成员权限；运行角色无 DDL 和硬删除权限。
- 社区表：`comments`、`comment_likes`、`mutation_receipts`。写入者由验证后的 Actor 决定；请求不能指定用户身份或发布昵称。公开作者 ID 是桌游应用的假名 ID，不公开全局账号 ID。
- 六个私人流加入 publication 和生成配置，只使用签名 `app_id`、用户及数据集成员条件。评论不是私人流，不将其他人的收藏、偏好或聊天复制到设备。

路径前缀为 `/v1/apps/board_game_agent`：

| 接口 | 身份与用途 |
| --- | --- |
| GET `/catalog`、`/catalog/changes` | 匿名读取 SQL 发布的资料目录及增量 |
| GET/HEAD `/catalog/resources/{id}/content` | 匿名读取已发布的图片或文档，支持摘要及 Range |
| POST `/sync/upload` | 登录，`dataset_id` 与类型化 mutations；记录 ID、字段和应用须匹配 |
| GET `/community/comments/{game}` | 匿名可读，登录时附本人点赞状态；时间＋ID 游标分页 |
| POST `/community/commands` | 登录，发布、编辑、删除和投票。编辑与删除需要作者身份 |
| GET `/community/players` | 登录，按游戏 `game`、主楼 `root` 和昵称关键字 `q` 查询。返回本人的公开昵称和最多 50 位其他桌游个人空间用户，优先同楼、同游戏 |
| POST `/community/players/me` | 旧版兼容，设置 `nickname`，最多 40 字符。空字符串实际退出目录 |
| GET `/community/comments/{game}/locate/{comment_id}` | 登录，返回目标主楼、仍可见的父回复及目标回复，不依赖列表分页 |
| POST `/community/notifications/read` | 登录，按 `ids` 幂等标记本人已读，每批 1 至 500 个 UUID |
| GET `/community/statistics` | 公开汇总；登录时仅额外返回本人的选择，便于客户端避免重复计数 |
| POST `/community/sync-credentials` | 匿名，5 分钟的公共 PowerSync 凭据，仅同步每游戏版本；不能用于私人读取或写入 |

命令/修改 ID 在账号和应用内唯一。同 ID 同内容返回原回执，不同内容返回 409。私人普通记录按服务端接受顺序覆盖；偏好 `changed_fields` 合并明确修改的字段，避免离线旧默认值覆盖另一设备的修改。删除是墓碑。单请求最多 100 条且受 512 KiB 请求体、锁和语句超时约束；桌游客户端按单条有界记录上传。

评论命令重放兼容旧版发布、删除和点赞回执。旧版 `like/active` 对应新版 `vote` 的 0 或 1。新旧字段混用会被拒绝，点踩、剧透、提及和附图请求不能匹配旧回执。

评论图片每进程同时处理 1 张，单次最多 10 MiB、静态图最多 2400 万像素。动图最多 60 帧、单帧最多 400 万像素、累计最多 2400 万像素。超过预算会拒绝整张图片，避免静默截断。

评论时间由服务器生成；每账号最新的带评分根评论参与平均分，删除该评论不会恢复旧评分。点赞表达目标开/关状态。公开响应不返回私人数据集、内部用户 ID 或凭据；含本人状态的响应禁止缓存。

## 评论互动与个人同步

迁移 `0035_board_player_directory` 以 `core.personal_spaces` 中的 `board_game_agent` 个人空间为准，回填并自动维护 `players`。新用户建空间后即可被其他登录桌友提及。桌游资料昵称优先，未设置或已删除时使用账号展示名，最后回退为「玩家」。名录合并空白，将半角 @ 替换成全角，最多保留 40 个 Unicode 码点。仅在提交后按新昵称搜索。原评论、提及和已发送的通知保留原名。

旧版关闭发现会直接删行，迁移前无法区分主动关闭与从未设置，回填将包含两类用户。上线前须公告这项变化及账号展示名的使用范围。迁移后旧版仍可退出，改名或重新登录不会自动重新加入，旧版重新设置可恢复。注销桌游个人空间时移除名录记录。名录不加入个人同步流，部署顺序为数据库迁移、API、新版客户端。

发布和编辑可以携带 `mentions` 数组，最多 5 项。每项包含 `author_id`、`nickname` 和 `start`。偏移量按去除首尾空白后正文的 Unicode 码点计算，从零开始指向 `@`。服务端校验文本、目录身份和范围，保留编辑前已存在的昵称快照。普通文本不会自动提及。

评论事务向直接父评论作者和新增提及对象发出提醒。同一评论和收件人唯一，回复优先，自己和投票不触发。编辑同步更新摘要，剧透摘要留空，移除提及或删除评论会撤销对应提醒。新提醒到达时清理该收件人已读超过 90 天的记录。

先应用迁移再更新 PowerSync 配置。`board_private_notifications` 仅读取当前应用和收件人匹配的提醒，排除公共凭据，不下发内部用户 ID。通知不加入 `PERSONAL` 上传实体，已读只通过接口写入。使用 `tools/run_sync_probe.py --board-flutter <flutter路径>` 在隔离环境验证双设备、跨账号及公共流隔离。

## 安卓后台互动提醒

`POST /community/notifications/grant` 仅接受有效登录会话，返回独立受众、最长 30 天的授权。后台用该授权访问 `POST /community/notifications/sync-credentials`，每次核验原会话，签发五分钟的 `sync_scope=notify` 令牌。退出时原会话撤销后不能续签，已签发的短期令牌最长仍有效五分钟。两类令牌均不能调用普通业务 API。

部署时同步更新 PowerSync 的 `board_unread_notifications`。它只返回本人未读提醒，与主应用个人流和公共流隔离，不需要数据库迁移。客户端的本地退出操作会清空内存授权并取消通知。

## 资料发布入口（2026-10-27 更新）

新资料改用 [SQL 资料库与统一发布服务](library-catalog.md)：只读预览 → 类型化 SQL 草稿与内容寻址文件存储 → 原子发布。使用 `board-plan-library`、`board-import-library`、`board-publish-library --batch` 三条维护命令；旧的 `--source --destination` 快照生成实现已移除。

默认 4 MiB 内原件还保存为 SQL 原文/文本/JSON，缺失和未知附加字段保留并警告。已完成的一次性导入不在正常 API 启动时重新执行；维护导入和发布命令保留，具体配置和重启行为见上述协议。

客户端通过 `/catalog` 查询 SQL 发布资料；旧 `/library` 只读接口和快照配置已移除，不提供回退。原始资料和历史状态的保留、维护连接要求及 `library_store` 挂载配置见上述专项说明。

## 配置与下一次部署

在已有 `APP_DATA_APPLICATIONS` 中为桌游配置已发布资料卷和安装包卷：

```json
{"board_game_agent":{"public_file_roots":{"library_store":"/data/board-library","releases":"/data/app-releases"}}}
```

上述仅为配置形状，不应覆盖完整私有 Compose。保留已发布资料卷、安装包卷、数据库、签名、应用配置及 DSM 身份命名空间；不要重新导入或清空数据。部署须配套新 API 镜像、当前迁移及 PowerSync 规则。API 仍是纯 API 镜像，不包含 Zheri 网页。

Web 浏览器仍需要自己的 `/api/` 转发及 SQLite Worker 静态资源/响应头；用户已暂缓该部署问题，本轮不增加旧网关兼容。Loomex 模型服务、旧部署最终移除和实际设备验收不在阶段 2、3 的完成声明内。

## 账号 Loomex Agent

AG-UI 的 `options.assistant_scope` 默认值为 `game`，旧客户端沿用单游戏权限。通用助手传 `global`，可同时传 `edition_id`。当 `APP_DATA_AI_WEB_SEARCH_ENABLED` 开启且回答模式为 `smart_supplement` 时，通用助手可调用 `general_web_search` 搜索任意公开话题，每轮至多三次。`force_web_search=true` 用于本轮明确请求优先搜索，仅适用于通用助手的智能补充模式。网页来源保存在 `webSources`，不参与规则证据确认。绑定桌游时仍使用原有规则工具核实该游戏裁定。

模型发现使用 `GET /v1/apps/board_game_agent/ai/agent/models`，生成使用同一路径下的 AG-UI Agent。旧 Loomex 转发路径已删除。列表由上游 `/models` 提供，返回模型 ID 和归属，生成按 Agent 的模型与工具策略执行。部署侧通过 `APP_DATA_BOARD_LOOMEX_API_KEY` 和可选的 `APP_DATA_BOARD_LOOMEX_BASE_URL` 管理上游。参见 [AG-UI 接口](board-agent-stage-3.md)。

## 公共实时通知（2026-10-27）

迁移 `0013_board_public_changes` 新增 `public_changes(id, statistics_version, comments_version)`。收藏、投票、评论、评论点赞的 AFTER 触发器与业务写入处在同一事务；回滚没有通知，幂等回执重放不重复修改版本。版本行保留，删除最后一票也能通知其他读者；新表初始汇总现有游戏 ID，不修改旧业务数据。

运行角色只可按桌游 RLS 读取该表，无版本写入权限。触发器函数固定搜索路径且撤销 PUBLIC 执行权限。表加入 publication，生成配置增加 `board_public_changes` 流，只接受签名 `app_id=board_game_agent` 和 `sync_scope=public`；六个私人流额外排除公共 scope。客户端请求参数、伪造账号 ID 或手动订阅不能扩大签名权限。

客户端保留独立公共数据库，只下载游戏 ID 和版本，收到变化后从已有 API 读取完整统计/正在查看的评论。统计与评论分开失效；没有复制其他用户的私人选择或把全量评论下发给游客。PowerSync 处理断线检查点与重连，客户端补读最新快照。

本轮修改源码与测试，不构建镜像或部署。正式更新需同时发布 API（运行迁移到 0013）和新生成的同步配置，再更新客户端；无需升级数据库/PowerSync 镜像。回退客户端可保留新表；若要撤掉通知机制，先停公共订阅并审查依赖，0013 不提供自动破坏性 downgrade。

验收：ruff 检查、格式检查和真实 PostgreSQL 完整 255 项 pytest 通过。`tools/run_sync_probe.py --docker wsl --board-flutter <flutter.bat>` 验证实际公共订阅的收藏汇总、评论新增/点赞/删除及暂停恢复，并用原始同步协议验证公共 scope 在伪造现有账号 subject、客户端参数和私人订阅时仍不返回私人行。一次性容器、数据库、角色和复制槽均已清理；真实 NAS 与安装产物不在该结论内。
