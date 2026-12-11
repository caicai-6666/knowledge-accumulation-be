# 助理空闲心跳（1B agent-core 原生方案）

本文档说明个人助理基于 `agent-core` 原生 `AgentScheduler` 与原生空转裁剪（`_prune()`）的空闲心跳机制。

---

## 1. 设计决策（1B）

个人助理已移除旧版 `AssistantHeartbeatScheduler` 及 `assistant_pruning.py`，改由 `agent-core` 原生调度器托管空闲心跳：

- **配置映射**：`app/main.py` 与 `AssistantRuntimeService`（[`app/service/assistant_runtime.py`](../../../app/service/assistant_runtime.py)）将 `AssistantRuntimeSettings.heartbeat_interval_seconds`（`-1` 关闭，正整数为全局心跳间隔秒数）、`heartbeat_poll_seconds` 与自定义 `heartbeat_message=ASSISTANT_HEARTBEAT_MESSAGE`（[`app/agent/assistant/prompt/__init__.py`](../../../app/agent/assistant/prompt/__init__.py)）封装为 `agent_core.SchedulerSettings`，在 `AgentRuntime.create/restore` 时绑定到每位助理的 `TreeAgent`。
- **自定义心跳画像维护引导**：`ASSISTANT_HEARTBEAT_MESSAGE` 引导助理在空闲心跳触发时先核对近期对话与工作区记录，判断主用户偏好、主要工作范围或近期工作是否值得补充、更新或清理冗余项（自包含表达、明确绝对日期、仅保留仍在推进的近期事项），同时遵守无重要事项时不主动打扰用户（`send_to_user=False`）。
- **全局巡检与历史策略清理**：`AssistantSchedulerRunner` 周期遍历 `assistants` 中 `enabled=1` 的助理，排除已离职员工后在 `user_scope(userid)` 锁内调用 `tick_user`。为兼容升级前历史树在 `records` 中遗留的 `runtime_session.heartbeat` 配置导致重启 `StorageConflict`，`AssistantRuntimeService.get_agent` 在 `restore` 前会通过 CAS 清理 `runtime_session` 中的旧 `heartbeat` 字段；若外部会话已绑定调度器，`tick_user` 直接复用已有 `_session._scheduler` 实例，避免无参二次构造冲突。

---

## 2. 原生空转裁剪（`prune_current_task`）

- 个人助理定制的 `AssistantFinishTask`（`app/agent/assistant/tool/finish_task.py`）完整满足 `agent_core.core.tool.heartbeat.supports_heartbeat_pruning` 契约（参数含 `send_to_user`、`prune_current_task`、`file_ids`，`output_kind='final'` 且 `deliver_output is not None`）。
- 当心跳任务检查已有记忆与工作区后确认无须行动、未调用修改类工具且未产生值得保留的新结论时，模型可调用 `finish_task(content='...', send_to_user=False, prune_current_task=True)`。
- `agent-core` 校验通过后执行原生 `_prune()`，清除本次空转心跳节点，不污染历史记忆与工作区，也不向用户发送多余消息；若确有需要告知用户的事项，则置 `send_to_user=True, prune_current_task=False`，经钉钉正文转换与 `assistant_deliveries` 可靠送达。

---

## 3. 验证状态

- 已在 `tests/assistant_v2/test_assistant_e2e.py` 中通过 SQLite + Mock DingTalk 验证 `SchedulerSettings(heartbeat_interval_seconds=1)` 下空闲心跳触发及 `prune_current_task=True` 原生 `_prune()` 裁剪（`TreeView.nodes` 数量不变、零多余钉钉消息），并在 `tests/assistant_v2/test_assistant_tools.py` 中断言 `supports_heartbeat_pruning(AssistantFinishTask) == True`。
- 已在 [`tests/test_portrait_upgrade.py`](../../../tests/test_portrait_upgrade.py) 中验证 `SchedulerSettings.heartbeat_message` 默认注入 `ASSISTANT_HEARTBEAT_MESSAGE`，以及 `test_legacy_runtime_session_heartbeat_is_cleaned_before_restore_and_tick` 对历史 `runtime_session.heartbeat` 清理与 `tick_user` 调度器复用逻辑。
- 尚未在真实钉钉环境执行线上心跳投递验收。
