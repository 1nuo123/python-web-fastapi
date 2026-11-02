# 0.166.0 协议审核

目标固定为 `0.166.0`，不批准 `0.164.0`、`0.165.0` 或版本区间。生成器记录的原生文件路径、平台、npm 来源和 SHA-256 均绑定本次生成输入；旧目录未覆盖。

- 官方生成物：JSON 321 文件，TypeScript 760 文件。
- JSON 原始 bundle SHA-256：`54d92f98bb4d078ea004d7865771c01b49494ed671a10e42287b6777331da464`。
- 原生文件 SHA-256：`9d563ee4e0441ff9d59d612013e0460ddf8e5709735c2d9f6b98b7ef8ca4eb42`。
- 相对 0.163.0，38 个既有 JSON 文档发生语义变化；新增 FeedbackSaveParams、FeedbackSaveResponse、ModelProviderError。
- ServerRequest 和各 Approval 命名文档语义一致。审批 probe 的摘要覆盖 ClientRequest、ServerNotification 等变化闭包，所以审批摘要发生变化，不能复用旧摘要。
- 保留现有 initialize 握手、方法效果及方法级重试政策；不自动重试 turn/start。
- 历史选择 `items_page`；method catalog 同时包含 thread/read、thread/turns/list、thread/items/list，experimental API 已开启。turn 和 item 分别使用其公开游标，item 请求携带 turnId。
- 新条目时间字段不投影到产品身份和排序；新增套餐取协议枚举；图片联合按产品 notice 安全退化；错误通过窄适配器映射，未知值保留通用失败路径。

本文件记录静态审核；候选根中的 approved 只用于经过同一 Registry 的隔离行为验收。正式目录晋升仍须真实 CLI、产品读取器、审批矩阵和清理证据全部成立，证据绑定本次兼容实现指纹，不以本文件代替运行结果。
