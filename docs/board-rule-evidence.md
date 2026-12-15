# 桌游规则 RAG

规则查询和 Catalog 使用同一发布水位。账号助手和匿名规则接口共用 PostgreSQL 查询实现。

## 导入资料

新版资料仓使用 `games/<id>/game.yaml` 和 `rules/eval.yaml`。运行维护命令前，需要可执行的 v3.9 Skill 编译器，以及该编译器环境所需的 PyYAML、Pillow 和 `pdfinfo`。后端通过编译器的无写入 `compile` 命令校验原始资料、物理页码、派生关系、评测题与成品图片。旧版 Catalog 资料仍可通过原入口导入。

```powershell
$env:BOARD_LIBRARY_COMPILER_PYTHON = '<编译器所用的 Python>'
app-data board-plan-library --source '<本地资料仓>' --compiler '<Skill>/scripts/bga_lib.py'
app-data board-import-library --source '<本地资料仓>' --compiler '<Skill>/scripts/bga_lib.py' --store '<内容存储>'
app-data board-publish-library --batch '<已验证的批次 ID>' --store '<内容存储>'
```

也可以通过 `BOARD_LIBRARY_COMPILER` 指定可信编译器。可选 `--games` 限定本次输入，未选版次沿用当前发布的批次。归档资料可保留在 SQL 和内容存储，其下载、问答和派生物权限按显式标记执行。隔离测试发布使用 `conftest.py` 生成的临时数据库。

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
