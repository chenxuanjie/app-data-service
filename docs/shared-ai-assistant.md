# 公共 AI 助手接入

公共实现位于 `src/app_data_service/ai`。新 App 注入应用 ID、上下文模型和业务提示词，
复用 provider、运行管理、流式连接、checkpoint 和历史同步。业务工具和权限仍由应用定义。

桌游助手的 LangGraph 编排保留，已改用相同的 provider、流式连接清理、checkpoint 存储及
幂等回执；XY-CAR 使用公共 `AssistantService` 提供普通聊天，不附加诊断快照或业务工具。

## 最小接入

应用模块只创建一份 history 注册和运行服务：

```python
from app_data_service.ai.history import AssistantHistory
from app_data_service.ai.runtime import AssistantProfile, AssistantService
from app_data_service.dependencies import application_router

history = AssistantHistory("notes_app")


def build_router(runtime):
    agent = AssistantService(
        AssistantProfile(
            app_id="notes_app",
            instructions=lambda context: "Help the user work with their notes.",
        )
    )
    router = application_router("notes_app", lifespan=agent.lifespan)
    agent.install(router, "/v1/apps/notes_app/ai/agent")
    history.install(router, runtime)
    return router
```

在该应用的 `ApplicationDefinition` 声明 `personal_data=True`、
`capabilities={"sync_protocols": [1], "entities": list(history.tables)}`、
`replication_tables=history.replication_tables`、`sync_streams=history.sync_streams`。
再按现有应用注册流程安装模块，并重新生成 PowerSync 配置。

新应用的已审查 Alembic 迁移可以直接使用公共建表函数：

```python
from alembic import op
from app_data_service.ai.history_migration import create_history_tables


def upgrade():
    create_history_tables(op.execute, "notes_app")
```

该函数建立应用自己的表、RLS、索引、外键及 publication 规则；运行账号不能执行 DDL。
已有应用从无个人数据升级时，还要在迁移里补齐旧账号的数据空间，参照 XY-CAR 的 0023。
已应用的迁移保持不变。公共代码调整不会自动要求每个 App 都再建一套表。

## Provider 与 checkpoint

- `APP_DATA_AI_API_KEY`、`APP_DATA_AI_BASE_URL` 是公共 provider 配置。
  未设置时继续读取原 `APP_DATA_BOARD_LOOMEX_API_KEY`、`APP_DATA_BOARD_LOOMEX_BASE_URL`。
- 默认模型、模型准入、生成选项及输出上限统一在 `ai/provider.py`；默认低强度、标准速度，
  请求可修改强度和速度。桌游助手和 XY-CAR 输出上限均为 4096。
- `APP_DATA_AI_CHECKPOINT_DSN` 指向已有专用 checkpoint PostgreSQL；未设置时兼容
  `APP_DATA_BOARD_AGENT_CHECKPOINT_DSN`。可以复用桌游助手已准备的同一个数据库。
- 首次准备 checkpoint 数据库使用 `app-data init-ai-checkpoint --runtime-role <运行角色>`，
  并注入仅初始化进程可见的 `APP_DATA_AI_CHECKPOINT_MIGRATION_DSN`。
  旧命令 `app-data board-init-agent-checkpoint` 与原迁移 DSN 变量继续兼容；
  新的应用 namespace 不需要额外表或新数据库。数据库结构准备时拒绝与活动服务并行。
- 各新应用使用独立 namespace 和服务锁；同一应用的线程键同时绑定账号。旧桌游线程 ID、
  checkpoint、锁及环境变量保持兼容，加载旧线程时排除其他应用的记录。
- 没配 checkpoint DSN 时 `/health` 如实返回 `memory`，只适用于不要求重启恢复的运行。
  配了 DSN 但数据库不可用时返回 503，不降级并声称数据已持久化。

checkpoint 保存的是服务端续聊上下文与近期运行结果。PowerSync 历史是长期聊天记录。
两者分别负责运行恢复和跨设备历史，不能互相替代。

## 运行协议

以 `/v1/apps/{app_id}/ai/agent` 为前缀：

| 方法与路径 | 用途 |
| --- | --- |
| `GET /models` | 默认模型、模型目录、可选强度与速度 |
| `GET /health` | provider/存储就绪情况、checkpoint 类型、`run_protocol=1` |
| `POST /` | AG-UI 流式生成 |
| `GET /{thread}` | 查询最近一轮状态、回答、问题 ID 与选项 |
| `GET /{thread}/runs/{run}` | 查询指定一轮，供断线与旧失败提问恢复 |
| `POST /{thread}/runs/{run}/cancel` | 显式停止生成，保留上一份已提交上下文 |
| `DELETE /{thread}` | 清理运行上下文，保留短期删除标记阻止迟到请求重建 |

所有私有接口沿用平台应用身份和账号校验。客户端不能用请求参数指定其他账号。
同一 run ID、相同请求返回已有结果；改变请求内容复用 run ID 返回 409。
相同问题 ID、相同上下文的新 run 在近期结果仍在时也复用已完成回答。
回答及上下文必须先写入 checkpoint，才能发送 `RUN_FINISHED`。
重启时未完成的一轮标记为失败；不会伪装成仍在生成，也不会自动重发模型请求。

`forwardedProps.checkpointMode` 默认为 `replace`：客户端发送完整的本轮上下文窗口，
包括需要时由公共助手生成的历史摘要。`continue` 明确追加到服务端已提交上下文。
`purpose=compaction` 用公共中性摘要指令，不附加应用诊断信息，也不覆盖普通对话 checkpoint。

请求上限为 16 条消息、每条 16000 字符、128 KiB；服务端 continue 上下文最大 64 条和
128 KiB，超出时明确失败。服务端不静默裁剪。运行最长 120 秒，账号请求和数据库锁均有界。
每个应用最多 8 个活动运行、128 个近期线程，保存最近 16 份结果和 256 个 run ID；
空闲运行线程 30 分钟后清理。长期聊天历史不受这项运行缓存 TTL 影响。

## Flutter 与 Web

`app_ai_assistant_services` 提供 `AssistantAccountTransport`、`AssistantRemoteRuns`。
宿主注入已有 `AuthorizedService` 和平台 HTTP 客户端；无需自行实现账号透传或历史裁剪。
将 `AgUiClient.runControl` 指向对应账号的控制器，公共助手在重试前查询已完成结果，
断线后可补回已提交回答，停止时调用 cancel。改变模型选项会重新生成。
旧服务返回 404 时仍可使用原有生成接口；账号和存储错误不会被当作“没有结果”吞掉。

Web 同源代理必须放行以上查询、取消与删除路径，保留 Authorization、移除 Cookie，
并继续对生成接口关闭缓冲。XY-CAR 的 Nginx 与本地预览已配套。

## 验证范围

`tests/test_assistant_runtime.py` 用真实 PostgreSQL 验证两应用共用 checkpoint 数据库、
账号隔离、重启续聊、结果复用、取消、断线、保存失败和旧桌游 namespace 兼容。
`tests/test_assistant_history_reuse.py` 验证独立新应用使用公共迁移、上传和 RLS。
原桌游助手运行与 checkpoint 测试继续运行。Flutter 回归覆盖结果恢复、旧失败重试、
取消、模型选项变化、两应用账号传输，以及 Web 代理的实际 HTTP 转发。
这些本地测试不代表真实 NAS 已升级或做过麦克风实机验收。
