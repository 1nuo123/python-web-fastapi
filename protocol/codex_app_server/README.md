# Codex App Server 协议维护

版本目录中的 manifest 是审核事实；`release.json` 仅选择推荐 CLI 版本，不重复维护支持列表和摘要。Registry 负责精确版本、审核状态、生成物摘要和历史能力一致性校验。实际运行版本始终由监督器观测，bootstrap 中的期望版本不能替代实际版本。

## 新增版本

1. 固定官方原生 artifact，核对版本、平台、包来源、SHA-256 和许可证，不使用动态 latest。
2. 在隔离候选根生成全新快照：

   ```powershell
   uv run python -m scripts.codex.generate_app_server_schema --codex-bin <native-file> --expected-version <version> --protocol-root .tmp/codex-review --target-platform <platform> --binary-source <exact-package-source> --history-strategy items_page
   ```

3. 生成器禁止覆盖旧目录；候选初始 blocked，保留官方 JSON、TypeScript、数量、摘要、原生路径和来源。默认方法目录只是审核起点。
4. 审核官方版本差异及产品消费闭包，包括握手、错误、条目联合、套餐、审批、历史策略和方法级重试。分页策略必须同时具备所需方法和 experimental API。
5. 静态审核后，仅在隔离候选根将 manifest 改为 approved，以正常 Registry 接入 CLI 和产品审批验收。生产入口没有跳过检查开关。
6. `cli_compatibility.py --protocol-root <candidate-root>` 验证真实 CLI、终态和历史；`windows_connection.py --approval-matrix --protocol-root=<candidate-root>` 验证 HTTP 决定至原 RPC，`--approval-extra` 补其余矩阵。输出新报告，保留旧报告和失败事实；使用 `--approval-resume` 只复用输入身份匹配的已通过场景。
7. items_page 必须有真实 turn/item 独立分页、turnId 归属、升降序/空边界，以及没有 timeline 缓存命中的产品有界读取器、续页、UTF-8 正文和失效游标证据。
8. 验收通过后将候选原字节晋升正式版本目录，再更新 release.json 推荐。协议与公共实现变化后，旧版证据必须按新指纹重验，不能改摘要冒充通过。
9. `uv run python -m scripts.codex.verify_compatibility_release [--evidence-root <reports>]` 逐个检查 approved 档案对应的 CLI 和八项审批证据。构建入口必须先过该门。报告绑定精确 CLI、实际 artifact、schema 摘要、兼容实现及验收程序指纹、场景版本、模型和清理。

## 发行与回滚

安装、开发构建、内部包和工作流经 Registry 选择已审核推荐档案，再生成 bootstrap。正式与开发入口复用相同业务实现；Agent 协议不随 CLI 升级。

控制面及 Agent 都必须加载同一审核档案。完成最终 EXE/MSI 验收、覆盖升级并保留 host/key/workspaces/state 后，才更新网站下载清单。内部版本资产不可覆盖。

回滚保留上一版控制面、Agent 安装包和可信已审核 CLI。必要时给 Agent 指定旧 CLI 的明确路径，不修改用户全局 CLI，不删除绑定和任务。结果不明的操作先查询原操作结果。

弃用可改 deprecated；当前与 blocked 一样不开放上游调用，仅保留管理连接及已有数据查看。未来若要开放只读，需要单独审核契约与读取证据；未知版本不因方法名含 read 自动放行上游调用。紧急阻断使用 blocked；删除档案需要单独评审。

官方生成物不得手改。Docker 和 Agent 发布包携带整个 protocol/ 目录，许可证及固定来源见 THIRD_PARTY_NOTICES.md。
