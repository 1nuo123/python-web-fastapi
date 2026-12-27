# Codex App Server 调用契约

`release.json` 指向已验证的基线版本。保留 `0.177.3/` 中的官方 Schema、TypeScript、manifest 及许可证，供离线回归、旧 Agent 的精确档案比对和原生程序快速识别使用。运行中的新 Agent 使用 `used_protocol_contract.json` 检查实际调用分支。

从仓库根编译契约并核对基线。

```powershell
.venv/Scripts/python.exe scripts/codex/generate_used_protocol_contract.py --schema-root protocol/codex_app_server/0.177.3 --out protocol/codex_app_server/used_protocol_contract.json
```

新 CLI 先导出到临时目录，再以只读方式执行同一检查。

```powershell
codex app-server generate-json-schema --out .tmp/codex-schema
.venv/Scripts/python.exe -m scripts.codex.generate_used_protocol_contract --schema-root .tmp/codex-schema --check
```

全部 PASS 且满足版本策略时，用户可以直接更新 CLI。遇到 FAIL 或无法判定的分支时，根据原因码检查相应适配器、请求参数和读取路径。方法清单来自 `AppServerDefaultCatalog`。调用分支只在生成器中维护。基线的 `thread/read` 通过 `includeTurns` 查询元数据，分页的 `itemsView=full|notLoaded` 由 `thread/turns/list` 提供。修改实际调用后重新生成契约，保留上一代摘要，先更新控制面再更新 Agent。

核心读取、初始化、版本策略或摘要校验失败时仅可查看已保存数据。执行、配置、审批或通知不兼容时只开放已验证的在线读取。正文或单个可选方法不兼容时仅关闭对应功能。缓存只保存确定性的结构结论，版本限制、登录主体权限和执行租约按当前会话重新计算。

安装包构建入口运行 `generate_used_protocol_contract --check` 和 `verify_compatibility_release`。后者对照实际 CLI 和审批验收证据，只把调用契约、方法目录、求值器和适配器计入实现指纹。

新版控制面同时接受当前契约和上一个契约摘要。旧控制面仅接受基线的完整 Schema 摘要。Agent 命中已核准的基线原生程序时直接复用该摘要，其余同版本入口在生成 Schema 后记录实际目录摘要。新控制面仍按调用分支检查结果授权。更新求值逻辑或调用规则后，需在发布前重新采集与当前指纹匹配的 CLI 和审批验收证据。
