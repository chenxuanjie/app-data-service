# SQL 资料库、一次性导入与统一发布

2026-10-27。后台已支持 Compose 启动时自动导入、发布及逐项日志，小文件原文可存入 SQL。Flutter 客户端尚未切换，真实资料未导入，未构建或部署新镜像。不是资料实时同步、OCR、搜索索引或编辑后台的完成声明。

## 数据归属与发布边界

资料属于 `board_game_agent` 模块；公共认证核心和 Zheri 业务不增加桌游分支。迁移 `0014_board_library` 新建 `board_game_agent.library_*` 表，不转换、清理旧数据，不更改原有私人/社区表。

| 表组 | 保存内容 |
| --- | --- |
| `games`、`editions` | 游戏身份、版本、排序、启用状态、玩家数、展示颜色、外部评分原文 |
| `texts`、`categories` | 多语言展示、别名、设计师、出版商、关键词、分类及助手提示 |
| `resources`、`derivations`、`bindings` | 文件登记、来源/版次、状态、AI 许可、派生关系、图片角色/尺寸和封面/正文绑定 |
| `files`、`file_bodies` | 摘要、大小、存储键；小文件的原始字节、可解码文本、有效 JSON 副本 |
| `source_files`、`import_runs` | 原始路径与文件对象的对应、启动导入完成标记、资料卷身份和导入策略 |
| `batches`、`sources`、`validations` | 导入报告、源 JSON 审计快照、历史检查时间/问题；只供维护连接读取 |
| `releases`、`entries`、`head`、`changes` | 不可变发布版本、每版采用的条目快照、当前版本和持久变化记录 |

以上均以 `library_` 为表名前缀。类型化表是新接口的数据源；原始 JSON 快照仅用于审计，不作为客户端读取路径或通用业务 JSON 存储。

现有一张游戏卡片映射为一条游戏及一条版次，保留当前 `id` 和 `slug`，不根据相似标题猜测合并不同版本。表结构已经分开游戏和版次；以后如需归并，同样需要明确身份映射，不改动私人收藏/评论的关联身份。本阶段维护工具接受现有资料结构，尚未提供独立的多版次编辑入口。

## 导入保留范围

- 读取旧 `assets/catalog.json`、每个条目的 `game.json` 和 `manifest.json`，映射已知字段；未知附加字段原样保存在源 JSON 和文件原文中并记录警告。身份冲突、不支持的结构版本、重复 JSON 键、非法必需字段和越级路径仍会阻断。当前资料为 catalog 2 / manifest 3。
- 禁用、`missing`、`superseded`、`blocked`、`aiEnabled: false` 和历史 validation 都保留，状态与“这次源目录是否找到文件”分别保存。无法解析的历史检查日期仍保留原文。
- 旧 `cover/background/gallery` 类型转为图片加 `image_role`，同时保留原类型；尺寸、变体、来源 URL、备注、派生引用均保存。无法解析的派生引用保留原值并警告，不猜测替代。
- ZIP、`docs/others` 和游戏目录内未登记文件作为归档保留文件和登记，不自动加入公开资料或 AI 输入。HTML 可以登记，但下载使用 attachment、nosniff 和 sandbox，不能在 API 源下执行脚本。
- NAS 的 `._DAV`（本次实际目录名，含下划线）、`.DAV`、`@eaDir` 是服务元数据，导入枚举在进入这些目录之前跳过，并记录 `source_metadata_skipped` 警告；不复制到资料卷或 SQL，也不删除源文件。清单显式引用这些目录仍会阻断；其他隐藏目录/文件不一概忽略，非法路径错误会附上可安全记录的源相对 `path`，避免只看到 `invalid_relative_path` 却无法定位。资料目录无权限仍按失败处理，不冒充空目录。
- 缺文件仍保存登记、原始状态和缺失观察结果，并记录警告，不阻断整批入库；没有文件对象的资源不进入公开下载列表。工具不自动下载缺失文件，源目录的缺失观察不能扩大为对其他位置的判断。
- `documents: null` 表示无文档绑定，原值保留在审计快照；顶层本地化字段若存在没有对应 locale 的语言会阻断，避免遗漏。未登记文件不会凭文件名获得 AI 权限。

