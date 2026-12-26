# DSH Bridge 2.0（MeshCall）— 本分支实现

本分支接入 DSH NEXT（DSH 0.3.0-rc.2，Bridge 2.2.0）使用的 MeshCall 本机协议，
替换 1.0 的手写 TCP JSON-RPC。1.0 的契约文档保留只读，旧插件仍可通过
`dsh-bridge-next` 独立使用，但 Connector 2.2.0 只实现 2.0。

## 拓扑

- Connector 进程启动一个 MeshCall `LocalRouter`，端点文件为
  `~/.agents-anywhere/router/<instanceId>.sock`（Windows 为命名管道）。
  Router 随 Connector 退出，意外退出由 Connector 监督重启。
- Connector 注册 `aa.local.v2.Logs` 与 `aa.dsh.v2.Sync`，并在
  `~/.agents-anywhere/dsh-bridge/connector.json` 发布 rendezvous：

```json
{
  "version": 2,
  "protocol": "meshcall",
  "instanceId": "4f1a…",
  "pid": 12345,
  "endpoint": {"unixPath": "/Users/me/.agents-anywhere/router/4f1a….sock"},
  "key": "mk_dsh-bridge_…"
}
```

- DSH 插件（DSH NEXT 内置的 `agents-anywhere-bridge-next`）读取该文件，连接
  Router 并注册 `aa.dsh.v2.Bridge`。`instanceId` 或 `key` 变化时插件切换到新
  Router；Connector 退出时删除自己的 rendezvous。

本分支**不把 Control 迁到 MeshCall**：桌面客户端仍使用
`anywhere-cli rpc` 的 JSON-RPC 控制通道，MeshCall Router 只承载 DSH 同步、
日志与 DSH Bridge。两套通道并行运行。

## 服务

- `aa.dsh.v2.Bridge`（插件提供）：`initialize`、`ping`、
  `getRuntimeCapabilities`、`listSessions`、`getSessionSnapshot`、
  `getSessionState`、`getSessionCapabilities`、`listModels`、
  `listPermissions`、`listAgentPresets`、`startTurn`、
  `createAndStartSession`、`interruptSession`、`refreshSync` 等。
  协议版本固定为 2.x。
- `aa.dsh.v2.Sync`（Connector 提供）：`ingestBatch`、`loadCheckpoint`、
  `saveCheckpoint`、`deleteCheckpoint`、`ingestSnapshot`。快照由插件分页送入
  后，本分支把它转成按页的 `timeline.sync` 通知上传；第一页带
  `complete: true`，后续页只追加。这样 2.2.0 Connector 在 2.1.7 Server 上
  也能同步大历史，不依赖新的 Server 快照端点。
- `aa.local.v2.Logs`（Connector 提供）：`write`、`read`、`tail`、`clear`；
  见 [logs.md](logs.md)。

## 本分支未实现的上游能力

- DSH 原生 Plan 服务（`getPlanning` / `setPlanning`）与跨端计划确认；
- `aa.local.v2.Control` MeshCall 通道迁移；
- 模型目录按 provider 分组的 `group` 字段；
- Runtime 状态的 `phase` 字段；
- 上游 Server 的分页快照 `snapshotRange` 端点。

插件仍可返回这些能力的声明；Connector 会忽略它不实现的部分，当前端只展示
可用的会话、模型、权限与交互能力。

DSH NEXT 的投影版本 3 还可能在 `notifications` 批次中发送原生
`planning.observed`。未实现统一 Plan 的 Connector 确认并跳过这条内部观察，
不转发给 Server；同批和后续的时间线及轮次状态仍须正常处理。未知的其他
通知及无效的必需通知仍按协议拒绝。
