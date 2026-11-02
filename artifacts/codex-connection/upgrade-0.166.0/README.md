# Codex CLI 0.166.0 升级交付索引

本次保留 Nuxt → FastAPI → Agent WSS → 本机 stdio App Server 架构；仅批准精确的 0.145.0、0.162.0、0.163.0、0.166.0，不承诺中间版本区间。未使用 skill。

## 权威来源

- 各版本 manifest：审核状态、schema 摘要、方法、能力、历史策略。
- protocol/codex_app_server/release.json：发行推荐 CLI，不重复维护支持列表。
- AppServerProcessSupervisor：实际入口、实际 CLI 版本与实际生成 schema。
- CodexCompatibilityPolicy：连接与方法准入；READ_ONLY 仅保留管理连接和已有产品数据，不开放未经审核的上游读取。
- bootstrap：由 Registry 生成的安装输入；旧 expected_codex_version 不覆盖实际观测。

## 证据

release-evidence/ 保存本轮证据。CLI 和审批报告必须与发布门的当前实现指纹匹配；历史报告及失败保留在本目录其它位置，不改摘要冒充重跑。

- cli-<version>.json：真实执行、恢复权限、steer/interrupt、产品历史分页、缓存未命中和正文读取、游标失效、进程及线程清理。
- approvals[-extra]-<version>.json：每版八项真实审批，经 TLS/WSS、产品 actor、HTTP 决策、原 RPC 及 pending 清理。
- runtime-recovery-0.166.0.json：缺 CLI、恢复、未审核版本稳定管理连接、切回支持入口。
- connection-0.166.0.json：请求去重、在途结果断连、短断保进程、租约过期停机、恢复、撤销。
- error-observations-0.166.0.json：真实 schema 不匹配和未配置 provider；单独列出不能安全制造的错误。
- msi-http-product-chain.json：最终 MSI 解包 EXE 经公开 HTTP 创建线程、提交回合、查询原操作、接收权威历史终态及回复，保持原用户操作身份；新 App Server 复核持久历史并删除验收线程。报告绑定 EXE、CLI、实现及临时客户端摘要。

## 本轮实际发现

1. 未审核版本缺摘要曾掩盖成 runtime_unavailable；现在先判断实际版本。
2. CLI 入口变化曾被传输连续性保留旧进程；现在先确认退出，再重新观测与审核。
3. 生命周期验收仍假设 35 秒租约，但当前配置为 60 秒；现在按已收到的实际剩余租约计算观察边界，未调整产品参数。
4. 145 不同 turn 合法复用 item-1；分页身份按 (turnId,itemId) 核对，未改写原身份。
5. 恢复验收曾绕开产品权限参数注入；现在复用 AgentCommandPolicy 和 ProjectExecutionSettings。

## 限制与未决条件

- 未执行单元测试、全仓构建或浏览器验收；执行用户要求的真实 CLI、产品入口及审批验收。
- 没有真实策略容量耗尽或受管 provider 策略冲突环境；不将源码分类检查表述为真实业务通过。
- 早期 thread/delete 超时没有可恢复的原 thread 身份；后续列表未找到不等于已证明删除。原失败保留在 cli-0.166.0.json、cleanup-observation-1.json。
- 补充异常观测客户端发生过路径和方法调用错误；过程日志及报告保留。原缺失模型请求未重发，不能宣称该专用错误分类已在本机 provider 验证。
- 补充 HTTP 客户端最初缺 Origin、未带有效执行偏好，修正后一次历史读取 504 又使观察提前结束；各次失败保留于 `release-evidence/*-failed.*`。最终场景也记录一次 504，继续读取同一线程后收到终态；未重发 turn、未调整产品超时。早期场景的原回合已确认完成并单独清理，最终结果来自修正客户端后的新独立场景。
- 用户于 2026-11-02 明确线上由其部署，生产操作已交接，不再等待 SSH 连接信息。控制面尚未部署时，不替换已绑定 Agent、不更新网站下载清单，保留当前 0.1.47 元数据的一致性。

## 本轮最终本地结果