扫描仅发生在明确执行的一次性导入计划中，范围是目录登记的游戏目录；不遍历 NAS，不建立运行时周期扫描。应用自身的字体、UI 图标和构建缓存不属于资料迁移范围。

默认 **4 MiB 以内的资料文件原始字节也进入 SQL**，包括小型图片、PDF、压缩包和归档文件；可解码内容另存 TEXT，合法 JSON 另存 JSONB，UTF-8/BOM、UTF-16 BOM 和常见文本的 GB18030 可识别。游戏元数据 JSON 与资料根目录的 `ASSET_SPEC.md` 等文件也保留。不能解码的文件仍保存原字节，不做 OCR 或 PDF 正文提取；保存原文不等于获得公开/AI 权限。

较大的文件继续保存在资料卷，数据库保存登记与摘要。全部原件仍复制到资料卷，以支持现有的 Range 下载与完整性检查；这是本阶段的完整保留策略，后续修剪另行实施，不能只备份数据库而遗漏大文件资料卷。

### 结构化 FAQ 的自动聚合与受控注册（路线 B，B1–B2）

v2 导入器在原规则文档注册完成后聚合合格切片，调用 `register_generated_faq_resource(plan, edition_id, content_bytes, language="zh-Hans", derived_from_doc_ids=...)`。传入 UTF-8 JSON 字节和原规则文档的短 ID。注册器校验 v1 文档、所属游戏、1 MiB 上限及公开来源，生成 `<edition_id>:derived:faq`。该资源的路径为 `generated/faq.json`，类型为 `faq`，来源为 `compiled`，禁用 AI 索引。外部清单中的同名文件仍按归档策略处理。

`derived_from` 按完整规则资源 ID 去重并排序。简中 FAQ 绑定的第 0 位留给派生资源，已有绑定顺次后移，旧 Markdown 保持可读。派生内容按摘要参与导入和发布，复用原子落盘、SQL 小文件存储及版本下载流程，不写回源目录。前后端对照样例位于 `tests/fixtures/faq/`。

规则检索仍按原有 AI 权限选取证据。命中官方基础版 FAQ 时，服务端按锁定的发布版本核对派生 JSON 中的条目和来源，为引用补充 `documentType=faq`、`faqItemId`、`resourceId`、`fileSha256` 和 `publicationRevision`，并保留官方网页链接。确认引用时再次核对条目、摘要和当前资源可用性。新版替换文件后仍可定位旧版，撤回公开资源后拒绝确认旧定位。若导入时 SQL 内联上限低于 FAQ 文件大小且数据库没有对应文件内容，检索保留原始引用，阅读器仍可下载 JSON。

聚合要求原文档和切片同时满足公开、官方、基础版 FAQ 条件。文档须允许阅读、使用简体中文且为原文或本地整理，切片不得依赖扩展，关联来源须可用。阅读权限独立于 AI 索引权限。没有合格切片时不生成文件。混合文档保留原 Markdown。若发现重复条目 ID、残留证据围栏、非法溯源链接或不符合契约的正文，整批导入失败。

源码和预编译包共用相同的聚合入口。先按文档优先级、文档 ID、切片 ID 排序，再按规则印次定义顺序生成标签。网页溯源按来源 ID 和永久链接排序，同一链接只保留一次。只输出阅读字段，不复制证据摘录与归档路径。共享样例保留便于阅读的缩进，下载文件使用 UTF-8、键排序和紧凑 JSON。比对下载摘要时须先按该格式序列化样例。

## 已导入后的日常启动

2026-10-28，用户已完成 NAS 首次导入：发布版本 1、24 个桌游。API 日常启动不再运行旧资料导入命令，也不再查询导入完成标记、输出逐桌游入库日志或访问原 NAS 资料源。

