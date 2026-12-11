# 助理消息队列接入

## 用途与迁移定位

个人助理消息队列已从 `middleware-service` 全面迁移至本项目内部，由 `agent-core` 的持久化 `TreeAgent(execution_mode='queue')` 队列直接托管，不再依赖中间件 `/api/assistant/tasks/*`、独立队列轮询消费者或附件 HTTP 中转。

实现集中在[助理运行时与调度器](../../../app/service/assistant_runtime.py)和[运行配置](../../../app/config/assistant_runtime.py)，已下线旧 HTTP 队列客户端与 `AssistantConsumer` 轮询层。助理初始上下文见[员工个人信息与助理私有画像](../../architecture/workflow/question-answering/assistant-personal-context.md)，机器人收发边界见[钉钉单聊机器人接入](dingtalk-robot.md)，存储契约见[个人助理存储契约](../../architecture/data/assistant-storage.md)。

---

## 核心队列机制

### 1. 助理级强隔离与严格优先级

每位员工通过 `assistants` 维护唯一的 `tree_id`，对应 `agent-core` `records` 表中独立 `scope` 下的 `runtime_queue`，不同助理的排队、执行与故障互不阻塞。四类任务的优先级从高到低保持与原体系一致：

1. **定时提醒**：由 `agent-core` `reminder_queue` 在领取下一任务前自动物化并抢占执行。
2. **用户消息（`USER_MESSAGE_PRIORITY = 10`）**：`RobotInboundService` 经 `enqueue_user_message` 提交，`source='user'`。
3. **跨助理消息（`ASSISTANT_MESSAGE_PRIORITY = 5`）**：`AssistantDeliveryService` 经 `enqueue_assistant_message` 提交，`source='business'`。
4. **空闲心跳**：仅在 `runtime_queue` 与 `reminder_queue` 均为空时由 `AssistantSchedulerRunner.tick_once` 触发。

### 2. 用户短消息合并与防膨胀

- **合并触发**：仅 `enqueue_user_message` 设置 `merge_with_previous=True`；`enqueue_assistant_message` 设 `merge_with_previous=False` 且 `agent-core` 禁止跨 `source` 合并，保证跨助理消息不与用户消息混并。
- **分隔与上下文去重**：使用纯 Markdown 分隔线 `\n\n---\n\n` 拼接各条消息正文（包含外部构造的来源头与单条附件标识）；员工档案、主用户三分区画像与平台访问等级主要通过 `agent-core` `dynamic_context_provider` 紧邻工作区之后按轮动态注入（每轮单份，不进入历史持久化消息），仅当逐条任务附带额外 `supplemental` 片段（或回退旧版 `agent-core`）时按片段保序去重，不因连续发消息而重复膨胀。
- **上限保护**：通过 `ASSISTANT_MERGE_MAX_MESSAGES`（默认 20）、`ASSISTANT_MERGE_MAX_BYTES`（默认 65536）、`ASSISTANT_MERGE_MAX_ATTACHMENTS`（默认 10）与 `ASSISTANT_MERGE_INTERVAL_SECONDS`（默认 30s 滑动间隔）限制单组合并规模；达到任一上限直接切分新任务，绝不越过前序待发消息向前合并。
- **幂等去重**：`enqueue_user_message` 以 `record.request_id`、`enqueue_assistant_message` 以 `assistant-delivery:{id}` 作为 `external_id` 提交 `agent-core`，确定性参数冲突转换为 `AssistantEnqueueError(..., conflict=True)`，传输或存储结果不明时抛出 `uncertain=True` 以便原样幂等重试。

### 3. 执行租约、崩溃恢复与优雅停机

- **在途执行租约**：`AgentRuntime(lease_seconds=...)` 在任务开始时与 `tree.active` 同事务写入 `active_lease`，执行期间每 `lease_seconds / 3` 自动续租；丢租立即停止执行以防止双写脑裂。
- **启动与周期恢复**：`AssistantSchedulerRunner.startup_recover()` 与 `tick_once()` 先通过只读 `try_queue_status(tree_id)` 筛选 `ready_count > 0` 或 `lease_expired` 的助理（不占用常驻池容量），按需调用 `agent.resume(recover_expired=True)` 收束僵尸任务并唤醒队列，同时配合 `flush_pending_deliveries()` 补发尚未送达的 `assistant_deliveries` Outbox 记录；对存在未排空队列的离职员工助理同样正常唤醒恢复。
- **优雅停机**：进程退出时调用 `AssistantRuntimeService.close(graceful=True, timeout=ASSISTANT_SHUTDOWN_TIMEOUT_SECONDS)`，停止领取新任务、限时等待当前在途任务收束、超时则干净中止并释放 `tree.active`，未执行队列持久化留待新进程启动恢复。

---

## 配置项

配置维护在 [配置模型](../../../app/config/assistant_runtime.py) 与 [.env.example](../../../.env.example)，进程环境变量优先于 `.env`：

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `ASSISTANT_MAX_FILES` | `10` | 单条消息允许的附件数量上限（兼容读取旧 `ASSISTANT_QUEUE_MAX_FILES`） |
| `ASSISTANT_MAX_FILE_BYTES` | `20971520` | 单个附件字节上限（兼容读取旧 `ASSISTANT_QUEUE_MAX_FILE_BYTES`） |
| `ASSISTANT_MERGE_MAX_MESSAGES` | `20` | 单组可合并用户消息最大条数 |
| `ASSISTANT_MERGE_MAX_BYTES` | `65536` | 单组可合并用户消息最大 UTF-8 字节数 |
| `ASSISTANT_MERGE_MAX_ATTACHMENTS` | `10` | 单组可合并附件总数上限 |
| `ASSISTANT_MERGE_INTERVAL_SECONDS` | `30` | 相邻合并用户消息的最大时间间隔（秒） |
| `ASSISTANT_LEASE_SECONDS` | `300` | `agent-core` 任务执行租约时长（秒） |
| `ASSISTANT_SHUTDOWN_TIMEOUT_SECONDS` | `30` | 停机时等待在途任务优雅收束的最大秒数 |

---

## 验证

已由 [个人助理端到端测试](../../../tests/assistant_v2/test_assistant_e2e.py)（基于 SQLite + 真实 `agent-core` 队列与 Fake Provider/DingTalk）完整验证入站直投留存、`\n\n---\n\n` 合并与优先级、`assistant_message` 跨助理闭环、崩溃租约恢复 + Outbox 补发以及 `graceful=True` 重启续跑；尚未执行线上真实 MySQL 与钉钉实库长跑验收。
