# 桌游规则 RAG

规则查询和 Catalog 使用同一发布水位。账号助手和匿名规则接口共用 PostgreSQL 查询实现。

## 导入资料

新版资料仓使用 `games/<id>/game.yaml` 和 `rules/eval.yaml`。支持两种等价的导入路径：

### 路径一：本地预编译导入包 → 放进 NAS 固定目录免依赖导入（推荐）

先在具备 v3.9 编译器与 `PyYAML`/`Pillow`/`pdfinfo` 的开发机预编译出自包含导入包（生成 `bundle.json` 与待导入原件，并即时完成核验）：

```powershell
$env:BOARD_LIBRARY_COMPILER_PYTHON = '<编译器所用的 Python>'
app-data board-compile-library `
  --source '<本地资料仓>' `
  --compiler '<Skill>/scripts/bga_lib.py' `
  --output '<预编译导入包目录>' `
  --games exploding-kittens cabo modern-art `
  --retire-editions modern_art
```

将 `<预编译导入包目录>` 复制到 NAS 固定目录后，直接使用线上 `ghcr.io/chenxuanjie/app-data-service:nas` 镜像即可执行导入发布，**NAS 侧不需要 `bga_lib.py`、`PyYAML`、`Pillow` 或 `pdfinfo`，也无需手动改 `APP_DATA_BOARD_LIBRARY_IMPORT_ID`**。检测到 `bundle.json` 时会自动按内容指纹（`auto-<source_hash>`）判断：内容有变化（含新增、更新或回退）即自动校验并原子热切上线，内容未变化则直接返回 `already_up_to_date` 跳过。后端会逐文件校验 `bundle.json` 中登记的 SHA-256，并在同一原子发布事务中按 `retire_editions` 平滑退役旧下划线 `edition_id`（保留历史批次、收藏/投票/评论与其余存量桌游，并向客户端发出 `unpublish` + `upsert` 变更）：

群晖使用 `board-game-agent` Skill 的 `scripts/nas-library-job.sh`，已登记安装位置为 `/volume1/docker/fastapi/nas-library-job.sh`。发布前核对脚本与本地一致，确认当前 API 镜像支持该包。仅在授权发布时运行下方第二条命令。

```sh
sudo sh /volume1/docker/fastapi/nas-library-job.sh --check
sudo sh /volume1/docker/fastapi/nas-library-job.sh "<NAS固定导入包目录>"
```

脚本按正在运行的 API 镜像 ID 启动独立的 `board-library-import`，在其中通过 `docker exec` 执行导入并保留退出码，最后主动停止和自动移除容器。迁移连接仅经标准输入传给导入进程。任务超时为一小时，非零退出必须报告失败并核对发布水位。并发时不要强删已有任务。自检不挂载资料卷，不连接数据库。旧任务计划若仍直接执行匿名容器，须改用此入口。

任务计划使用已授权的本机执行身份，记录命令退出码。

### 路径二：开发机直连即时编译导入

运行维护命令前，需要可执行的 v3.9 Skill 编译器，以及该编译器环境所需的 PyYAML、Pillow 和 `pdfinfo`。后端通过编译器的无写入 `compile` 命令校验原始资料、物理页码、派生关系、评测题与成品图片。旧版 Catalog 资料仍可通过原入口导入。

```powershell
$env:BOARD_LIBRARY_COMPILER_PYTHON = '<编译器所用的 Python>'
app-data board-plan-library --source '<本地资料仓>' --compiler '<Skill>/scripts/bga_lib.py'
app-data board-import-library --source '<本地资料仓>' --compiler '<Skill>/scripts/bga_lib.py' --store '<内容存储>'
app-data board-publish-library --batch '<已验证的批次 ID>' --store '<内容存储>' --retire-editions modern_art
```

也可以通过 `BOARD_LIBRARY_COMPILER` 指定可信编译器。可选 `--games` 限定本次输入，未选版次沿用当前发布的批次；`--retire-editions` 用于在发布时原子下线被新版替代的旧 `edition_id`（例如旧下划线 `modern_art` 切到新版 `modern-art`）。归档资料可保留在 SQL 和内容存储，其下载、问答和派生物权限按显式标记执行。隔离测试发布使用 `conftest.py` 生成的临时数据库。

## 规则接口

向 `/v1/apps/board_game_agent/rules/toc`、`/search` 或 `/sections` 发送 POST 请求（共用前缀 `/v1/apps/board_game_agent/rules`）。都接受 `edition_id`、`answer_mode`、`ruleset_id`、`enabled_expansion_ids` 和可选 `publication_revision`。查询使用 `query`，精读使用 `section_ids`。临时咨询、排除和比较使用 `intent` 与相应的扩展字段。保存首次回执的 `revision`，用于同轮后续读取。同轮印次、权限和扩展条件适用于目录、检索、精读及关联注释。

未收录游戏规则返回 `404 rules_unavailable`。显式指定未收录印次返回 `422 ruleset_unavailable`。可下载原件的引用携带资源 ID、SHA-256 和发布水位。公开派生网页裁定可引用永久链接和署名，其归档快照的文件标识与摘录不对外提供。

账号 Agent 通过服务端工具确认本轮使用的引用，线程状态保存最终状态、引用和版本。智能补充模式可以发起独立网页搜索。只有上游完成检索并提供出处时工具才返回网页候选。

## 本地 L2

在 Windows 工作树根目录，为项目已有 Python 环境设置本地资料路径、可信编译器和编译器的 Python，再运行 `tools/run_checks.py`。验证会先检查原权限下的隔离发布，再用同一临时数据库中的测试批次计算召回率。测试批次的权限仅供本次评测，原资料仓和其他发布保持原状态。

```powershell
$env:BOARD_L2_LIBRARY = '<本地资料仓>'
$env:BOARD_LIBRARY_COMPILER = '<Skill>/scripts/bga_lib.py'
$env:BOARD_LIBRARY_COMPILER_PYTHON = '<编译器所用的 Python>'
python tools/run_checks.py
```