启动顺序为：升级数据库结构 → 注册应用 → 清除维护连接变量 → 启动 API。数据库结构升级仍服务于后续版本新增表/字段；与这次已完成的一次性资料导入分开。维持 postgres、api、powersync 三个常驻服务。

配套 Compose 移除 `board-auto-import-library` 启动调用和以下导入参数：`APP_DATA_BOARD_LIBRARY_SOURCE`、`APP_DATA_BOARD_LIBRARY_STORE`、`APP_DATA_BOARD_LIBRARY_IMPORT_ID`、`APP_DATA_BOARD_LIBRARY_SQL_MAX_BYTES`。同时移除 `/import/board-library` 源目录挂载及导入专用的 10 分钟健康检查宽限。

必须保留原来的资料存储挂载（本部署为 `board_library_data` → `/data/board-library`）以及 `APP_DATA_APPLICATIONS.board_game_agent.public_file_roots.library_store`。图片、PDF 仍通过该存储提供；不重新创建、改名或删除现有卷，不删除 PostgreSQL 中的导入标记、历史和已发布资料。其他服务、组权限、数据库凭据、签名密钥、应用配置和端口保持原值。

本项启动流程由 Compose 的 `command` 决定，镜像默认命令本来就只启动 API。因此对于当前已成功导入的部署，更新配套 Compose 并重建 API 容器即可生效，不必为了移除这次检查单独重建镜像。使用更新后的打包器时，也会清理输入 Compose 中遗留的导入启动参数和挂载，避免下次交付恢复旧钩子。

可在本地生成配置：

```powershell
.venv/Scripts/python.exe tools/configure_board_library.py --compose <现有私有YAML> --output <新的私有YAML>
```

工具只生成新 YAML，拒绝覆盖原文件，不上传或修改 NAS。再次重启不再触发资料入库；未来新增/更新资料使用明确的导入与发布维护任务。

## 可选维护命令

以下命令仅在明确需要新增或重新导入资料时执行；日常 API 启动不调用它们。

先准备源目录和**另外一个已存在的内容存储目录**。两者不得相同或互为父子，不接受软链接/junction、隐藏/越级路径。单文件非空且不超过 512 MiB，单 JSON 不超过 4 MiB，每批 JSON 合计不超过 64 MiB，每批不超过 10000 个资源或文件；超出时显式分批。

以下是本机开发连接示例；`--local` 只使用被 Git 忽略的本机开发配置。生产维护必须另行显式提供维护连接，运行时 API 凭据不能执行导入/发布。不要将数据库 URL 或密码放入公开文档、客户端或命令日志。

```powershell
# 只读预览：不需要数据库，不写源文件、存储目录或 SQL
.venv/Scripts/app-data.exe board-plan-library --source C:/prepared/board-content

# 导入：复制到内容寻址存储，并将类型化元数据写为不可见草稿
.venv/Scripts/app-data.exe --local board-import-library --source C:/prepared/board-content --store C:/prepared/board-library-store

# 发布：使用上一条输出的 batch_id
.venv/Scripts/app-data.exe --local board-publish-library --batch <batch_id> --store C:/prepared/board-library-store
```

预览输出 `ready`、计数、错误、警告、SQL 小文件候选数和 `source_hash`；必须查看 `ready`，预览命令的正常退出本身不表示资料合格。导入不合格计划会拒绝写入。`--games slug1 slug2` 可用于明确的局部批次，`--sql-file-max-bytes` 配置小文件阈值；省略条目不会删除当前条目。撤下条目应显式设置 `enabled: false` 后重新导入、发布该条目。

导入器只负责转换和草稿入库，`catalog_service.publish_library` 是统一发布入口，依据 SQL 草稿发布，不要求客户端读取或生成任何旧 JSON。后续其他整理工具应写入同一类型化草稿并走该服务，不能自己修改 `head` 或另写第二套发布逻辑。旧的 `board-publish-library --source --destination` 已删除，无参数兼容分支。

