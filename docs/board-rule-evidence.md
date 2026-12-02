# 《炸弹猫》规则证据接口

原生客户端使用 `POST /v1/apps/board_game_agent/rules/evidence/search`，Web 经同源 `/api` 代理访问。请求使用 JSON。接口只接收本轮问题和规则范围，响应只包含证据，由客户端所选模型生成答案。

```json
{"game_id":"exploding-kittens","query":"2025 英文版的规则是什么？"}
```

调用方已知规则修订时，可提供 `ruleset_ids`。问题中的年份与语言组合、规则修订号和已登记别名也用于限定范围。明确指定且未收录的印次返回 `422 ruleset_unavailable`。未指定时，优先从有命中的各个修订保留一条证据。检索优先匹配完整的规则术语，再按英文词和中文双字排序。孤立数字不参与计分。

- `200` 返回 `protocol`、`game_id`、知识包 `release_id` 和最多八条 `matches`。无命中时数组为空。
- 每条命中包含切片 ID 和正文、发行版 `edition_ids`、适用规则修订 `revisions`，以及原件标识、原件 URL、语言、SHA-256 和 PDF 物理页码。
- `404 game_unavailable` 表示当前接口未支持该游戏。未知的显式规则修订返回 `422 ruleset_unavailable`。
- `503 rule_evidence_unavailable` 表示未加载可用索引。

本地导入命令使用已配置项目依赖的 Python，并通过 PATH 查找 Poppler 的 `pdfinfo`。也可用 `--pdfinfo` 提供程序路径。

```powershell
python -B tools/import_board_rule_evidence.py --workspace '<知识工作区>' --pipeline '<Skill 路径>/scripts/pipeline.py' --output-dir '.local/rule-evidence'
```

命令接受 `personal-local` 的完整 `ready` 导入计划，验证发布文件与 PDF 原件摘要和物理页码，并从中英术语表派生检索词。成功时原子替换 `exploding-kittens.json`。在本机服务配置中，将 `board_game_agent.public_file_roots.rule_evidence` 指向此目录的绝对路径。服务启动时读取索引，更新索引后需重启本机服务。
