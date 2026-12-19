# Docker 容器更新速查表

> **先区分环境**：生产服务器**严禁**执行 `up -d --build`，必须走 CI 不可变镜像与 `deploy/production.sh`；本机 Docker 开发联调才使用本地构建更新。

---

## 一、生产服务器更新与回滚（唯一标准入口）

完整流程见 [生产环境 Docker 一键部署与长期运维指南](生产环境Docker一键部署与长期运维指南.md)。

1. **本机推送 `main` 后做预检并等待双仓 CI 镜像构建成功**：

   ```powershell
   Set-Location E:\python_web_fastapi\work
   powershell -ExecutionPolicy Bypass -File .\deploy\local-release-check.ps1 -StrictClean -WaitCi
   ```

2. **服务器更新**。优先复制上一步打印的命令，脚本会核对两仓提交。以下简写使用当时远端最新的两个 `main`。

   ```bash
   cd /opt/web/python-web-fastapi && bash deploy/production.sh update
   ```

3. **按故障阶段选择操作**。先查看 `status`、`deploy-log` 和 `releases`，确认数据库兼容后再回滚。

   | 场景 | 在后端仓库执行 |
   | --- | --- |
   | 重新连接 SSH | `bash deploy/production.sh deploy-log --follow` |
   | 发布失败，台账尚未登记新版 | `bash deploy/production.sh rollback current` |
   | 新版已登记，之后发现回归 | `bash deploy/production.sh rollback` |
   | 已完成数据库恢复且核对过镜像 | `bash deploy/production.sh rollback "$dump.metadata"`，其中 `dump` 为恢复文件的绝对路径 |
   | 校验并重建网关 | `bash deploy/production.sh reload-caddy` |
   | 回收本项目旧镜像与超期备份、日志 | `bash deploy/production.sh prune` |

---

## 二、本机 Docker 容器联调更新顺序

本机使用容器联调（非生产服务器）时，按 **1. 后端 FastAPI → 2. 前端 Nuxt → 3. Caddy 开发网关** 顺序更新：

1. **更新后端（含自动迁移）**：

   ```powershell
   Set-Location E:\python_web_fastapi\work
   docker compose --project-name fastapi-web-development --env-file .env.docker.development.local -f compose.yml -f compose.caddy.yml up -d --build
   docker compose --project-name fastapi-web-development --env-file .env.docker.development.local -f compose.yml -f compose.caddy.yml ps
   ```

   注：已有容器后若新增了 Alembic 迁移脚本，显式执行一次 `docker compose ... run --rm migration` 确保迁移到达 `head`。

2. **更新前端（保持加入共享 `edge` 网络）**：

   ```powershell
   Set-Location E:\python_web_fastapi\typescript-web-nuxt
   docker compose --project-name typescript-web-development --env-file .env.docker.development.local -f compose.yml -f compose.caddy.yml up -d --build --no-deps frontend
   docker compose --project-name typescript-web-development --env-file .env.docker.development.local -f compose.yml -f compose.caddy.yml ps
   ```

3. **按需更新开发 Caddy 网关**（仅在修改了 `deploy/caddy/Caddyfile.development.example` 或网关端口配置时执行；单文件挂载变更需 `--force-recreate` 重绑文件 inode）：

   ```powershell
   Set-Location E:\python_web_fastapi\work
   docker compose --project-name fastapi-web-caddy-development --env-file .env.docker.development.local -f deploy/caddy/compose.development.yml up -d --force-recreate caddy
   ```

### 注意事项

- **不要单纯使用 `docker restart` 更新前后端代码或单文件挂载的 Caddyfile**：代码已打入镜像，单文件挂载在文件保存替换后会改变 inode，应使用 `up -d --build`（开发前后端）或 `up -d --force-recreate`（网关配置变更）。
- **严禁在保留数据场景添加 `-v`（如 `docker compose down -v`）**，否则会删除 PostgreSQL 数据卷与 Caddy 证书卷。
- PostgreSQL、Redis、RabbitMQ 无需因普通业务代码变更重启。