## 一致性与失败处理

1. 文件按 SHA-256 写入 `blobs/<前两位>/<完整摘要>`；流式复制、重新核对摘要和大小，再独占放入存储，不覆盖已有对象。每个小文件在独立有界事务之前读取，逐份写入 SQL，不将全库原文堆进内存。失败可以留下未被草稿引用的对象，但它们不公开，不自动清理。
2. 导入使用来源摘要和基准发布版本确定批次，同一基准重跑返回已有草稿；相同资料已经发布且仍是当前条目时返回原批次。每个批次保留自己的原始资料与审计信息。
3. 发布先复核该批次引用的所有 blob，再取得应用维护事务锁。SQL 事务内一次写入 release、条目映射、变化记录并切换 head；读请求使用只读 REPEATABLE READ，一次响应只见一个完整已提交版本。
4. 局部批次合并未触及条目。同一条目在草稿生成后被别人发布过则拒绝陈旧草稿，必须重新导入；不同条目的并行草稿可顺序发布并合并。资源 ID 不能跨版次挪用，最终快照不能出现 slug 被另一条目占用。
5. 已发布 batch 重试返回原 release，不重新激活旧版本、不增加变化记录。失败回滚 SQL，当前版本不变；已经复制但未被引用的文件不自动清理。后续清理须另行审查和授权。

API 运行角色对资料公开表只有 SELECT，并经应用 RLS 过滤草稿、禁用版次及不可公开资源；原文同样受资源 RLS 控制，源文件映射、导入完成标记和审计表不授予运行角色访问权。事务上限 20 秒，连接、锁和语句等待沿用公共有界配置。导入期间的长会话锁不跨源文件 IO 保持 SQL 事务，防止同时启动两个导入任务。

内容对象不可变；文件元数据变化时重新验证，完整性失败返回 503。显式资料导入任务使用专用可写卷，正常 API 业务仅提供读取。新版本 PDF 可继续用已发布的 `version=sha256` 完成旧版本读取，但资源/版次撤下后返回 404；不能用已知摘要访问草稿或归档。

## 公开 API 契约

前缀 `/v1/apps/board_game_agent/catalog`，匿名可读，响应协议 `protocol: 1`。Web 后续仍通过自己的同源 `/api` 转发，不在本阶段部署。

| 请求 | 用途 |
| --- | --- |
| GET 空路径 | `locale`、`q`、`category` 筛选，`limit` 1–200、`cursor` 分页；返回 revision、items、next_cursor |
| GET `/revision` | 当前发布版本及发布时间 |
| GET `/categories` | 当前公开版次的分类计数 |
| GET `/games/{id}` | 游戏下当前可见版次 |
| GET `/editions/{id}` | 多语言内容、分类、可公开资源、派生引用及封面/正文绑定 |
| GET `/changes` | `after` 后的 upsert/unpublish；有界分页及完成水位 |
| GET/HEAD `/resources/{id}/content` | 由 ID 定位已发布文件；可指定 `version=sha256`；支持 Range、ETag、304 |
| GET `/resources/{id}/text` | 从 SQL 读取当前可公开资源的解码文本、有效 JSON 和编码；不做文件扫描/OCR |

列表按排序值和稳定 ID 分页，游标绑定筛选条件和 revision；分页期间版本变化返回 409，客户端重新读取列表，不能拼出跨版本半份目录。多语言按请求 locale、en、zhHans、第一种可用语言回退；详情仍返回全部语言。

变化分页固定第一次读取时的目标 revision；`latest_revision` 可在翻页期间前进，但 `revision` 仍是这轮目标。必须取得所有页、应用变更后，才将 `through_revision` 保存为已处理版本；中间页返回原 after，不能提前跳过同一发布中的剩余条目。变化记录持久保存，断线后可补读，不依赖进程内事件。

