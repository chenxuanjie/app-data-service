# GitHub Actions 与 GHCR 镜像更新

源仓库：`https://github.com/chenxuanjie/app-data-service`。
自有 API 镜像：`ghcr.io/chenxuanjie/app-data-service:nas`，目标架构 `linux/amd64`。GHCR 的唯一发布标签为 `:nas`。
PostgreSQL 与 PowerSync 继续使用配套 Compose 中已固定的上游版本。

## 自动构建

`.github/workflows/docker-publish.yml` 在 main、develop、feature、release、hotfix
分支推送和 PR 时执行构建验证。发布须在 Actions 中显式选择 `publish-nas`，
或推送匹配 `pyproject.toml` 的附注标签 `api-nas-v<版本>`。
完整业务测试通过独立的开发检查运行。

工作流使用 GitHub 自动提供的 `GITHUB_TOKEN`，只声明 contents: read、packages: write，
不需要单独保存 GHCR 发布密码。首次运行前确认仓库 Settings → Actions → General
已启用 Actions，并允许本工作流使用的 GitHub/Docker 官方 actions。

Dockerfile 固定 Python 3.14.2 基础镜像的 digest。工作流使用同一基础镜像按
`requirements-runtime.lock` 下载 wheel，再离线构建。镜像分层独立存放运行依赖、应用包、
版本及 Alembic 配置、数据库迁移。构建时生成的文件时间戳固定，减少独立构建之间的层摘要变化。
BuildKit 缓存存于 Actions，NAS 拉取时按层摘要复用本机已有的数据。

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
4. 把配套的 `deploy-api.sh` 放到 API Compose 同一目录，在该目录执行
   `sh deploy-api.sh`。脚本拉取镜像，运行 `docker compose run --rm migrate`，
   保存迁移日志与退出码，成功后停止并移除旧 API，再以正式名称创建新 API。
   迁移容器在成功和失败结束后均删除。移除 API 容器时保留其数据卷。
   维护服务使用 `maintenance` profile，普通项目启动只启动常驻服务。
   更新入口固定为脚本；群晖“构建”仍使用系统的容器重建流程，会经历临时命名。
5. API 启动使用运行账号检查数据库登记，暂时断连时有界等待。
   迁移与应用注册由临时容器的 `app-data initialize` 执行，使用同一镜像和独立迁移账号。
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
