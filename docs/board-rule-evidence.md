# 《炸弹猫》规则证据接口

原生客户端使用 `POST /v1/apps/board_game_agent/rules/evidence/search`，Web 经同源 `/api` 代理访问。请求使用 JSON。接口只接收本轮问题和规则范围，响应只包含证据，由客户端所选模型生成答案。

```json
{"game_id":"exploding-kittens","query":"2025 英文版的规则是什么？"}
```

调用方已知规则修订时，可提供 `ruleset_ids`。未提供时，检索使用索引登记的印次别名缩小范围。没有匹配别名时，优先从有命中的各个修订保留一条证据。索引可以为英文或繁体正文登记简体检索词。当前排序使用关键词和中文双字组合。

- `200` 返回 `protocol`、`game_id`、知识包 `release_id` 和最多八条 `matches`。无命中时数组为空。
- 每条命中包含切片 ID 和正文、发行版 `edition_ids`、适用规则修订 `revisions`，以及原件标识、原件 URL、语言、SHA-256 和 PDF 物理页码。
- `404 game_unavailable` 表示当前接口未支持该游戏。未知的显式规则修订返回 `422 ruleset_unavailable`。
- `503 rule_evidence_unavailable` 表示未加载可用索引。

服务启动时从 `board_game_agent.public_file_roots.rule_evidence` 指定的只读目录加载 `exploding-kittens.json`。运行时索引形状见 `EvidenceIndex`，包括 `protocol`、`game_id`、`release_id`、`revisions` 和 `chunks`。索引发布端须先确认 Skill 的 `import-plan` 为 `ready`，仅使用该发布版本的正式切片，解析并核对原件定位，再生成这个运行时索引。索引生成与真实知识导入待正式包交付后完成。更新索引后需重启服务。
