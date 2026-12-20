# GitHub Actions 与 GHCR 镜像更新

源仓库：`https://github.com/chenxuanjie/app-data-service`。
自有 API 镜像：`ghcr.io/chenxuanjie/app-data-service:nas`，目标架构 `linux/amd64`。GHCR 的唯一发布标签为 `:nas`。
PostgreSQL 与 PowerSync 继续使用配套 Compose 中已固定的上游版本。

## 自动构建与发布

`.github/workflows/docker-publish.yml` 已对齐统一 GHCR 发布流程：

- **触发方式**：任意分支推送（忽略 `**/*.md`、`tests/**`、`docs/**`）、推送 `api-nas-v*` 标签、Pull Request（`main` / `develop`），或手动触发 `workflow_dispatch`。
- **模式与默认行为**：`workflow_dispatch` 统一为 `publish-nas`（默认）和 `build`（仅构建校验不推送）。任意分支推送与 `api-nas-v*` 标签推送默认走 `publish-nas`；Pull Request 始终走 `build`，绝不推送 `:nas`。除 PR 与手动 `build` 外，所有发布任务共享 `api-image-nas` 并发组，防止并发覆盖。
- **构建、推送前校验与交付附件**：先使用 `Dockerfile` 首行固定 digest 的 Python 3.14.2 基础镜像按 `requirements-runtime.lock` 下载离线 wheel，再构建本地 `linux/amd64` 镜像（`load: true, push: false, provenance: false`），并由 `tools/ghcr_metadata.py verify` 执行推送前容器冒烟校验（平台架构、OCI 标签、非 root 用户 `10001:10001`、数据目录可写、无测试/本地文件泄漏、关键依赖与 FastAPI 模块导入、Alembic 单 head、`app-data`/`board-agent` CLI 与缺失迁移 URL 快速失败）。校验通过后在 `publish-nas` 模式下推送 `ghcr.io/chenxuanjie/app-data-service:nas`，核对远端 manifest digest，写入 Step Summary，并上传含 `release.json`、`validation.json`、`checksums.sha256` 的 `api-ghcr-deployment` 附件。
- **业务测试边界**：完整 PostgreSQL 业务回归仍通过独立的本地 `tools/run_checks.py` 运行。

工作流使用 GitHub 自动提供的 `GITHUB_TOKEN`，只声明 `contents: read`、`packages: write`，不需要单独保存 GHCR 发布密码；第三方 Action 均固定 40 位 commit SHA 且 checkout 禁用凭据持久化。首次运行前确认仓库 Settings → Actions → General 已启用 Actions，并允许本工作流使用的 GitHub/Docker 官方 actions。

Dockerfile 固定 Python 3.14.2 基础镜像的 digest，并按运行依赖、应用包、版本/Alembic 配置、数据库迁移四组通过 `COPY --link` 分层；其中运行依赖层在安装完成后统一归零文件与目录修改时间，避免 Actions 缓存过期后重建导致 NAS 重复拉取依赖层，工作流也按基础镜像与 `requirements-runtime.lock` 缓存离线 `.docker-wheels`。BuildKit 缓存存于 Actions（`scope=api-linux-amd64`），NAS 拉取时按层摘要复用本机已有依赖层。

首次切换到此布局会拉取新的依赖层。后续只改 Python 源码时，通常只需下载应用包层及镜像元数据。
升级 Python 基础镜像、依赖锁或修改迁移时，相应层会更新。基础镜像安全更新通过审查后显式更新 digest。

## 镜像标签

- 日常部署拉取 `ghcr.io/chenxuanjie/app-data-service:nas`。
- 每次发布在 Actions 中记录固定摘要及 Git 提交。复现或回退时使用
  `ghcr.io/chenxuanjie/app-data-service@sha256:…`。
- 账号 AI 配套的 XY-CAR Web 容器使用 `ghcr.io/chenxuanjie/xy-car-app:nas`。

## 在群晖更新 API

1. 在 GitHub Actions 确认发布成功及 `:nas` 对应的摘要。
2. 首次发布的 GHCR package 可能为私有；若希望群晖匿名拉取，确认 package 的
   Package settings → Change visibility 为 Public。源码仓库公开不等于镜像包自动公开。
3. 使用原 NAS 项目和实际私有 Compose，将 `api.image` 设为 `ghcr.io/chenxuanjie/app-data-service:nas`，
   并使用 `pull_policy: always` 拉取新镜像。
4. 在 API 项目目录用 `docker compose stop -t 60 api` 停止旧容器，确认正常退出后仅移除旧 API 容器，保留镜像和外部数据卷，再在群晖构建、启动项目。
   现有实例不会因保存 YAML 自动改变停止时限。新容器核对 SIGTERM、`stop_grace_period: 60s`、`UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN: "45"` 和 1 GiB 内存上限。检查健康接口以及是否发生 SIGKILL 或 OOM。
   API Compose 只包含一个 `api` 服务，不需要宿主机脚本或独立迁移容器。
   只停止而不移除旧容器，重建仍会经历临时命名，已知群晖版本可能保留错误名称。
   群晖项目“清理”的选项和实际范围需区分容器、镜像及数据，不能把删除镜像视为必要步骤。
5. `app-data serve` 在同一容器内先用迁移账号完成迁移与应用登记，再清除进程环境中的
   `APP_DATA_MIGRATION_URL`，通过 exec 启动单 worker Uvicorn。
   Compose 和 Docker 容器定义仍包含该 URL，运行数据库账号继续无 DDL 权限。
   数据库暂时不可达时持续等待，每次连接最多 5 秒、SQL 最多 15 秒，失败后暂停重试。
   认证失败、配置错误或迁移 SQL 错误会明确失败，不会继续启动 API。
   API 工厂阶段数据库再次暂时掉线时同样等待；运行中断连则相关请求返回 503，恢复后继续工作。
   数据库迁移需单独考虑兼容性，镜像回退按现有数据库状态验证。
6. `/health` 保留数据库就绪契约，`/health/details` 汇总数据库、AI 初始化和清理任务状态，
   组件故障返回 503，错误信息只包含类型。AI 初始化每 5 秒重试，每次最多 30 秒，
   正常清理每 60 秒执行，清理失败每 5 秒重试。

实际私有 Compose 保留在本机忽略目录，不提交 GitHub。本次云端发布不代表 NAS 已更新。

## 固定镜像的本地验收与 Compose 交付

云端构建成功后，拉取 Actions 输出的具体 digest，再用既有容器验证器验收该镜像。
`--smoke-only` 包含启动、非 root 安装包卷权限、上传/SQL 发布、匿名下载摘要、Range
及 API 重启后的持久化；不会自动执行全量业务同步。`--release-artifact` 可指定已有 APK，
测试只上传到隔离容器和临时数据库，不向 NAS 或正式发布服务上传。

```powershell
.venv/Scripts/python.exe tools/verify_stack.py --docker wsl --api-image '<GHCR digest 引用>' --smoke-only --release-artifact '<本机已有 APK>' --report release/ghcr/validation.json
.venv/Scripts/python.exe tools/prepare_ghcr_compose.py --compose .local/p1-release-build-input.yaml --image '<同一 digest 引用>' --validation release/ghcr/validation.json --output release/ghcr/docker-compose.yml --docker wsl
```

正式交付用 source gate 包裹这些本地步骤并记录 Compose、验证报告。准备工具核对镜像的
linux/amd64 架构、源码提交和本地验证记录，仅更换 API 镜像及其拉取策略。实际配置中的
数据库、密钥、资料和安装包挂载保留；旧离线压缩包不作为 GHCR 更新的必要步骤。