- 正式 Registry 已加载四版 approved 档案，推荐 0.166.0；候选与正式生成物原字节摘要一致。
- 最终实现指纹：`a79e7d6f9cd436ce48718b888513e8332885f247cf9729965ee4c7511220250e`。构建内发布门通过四版真实 CLI 和每版八项审批。`gate-inputs.json` 固定构建门使用的十二份报告及摘要；同输入下额外重跑结果不替换已经成功的门输入。
- 恢复两项、连接生命周期九项均通过。恢复场景通过后只修改了另一个长断场景的等待边界，业务实现与恢复场景未变，复用有效结果。
- 新内部 Agent 0.1.48 已构建。MSI 五个载荷摘要、EXE 内四版档案及最终解包 EXE 五项正常入口验收通过，已绑定发行仓库 `build-evidence.json`。
- 同一最终 EXE 的公开 HTTP 业务链通过，实际模型为 `gpt-6.1-sol`；收到 `completed` 终态和 `MSI_HTTP_CHAIN_OK` 正文，确认唯一用户消息的原操作身份、持久化及线程/进程清理。此补充证据沿用相同构建与实现指纹，不替换原已通过的发布门输入。
- 旧 0.145.0 期望配置下实际 0.166.0 已在包内 EXE 到达 command-ready；原 runner 的环境标签来自参考档案，真实版本由原进程日志确认，见 `legacy-reference-observation.json`。
- 复用已验证且摘要未变的上一版 EXE/MSI，Agent 0.1.47 + 明确 CLI 0.163.0 路径的五项隔离验收通过。
- 受影响 Python 语法/定向 Ruff、前端四文件格式/ESLint/定向类型，以及改动范围 Git diff 检查通过。只构建了交付需要的 Agent。

产物：[CodexRemoteAgent.msi](E:/python_web_fastapi/codex-remote-agent-releases/releases/0.1.48/CodexRemoteAgent.msi)。来源及产物验收：[build-evidence.json](E:/python_web_fastapi/codex-remote-agent-releases/releases/0.1.48/build-evidence.json)。机器可读本轮状态：`release-evidence/delivery.json`。

实际加载已验证于隔离的产品 FastAPI/WSS 组合根和最终 MSI 解包 EXE。当前已安装版本仍为 0.1.47；本轮没有部署、发布、覆盖安装或切换网站清单，因此**线上完整闭环尚未完成**。

## 用户接手的线上步骤

本轮源码、内部安装产物与隔离验收证据已交付；以下生产步骤由用户执行，尚未标记为通过。

完整可复制命令见 [DEPLOY_COMMANDS.md](E:/python_web_fastapi/work/artifacts/codex-connection/upgrade-0.166.0/DEPLOY_COMMANDS.md)，覆盖精确暂存、CI 等待、两轮部署、覆盖升级、资产发布、元数据同步及回滚。命令单仅经过语法与接线审查，没有执行其中的部署或发布命令。

1. 通过现有 `deploy/production.sh` 部署控制面兼容实现及完整协议目录，并部署本次改动的前端兼容提示。确认实际运行版本已加载四版档案，而非只更新源码文件。
2. 使用已交付的 `0.1.48` MSI 小范围覆盖升级；核对 host、key、工作区及状态保留，实际 CLI 为 `0.166.0` 且 schema 审核一致。已有设备不重新 setup 或重新绑定。
3. 从正常产品入口完成发送、审批、终态和历史读取，并验证所采用的生产回滚步骤。回退组合需指定已支持 CLI 的明确路径；内部 MSI 不支持直接降级，不能用会清理绑定的卸载冒充无损回滚。
4. 核验安装包摘要后发布不可变版本资产，再由现有 `src.cli.sync_codex_agent_internal_release_metadata` 同步下载清单，确认生产 API 的版本、URL 和 SHA-256 一致后开放下载。

补充边界：`test/unit_test/test_app_server_process_supervisor_unit.py` 仍引用旧构造参数/异常和旧只读断言，未在本次真实验收范围内迁移或运行，不能声称单元套件通过。原 MSI 的版本策略拒绝直接降级；本轮回退证据证明组合的隔离运行，不证明已绑定设备的 MSI 降级或生产回滚。生产恢复不能通过会清理绑定状态的卸载来冒充完成。
