# 运维检查清单

## 1. 文档目的
提供上线和排障前检查项。

**最后更新范围**：覆盖 `config`、`.env*.example`、Dockerfile、Compose 和 CLI；不读取或写入真实 `.env` 值。

## 2. 适用读者
- 后端开发者
- 运维部署人员
- 安全审查人员

## 3. 关联源码
| 路径 | 作用 |
| --- | --- |
| `config/app_base.toml` | 基础配置。 |
| `config/runtime` | 运行时配置。 |
| `config/modules` | 模块配置。 |
| `src/infrastructure/settings/app_settings_loader.py` | 配置加载。 |
| `Dockerfile` | 镜像入口。 |
| `compose.yml` | 本地编排。 |
| `compose.production.yml` | 生产覆盖。 |
| `compose.production.small.yml` | 2 GiB 主机小规格资源上限覆盖。 |
| `deploy/production.sh` | 生产统一部署、回滚、备份、恢复、网关配置更新与空间清理脚本。 |
| `deploy/local-release-check.ps1` | 本机双仓发布预检与 CI 镜像等待脚本。 |

## 4. 核心结论
- `APP_ENV` 选择 development/test/production。
- 生产环境禁用 `.env` 读取；容器进程最终必须具备 `DATABASE_URL`、带密码的 `REDIS_URL`、带账号密码的 `RABBITMQ_URL`、不少于 32 字符且非示例值的 `JWT_SECRET`。`compose.production.yml` 通过 `POSTGRES_*`、`REDIS_PASSWORD`、`RABBITMQ_*` 拼装前三个连接串。
- `compose.yml` 本地暴露 `app`、PostgreSQL、Redis、RabbitMQ；`compose.production.yml` 对 PostgreSQL、Redis、RabbitMQ 与 `app` 均执行 `ports: !reset []` 关闭宿主机端口暴露，仅由 Caddy 暴露公网入口。
- Dockerfile healthcheck 会根据 `runtime.web.api_prefix` 拼接探活路径；默认检查严格就绪端点 `/health/ready`。
- `app` 必须保持 `User=app`、只读根文件系统、`cap_drop=ALL`、`no-new-privileges`、`PidsLimit=256`、1 GiB/2 CPU 上限和 `/tmp` 临时写边界。
- RabbitMQ 健康检查必须使用 `check_port_connectivity`；镜像必须包含 `funboost_config.py`、`nb_log_config.py`，生产日志入口必须指向 `/tmp/logs`。
- 生产任务拓扑已显式拆分：`app` 负责 Funboost producer-only 发布，常驻 `task-worker` 负责消费；两者使用相同 RabbitMQ 可靠拓扑和任务注册。

## 5. 结构说明
配置加载先由 `APP_ENV` 选择 environment 层级并合并 TOML，再应用非 production dotenv 和进程环境变量覆盖；部署入口通过 Compose 注入服务地址和密钥。

## 6. 工作流程
```mermaid
flowchart TD
    A["config/*.toml"] --> B["AppSettingsLoader"]
    C["process env"] --> B
    D[".env non-production only"] --> B
    B --> E["ApplicationSettings"]
    E --> F["FastApiAppAssembler"]
```

## 7. 关键实现
| 组件 | 文件 | 职责 |
| --- | --- | --- |
| `AppSettingsLoader._apply_dotenv_overrides` | `src/infrastructure/settings/app_settings_loader.py` | 应用环境变量覆盖。 |
| `SettingsSecurityValidator` | `src/infrastructure/settings/settings_security_validator.py` | 生产安全校验。 |
| `DatabaseMigrationCli` | `src/cli/run_database_migrations.py` | 部署迁移入口。 |

## 8. 如何修改或扩展
1. 新增配置时更新 base 和必要的 environment 覆盖。
2. 如为敏感项，添加环境变量覆盖并更新 example 文件。
3. 更新配置文档、运维清单和测试。

## 9. 测试覆盖
| 测试类型 | 文件 | 验证内容 |
| --- | --- | --- |
| unit | `test/unit_test/test_dotenv_settings_loader_unit.py` | dotenv 加载。 |
| initialization | `test/initialization_test/test_runtime_initialization.py` | 初始化。 |
| integration | `test/integration_test/test_security_production_integration.py` | 生产安全配置。 |

## 10. 常见问题
- 如果 production 启动失败，多数情况是必需环境变量缺失或密钥弱。
- 如果 Redis 运行期不可用，限流链路应返回统一 503 而不是 500；恢复 Redis 后 `/health/ready` 应重新返回 200。
- 推送后在本机执行 `powershell -ExecutionPolicy Bypass -File .\deploy\local-release-check.ps1 -StrictClean -WaitCi`。两个工作区须干净，预检核对 GitHub 主分支、密钥边界、Agent 发布字段、六组 Compose 配置和两个精确提交的构建。
- 在服务器执行预检打印的 `update` 命令，再执行 `bash deploy/production.sh status`。核对实际运行的镜像和 `releases` 台账。
- 切换失败且台账未前移时使用 `rollback current`。上线成功后发现回归时用 `rollback`。两者均要求数据库兼容。涉及数据库恢复或清理时，按照[生产运维指南](../../生产环境Docker一键部署与长期运维指南.md)操作。
- 本地 RabbitMQ 端口被占用或被系统策略拒绝时，先改用 `RABBITMQ_AMQP_HOST_PORT=55672` 与 `RABBITMQ_MANAGEMENT_HOST_PORT=15673` 重启 compose，再用同步后的 `RABBITMQ_TEST_URL` 执行 RabbitMQ 集成测试。
- 如果生产启动报 “producer-only”，检查 `config/runtime/task_runtime/task_runtime_production.toml`、`config/modules/task_module/task_module_production.toml` 与部署注入的任务后端覆盖策略，确认默认任务类型在当前后端存在启用声明。
- 生产环境 `compose.production.yml` 已通过 `profiles: !reset []` 使 `task-worker` 默认常驻启动；如果本地 `.env` 使用弱密钥导致 production fail closed，应注入正式密钥，不得降低安全校验。