**本阶段没有接入资料 PowerSync 通知或客户端订阅。** `head/changes` 为后续通知、断线补齐和客户端版本缓存提供基础；此处不增加 PDF 二进制同步流，也不改变社区的现有通知。

## 后续接线与验证

NAS 已完成本轮资料结构及首次导入；不能把数据库已完成部署等同于新客户端安装包已交付。Flutter 客户端源码已切换到新 `/catalog`，详见桌游工程的 `docs/catalog-client.md`；设备安装验收与 Web 同源部署另行完成。服务端旧 `/library` 只读入口已从源码移除，历史资料不会因此被删除。

`tests/test_board_catalog.py` 在随机命名的真实 PostgreSQL 测试库验证导入保留、草稿隐藏、原子发布、幂等、冲突、局部合并、RLS、文件版本/撤下、PDF Range 和失败保留。实际 NAS 导入、产物构建和设备验收必须另外记录，不以测试库结果代替。

<a id="web-file-delivery"></a>
## Web 可选文件交付

2026-11-01 增加桌游应用配置 `nginx_library_files`，默认 false。开启且内容请求带 `X-BGA-File-Delivery: nginx` 时，API 仍先经过当前 SQL/RLS 可见性和文件完整性检查，再返回 `X-Accel-Redirect: /_catalog_files/<前两位>/<sha256>`。这个头是交付提示，不是认证或权限；普通请求继续返回 FileResponse，原生客户端无需改动。元数据、资源身份及发布流程不变，无新数据库迁移。

Web Nginx 必须使用配套源码，且只读挂载 API 的现有内容卷到 `/data/board-library`；内部 location 禁止浏览器直接访问，保留 API 的摘要 ETag、MIME、Content-Disposition、安全头及 Range/HEAD/If-Range 行为。API 检查之后才允许读取内容对象，不公开整个 NAS 目录、不直接读取旧 JSON。禁止将旧 `board-game-lib` 挂载冒充新内容存储。

在本机使用现有私有配置生成新文件（示例路径按实际文件替换，不把秘密写入命令）：

```powershell
.venv/Scripts/python.exe tools/configure_board_web.py `
  --api-compose C:/private/api-compose.yaml `
  --web-compose ../../board-game-agent/packaging/docker/docker-compose.ghcr.yml `
  --api-output C:/private/api-compose-web.yaml `
  --web-output C:/private/board-web-compose.yaml `
  --browser-origin https://cznas.pp.ua:8084 `
  --preview-origin http://localhost:8083 `
  --preview-origin http://127.0.0.1:8083 `
  --preview-origin https://localhost:8084 `
  --preview-origin https://127.0.0.1:8084
```

此命令默认保留 API 文件交付。要开启 Nginx 文件直送，再增加 `--library-volume <实际已存在的Docker卷名>`。实际卷名来自 NAS API 容器 `/data/board-library` 对应的 Mounts.Name，可能带项目名前缀；不能只填逻辑名 `board_library_data`。Web Compose 将该卷标为 external，只读复用，不创建/复制资料，不修改原 API 卷声明或镜像。要求 API 使用显式 volume 挂载该路径；未知或冲突布局拒绝生成，不能静默替换。

工具保留原配置中的其他应用、数据库、密钥、API 镜像与数据卷；只更新桌游浏览器来源与本次交付配置，输出拒绝覆盖输入/已有文件。开启直送时 Web 使用 API 配置的数字 UID:GID 及附加组（UID:GID 缺省为当前 API 镜像的 `10001:10001`），不修改文件所有者或 NAS ACL，不允许 root 读取身份。输出仍含原有秘密，保持私有，不提交 Git。

本轮需要更新 API 与 Web 镜像及相应配置；PostgreSQL、PowerSync、BYOK 镜像和同步规则无需更新。已有导入资料不重新导入；未启用直送时没有新增资料挂载。源代码和本机测试完成不代表 NAS 两份配置已部署。
