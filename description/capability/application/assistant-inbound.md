# 钉钉消息入站与附件转换

本文档说明钉钉单聊机器人入站消息的去重、附件经 MCP 转 PDF、引用复用及顺序提交至 `agent-core` 助理持久化队列的流程。

---

## 1. 入站主流程

`RobotInboundService`（`app/service/robot_inbound.py`）接收 `DingTalkRobotStream` 推送的可信单聊消息：

1. **去重与入站账本**：在 `RobotInboxRepository`（`assistant_robot_inbox` 表，`robot-inbox` + `robot-user` 命名锁）中按 `request_id` 幂等登记，保留 `arrival_sequence` 保证同用户消息严格按到达顺序入队。
2. **首次建档与中央登记**：若发送方为尚未建档的真实员工，通过 `EmployeeOnboardingService` 补齐员工档案与头像后再继续处理，并通过 `MiddlewareUserSyncService` 确保中央用户记录存在。
3. **引用消息复用**：`RobotReplyFileResolver`（`app/service/robot_reply_file.py`）优先通过 `RobotInboxRepository.find_published_message` 与 `MySQLAssistantRepository.find_tree_id` / `find_file` 核对本地已发布入站消息与助理树附件（未命中时回退历史 `assistant_task_executions` 记录），命中且通过 `validate_pdf` 时直接复用，不重复下载转码。
4. **附件异步转 PDF（MCP）**：
   - `app/infrastructure/robot_attachment.py` 提供 `to_pdf_async(part, content, mcp_client, *, max_bytes)`，调用外部 `MCPClientManager.convert_file(..., operation='auto')` 将图片及 Office 文档统一转为 PDF，并经 `validate_pdf`（复用 `agent_core.infrastructure.pdf_lock.serialized_pdf_operation` + PyMuPDF）校验。
   - **错误分层**：`converter_unavailable` / `font_unavailable` / `converter_busy` / `conversion_timeout` / 传输不可用或未装配 MCP 客户端 → 抛出 `AttachmentConversionUnavailable`（不拒收、可重试）；不支持格式、损坏/加密或体积超限 → 抛出 `AttachmentRejected`（整条拒收并回复原因）。
   - **附件引用渲染**：使用 `agent_core.core.context_rendering.attachment.render_attachments`。
5. **本地入队与附件留存边界**：入站后台任务校验本地 PDF 哈希后，直接调用 `AssistantRuntimeService.enqueue_user_message(...)`，在提交 `TreeAgent.generate` 前将同一份本地 `UploadFileStore` 引用幂等登记到 `uploaded_files` 与 `assistant_tree_files`，消除向外部队列上传再下载的冗余往返；发布成功（`published`）后长期保留本地文件与 `record.files` 供助理阅读和引用回复复用，仅在整条拒收（`rejected`）后清理临时文件。

---

## 2. 依赖与验证状态

- 依赖外部 `knowledge-accumulation-mcp-server` 提供 `file_conversion` 工具，不再依赖外部队列或历史 `app/infrastructure/file_conversion/`。
- 验证状态：`tests/assistant_v2/test_robot_attachment.py` 与 `tests/assistant_v2/test_assistant_e2e.py` 已覆盖 `to_pdf_async`、体积超限、错误分层、`RobotInboundService` 入队留存与 `RobotReplyFileResolver` 引用复用；真实钉钉机器人入站收发未执行线上验收。
