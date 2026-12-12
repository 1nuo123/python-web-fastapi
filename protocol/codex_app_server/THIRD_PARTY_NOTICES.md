# 第三方声明

`protocol/codex_app_server/<version>/json-schema` 与 `typescript` 由对应精确版本的 OpenAI Codex CLI 生成，仅用于协议兼容性审计和测试。Codex 的版权与许可证归其权利人所有。

发布前必须从固定官方 artifact 核对具体许可证文本、版本、下载来源和再分发条件；未完成核对时，manifest 不得进入生产 release matrix。

## 0.177.3

- 来源：[OpenAI Codex rust-v0.177.3](https://github.com/openai/codex/tree/rust-v0.177.3)，协议由该精确 CLI 生成。
- 本机安装来源：`@openai/codex@0.177.3` 的可选依赖别名 `@openai/codex-win32-x64`，实际包 `@openai/codex@0.177.3-win32-x64`；包元数据 license 为 Apache-2.0。
- 原生路径、目标平台及 SHA-256 由版本 manifest 的 generator 字段记录；JSON/TypeScript 摘要独立记录。
- 固定 tag 的完整许可证：[LICENSE-Codex-0.177.3.txt](LICENSE-Codex-0.177.3.txt)。生成物及许可证随 protocol/ 一并进入 Agent 和控制面发布物；不将其声明为本项目原创。本项目不在安装包中再分发 Codex CLI 原生文件。
