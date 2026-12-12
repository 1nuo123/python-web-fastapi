# Codex App Server 单版本发布

`release.json` 唯一指定目标 CLI；控制面、Agent、诊断、bootstrap 和发布检查使用同一个 Registry。不会扫描目录自动加入其他版本。目标版本、协议摘要、能力和方法均需匹配。旧 CLI 不启动 App Server，新版本未适配时也不发起上游调用。设备管理与已保存的产品数据独立于 CLI，不需要重新绑定。

## 更新协议

1. 从固定官方包定位原生程序，核实版本、授权和来源。在独立候选根生成快照：

   ```powershell
   uv run python -m scripts.codex.generate_app_server_schema --codex-bin <native-file> --expected-version <version> --protocol-root .tmp/codex-review --target-platform <platform> --binary-source <exact-package-source>
   ```

2. 候选默认为 blocked。在候选根的 release.json 指定该版本，核对握手、错误、条目、套餐、审批及 turns/list 和 items/list 分页契约。静态审核后将候选 manifest 设为 approved，允许开发接入；这不是发布验收。不要编辑官方 JSON 和 TypeScript。
3. 正式发布需要同一实现和二进制的真实证据。用 `cli_compatibility.py --protocol-root <candidate-root>`、`windows_connection.py --approval-matrix --protocol-root=<candidate-root>` 及其 `--approval-extra` 完成 CLI 和八项审批验收。证据包括分页、缓存未命中、UTF-8、过期游标、终态和清理。
4. 同步替换版本目录、发布指针、schema、许可证与来源。构建前执行 `uv run python -m scripts.codex.verify_compatibility_release [--evidence-root <reports>]`。旧版本或旧实现报告不可复用。
5. 同步发布控制面和助手，覆盖安装需保留设备身份、工作区和用户启动设置。真实 EXE/MSI 验收后才能更新网站下载元数据，不覆盖已发资产。回退以整套控制面、助手及对应 CLI 为单位，不并行开放两个 CLI。

运行时只信任实际入口。完全相同的原生程序按生成器 SHA-256 认定；其他同版本构建须现场生成并比对协议。CLI 更新在空闲边界重新握手。Windows 用户可在原有安装方式中更新 CLI，助手不改全局 CLI。