## 11. 维护备注
配置/部署变更时同步检查 Docker 指南、环境变量文档和故障排查。

### 环境变量索引

| 变量名 | 用途 | 示例格式 |
| --- | --- | --- |
| `APP_ENV` | 选择配置环境。 | `development` / `test` / `production` |
| `DATABASE_URL` | 数据库连接串。 | `postgresql+psycopg://user:password@host:5432/db` |
| `REDIS_URL` | Redis 连接串；生产必须包含密码。 | `redis://:password@redis:6379/0` |
| `RABBITMQ_URL` | RabbitMQ 连接串；生产必须包含专用账号和密码，禁止 `guest/guest`。 | `amqp://user:password@rabbitmq:5672/%2F` |
| `JWT_SECRET` | JWT 密钥；生产至少 32 字符且不能使用示例/本地片段。 | 至少 32 字符的随机字符串 |
| `AUTH_BOOTSTRAP_ADMIN_PASSWORD` | 基础 Compose 插值要求非空。生产保持常驻引导关闭，初始化 CLI 使用独立的一次性密码。 | 由初始化脚本生成随机值 |
| `RUNTIME_WEB_API_PREFIX` | 覆盖 API 前缀。 | `/api` |
| `INITIAL_ADMIN_USERNAME` | 初始管理员 CLI 用户名。 | `admin` |
| `INITIAL_ADMIN_PASSWORD` | 初始管理员 CLI 密码；禁止写入日志或文档示例真实值。 | `<secret>` |
| `INITIAL_ADMIN_SUBJECT_ID` | 初始管理员主体 ID；为空时由仓储生成。 | `<uuid-or-id>` |
| `INITIAL_ADMIN_CONFIRM` | 初始管理员 CLI 静态确认短语。 | `create-initial-admin` |
| `INITIAL_ADMIN_ALLOW_PRODUCTION` | 生产环境显式允许执行初始管理员 CLI。 | `true` |
| `INITIAL_ADMIN_DATABASE_FINGERPRINT` | 生产目标库指纹，按当前 DSN 与 schema 计算后匹配。 | `<sha256-hex>` |
| `INITIAL_ADMIN_BOOTSTRAP_SECRET` | 生产一次性 bootstrap secret。 | `<one-time-secret>` |
| `INITIAL_ADMIN_BOOTSTRAP_SECRET_CONFIRM` | 生产一次性 bootstrap secret 二次确认；校验成功后从进程环境消费清除。 | `<one-time-secret>` |

## 12. 告警规则基线

> 修订时间：2026-07-20，与 `config/observability/alert_rules.yml` 一致；文档与规则文件冲突时以规则文件为准。

- 位置：`config/observability/alert_rules.yml`，随代码版本化；结构由 `src/core/observability_contract/alert_rule_contract.py` 契约约束，`AlertRuleCatalogLoader` 以 safe load 方式加载并校验。
- 部署边界：规则文件由外部 Prometheus 挂载引用（转写为 rule group），应用不承载告警执行。
- 指标开关：`config/runtime/metrics_runtime/*.toml` 的 `runtime.detail.include_*` 控制指标族注册；启用告警前确认 `runtime.metrics.header.enabled = true` 且相关指标族开关开启。

| 规则名 | 级别 | 语义 | 处置动作 |
| --- | --- | --- | --- |
| `http_5xx_error_rate_high` | critical | 5xx 错误率超过 5% 持续 5 分钟 | 查看结构化异常日志与最近发布/热更新记录，必要时回滚配置或版本 |
| `http_p95_latency_high` | warning | P95 延迟超过 1 秒持续 5 分钟 | 对照 `fastapi_runtime_saturation_ratio` 定位线程池/数据库/队列瓶颈，评估容量策略上限 |
| `runtime_ready_down` | critical | ready 指标掉线或抓取缺失持续 2 分钟 | 检查容器健康检查、`/health/ready` 依赖资源（数据库/Redis/RabbitMQ）状态并恢复 |
| `log_buffer_flush_failure_growing` | warning | 日志缓冲写失败 10 分钟窗口内增长 | 检查数据库可用性与连接池占用；确认 stdout 降级输出中的失败原因 |
| `audit_critical_write_failure` | critical | 审计关键事件即时落库失败 | 立即检查数据库写路径；审计完整性受损期间冻结高危管理操作，事后比对 stdout 降级输出补录审计 |
| `task_execution_failure_rate_high` | warning | 任务失败率超过 20% 持续 10 分钟 | 按 `task_name` 定位失败任务，查看 `task_failure` 日志与任务执行记录表中的错误信息 |

## 13. 相关文档
- [生产环境 Docker 一键部署与长期运维指南](../../生产环境Docker一键部署与长期运维指南.md)
- [项目文档总览](../README.md)
- [快速启动](../00_project_overview/quick_start.md)
- [Docker 启动运行指南](../../Docker启动运行指南.md)
- [可观测性与指标告警](../04_infrastructure/observability.md)
