# 助理消费、运行时与可靠交付

本文档说明个人助理如何通过 `agent-core` 原生持久化队列接收用户与跨助理消息、串行执行任务、在崩溃/重启后自动恢复队列并可靠交付到钉钉与目标助理。

---

## 1. 整体架构

```mermaid
flowchart LR
    Inbound["RobotInboundService<br/>钉钉入站 + MCP 转 PDF"] -->|"enqueue_user_message<br/>priority=10, merge=True"| Runtime["AssistantRuntimeService<br/>agent-core AgentRuntime + TreeAgent"]
    Runtime -->|"1B 原生提醒/心跳<br/>无状态队列恢复"| Sched["AssistantSchedulerRunner<br/>startup_recover + tick_once"]
    Runtime --> Hook["AssistantMessageRenderingHook<br/>钉钉正文转换"]
    Hook --> Outbox["assistant_deliveries Outbox"]
    Outbox --> Delivery["AssistantDeliveryService"]
    Delivery --> Robot["钉钉单聊机器人"]
    Delivery -->|"enqueue_assistant_message<br/>priority=5, merge=False"| Runtime
```

---

## 2. 核心组件与职责

1. **`AssistantRuntimeService`（`app/service/assistant_runtime.py`）**：
   - 基于 `agent_core.AgentRuntime(lease_seconds=...)` 与 `Models(VLLMClient, VLLMEmbedding, vllm_counter)`，按用户 `tree_id` 驻留 `TreeAgent(execution_mode='queue', workspace_retention='latest', persist_new_nodes=True)`，按助理强隔离持久化队列（`runtime_queue`）。
   - 提供 `enqueue_user_message(...)` 与 `enqueue_assistant_message(...)` 两个非阻塞入队入口：
     - **用户消息（`USER_MESSAGE_PRIORITY = 10`）**：入队前完成 `uploaded_files` 与 `assistant_tree_files` 登记（直接复用入站本地 `UploadFileStore` 引用），并按 `merge_with_previous=True`、`merge_separator='\n\n---\n\n'` 及容量/滑动时间窗配置（`merge_max_messages=20`、`merge_max_bytes=65536`、`merge_max_attachments=10`、`merge_interval_seconds=30`）在队内原子合并，同一任务的重复 `supplemental` 自动去重；
     - **跨助理消息（`ASSISTANT_MESSAGE_PRIORITY = 5`）**：设 `source='business'`、`merge_with_previous=False` 独立入队，允许目标员工已离职。
   - 通过 `build_assistant_tools` 装配全量模型可见工具，并统一注入 `AssistantMessageRenderingHook` 与 `on_final_deliver` 回调；通过 `_resolve_ledger_task_id` 读取 `current_tool_runtime()` 的 `agent-core` 任务 ID 并按需调用 `MySQLAssistantRepository.ensure_execution` 幂等补齐已终态确认的执行账本，满足 `assistant_deliveries` 外键约束。
   - 在支持原生 `dynamic_context_provider` 的 `agent-core` 中，将员工档案、主用户三分区画像与平台访问等级紧邻工作区之后按轮动态注入（仅旧版本回退到 `supplemental`）；并在 `get_agent` 执行 `restore` 前按 CAS 清理历史树 `runtime_session.heartbeat` 遗留字段，`tick_user` 冲突时复用已初始化的 `_session._scheduler`，避免升级重启反复报 `StorageConflict`。
   - 提供无状态只读方法 `try_queue_status(tree_id)`，以及支持优雅停机的 `close(graceful=True, timeout=...)`（停领新任务、限时收尾或安全中止并保留 `runtime_queue`）。
2. **`AssistantSchedulerRunner`（`app/service/assistant_runtime.py`）**：
   - **启动恢复（`startup_recover`）**：服务启动时先扫描并补发 `assistant_deliveries` 中未送达或可重试的 Outbox 记录（`flush_pending_deliveries`），再通过 `try_queue_status` 无状态筛选出 `ready_count > 0` 或 `lease_expired` 的助理，按需恢复并唤醒队列（`recover_queues(recover_unleased=True)`）。
   - **周期巡检（`tick_once`）**：Outbox 补发兜底 → 按助理隔离遍历（单助理模型调用或队列恢复失败仅记录告警 `userid`/`cause_type`/`cause_reason`，不中断本轮后续助理）→ 对有待处理项或过期租约的助理调用 `agent.resume(recover_expired=True)`（不跳过离职员工的助理队列）→ 对在职且队列空闲的助理在 `user_scope(userid)` 跨实例锁保护下执行 `tick_user`（驱动 1B 原生提醒与空闲心跳，并在心跳前自愈已终止的 `heartbeat_pending`）。
3. **跨助理消息与可靠交付（`app/service/assistant_delivery.py`、`app/service/assistant_file_delivery.py`）**：
   - `send_assistant_message` 在工具 `execute` 期凭 `current_tool_call_id` 幂等写入 `assistant_deliveries(destination='assistant')`，`after_commit` 触发 `flush` 调用 `enqueue_assistant_message`（以 `external_id=item.request_id` 幂等入队）直接进入目标助理 `runtime_queue`。
   - 发往钉钉用户前先标记 `delivery_unknown`，再核对员工在职状态与附件归属（`AssistantFileDeliveryService` 经 `MySQLAssistantRepository.find_file` + `UploadedFileRepository.get_owned` + `UploadFileStore` 双次校验），防止离职通知或越权附件发送。
4. **主用户画像定时同步（`app/service/assistant_portrait_sync.py`、`app/config/portrait_sync.py`）**：
   - 在 `ASSISTANT_PORTRAIT_SYNC_ENABLED=true` 且平台接入开启时随 FastAPI lifespan 启动 `AssistantPortraitSyncService`，周期汇总所有主用户三分区画像（`owner_userid == subject_userid`），按纯内容 SHA-256 摘要去重全表推送至中间件 `POST /api/user/portraits/full-table`（详情见[员工个人信息与助理私有画像](../../architecture/workflow/question-answering/assistant-personal-context.md)）。

---

## 3. 启动开关与验证状态

- 由环境变量 `ASSISTANT_ENABLED=true` 显式开启（默认 `false`），启用时要求同时启用中间件会话与钉钉机器人凭据；助理消息传递完全在本项目内部由 `agent-core` 完成，不依赖 `middleware-service` 助理队列。
- 验证状态：已通过 `tests/assistant_v2/test_assistant_e2e.py` 与 `tests/assistant_v2/test_assistant_tools.py` 自动化验证（SQLite + `agent-core` 原生队列 + Fake ChatProvider/Embedding + Mock MCP/DingTalk）；尚未执行真实钉钉单聊线上收发验收。
