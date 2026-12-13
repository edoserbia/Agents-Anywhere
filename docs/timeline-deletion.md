# 消息删除：从 item id 到消息身份

Reader 删除一条消息时，运行时本身没有删除能力：Codex、Claude Code 和 DSH 都只会
继续上报同一条 item。所以 AA 的删除是**本地标记**，而不是删运行时历史：

- `timeline_items.hidden_at`：item 已经落库时，标记在行上。
- `timeline_item_hides`：item 还没落库（乐观气泡被删、请求失败）时，用独立墓碑记住
  它，等运行时后来真的上报时不写进去。

这两处标记最初都按 `session_id` + item id 记。只要一条运行时线程在 AA 里只对应一个会话、
且投影的 item id 永远不变，这就够用；实际两者都不成立。

## 同一条线程对应多个会话

一条 Codex / Claude 线程在 AA 里可能对应**多个** `session` 行：

- Connector 扫描到线程时，用自己派生的稳定 id（`sess_codex_…`）上报；
- 从客户端新建、或以平台身份发起的会话，保留平台自己给的 id（例如 `sess_9jsg…`）。

两者携带同一个 `external_session_id`，投影的是同一批运行时 item。2.1.3 起删除会同时写入
线程作用域：新表 `timeline_thread_hides`，主键
`(connector_id, runtime, external_session_id, item_id)`，随 connector 级联删除
（`v2_45_jupiter`）。读路径排除这些 id，写路径也跳过它们，所以同线程的任何会话都不会再
写进被删的 item。

## 同一条消息的多个 id

item id 并不稳定，消息也可能被存成多份：

- **乐观气泡**：发送请求还没返回时，客户端显示 `optimistic-message:<id>`。此时删除只会
  记住这个临时 id；运行时后来上报的真实 item 是 `codex_item_…` 或 `dsh_…`，id 完全不同。
- **重试副本**：一次发送超时后客户端用新的 `clientMessageId` 重试，同一段文字以另一个
  item id 再落一份。
- **重新投影**：完整快照会用新的派生 id 重新投影历史消息，旧的 id 行被替换删掉。

2.1.6 起，删除在 `timeline_thread_hides.item_id` 里额外记录两类线程级身份，仍然不需要
数据库迁移：

| 键 | 来源 | 用途 |
| --- | --- | --- |
| `client-message:<clientMessageId>` | `TimelineSource.clientMessageId`，或从 `optimistic-message:` 解析 | 乐观气泡、真实 item、重试副本、重新投影共享同一个 key |
| `content:<role>:<contentHash>:<createdAt>` | 已删除行的 payload | 没有 clientMessageId 的历史消息；精确到消息，不误伤后来真正重发的同文消息 |
| `content:<role>:<contentHash>` | 同上 | 非用户消息的兜底指纹 |

删除流程：

1. 找到被点 item 所在线程的全部 AA 会话；
2. 按 item id、`clientMessageId`、`role` + `contentHash` 找出所有副本，逐行写
   `hidden_at`；
3. 每个副本写入自己的 item id、client-message key 和 content key；
4. API 的 `removedItemIds` 与实时事件返回完整 id 列表。

写路径（`sync_timeline_items`、`replace_timeline_snapshot`、`persist_buffered_timeline_items`、
`upsert_timeline_item`）在落库前比较条目的 `timeline_item_deletion_keys` 与
`hidden_deletion_keys`；命中任一身份就不写入。旧版本留下的 `optimistic-message:msg_…`
墓碑会在读取时解析成 client-message key，无需回填。

完整快照还会复用同一条 `role` + `contentHash` 的 assistant / system 行，不再为每次重新
投影新增一行；被复用的行不会进入删除集合。

## 已知边界

- 删除的实时事件（`removedItemIds`）仍然按发生删除的那个 `session_id` 广播。另一个
  设备如果同时打开的是同线程的**另一条**会话，需要等下一次读取（切会话或刷新）才会
  消失；标记已经写入，读到的结果是对的。
- 删除不会影响运行时历史、本地 rollout 文件或其他客户端自己的数据库；它只决定 AA
  时间线怎么显示。运行时已经开始的 turn 不会因为删除 AA 里的消息而停止或撤回。
- 用户消息没有 `clientMessageId`、也没有 `createdAt` 时，只能退回同内容指纹；这类历史
  数据极少数，必要时需要重新删除一次。
- 迁移只加表，不改已有行；被删过但已落库的 item 依赖新读路径过滤，不回填数据。
