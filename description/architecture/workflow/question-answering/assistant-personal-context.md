# 员工个人信息与助理私有画像

本文档说明个人助理的员工背景与主用户画像主动注入、三分区画像结构、增删查工具契约及定时同步中间件边界。

---

## 1. 主用户动态上下文注入（员工背景 + 三分区画像）

- **注入内容**：`AssistantEmployeeContextLoader`（[`app/service/assistant_personal_context.py`](../../../../app/service/assistant_personal_context.py)）通过 `render_dynamic_context(...)` 按所属用户 `userid` 实时加载以下只读背景资料：
  1. **平台访问等级**：所属用户在各平台的非负访问等级。
  2. **员工个人信息**：姓名、用户 ID、在职状态、全部所属一级部门、职位、所属主管及主管 ID（来自 MySQL `employees`）。
  3. **主用户三分区画像**：通过 `AssistantPortraitRepository.list_owner_portraits(userid)` 与 `render_owner_portrait_context(...)` 渲染所属用户（`owner_userid == subject_userid`）在 `preference`、`work_scope`、`recent_work` 三个分区中的全部条目及稳定数字 `key`；若画像库读取异常，显式注入“主用户个人画像暂不可用，本次未加载”回执，绝不静默伪造空画像。
- **Prefix Cache 与注入位置**：
  - 不注入系统提示词，不改写 `WorkspacePayload` 四个工作区或已提交历史任务，对 `[system_prompt, history_messages]` 的跨轮 prefix cache 影响为零。
  - **优先原生动态回调**：当所装配 `agent-core` 支持 `AgentRuntime.create/restore(..., dynamic_context_provider=...)` 时，`AssistantRuntimeService.get_agent` 传入绑定 `user.userid` 的异步回调，在用户消息、跨助理消息、定时提醒与空闲心跳 4 类轮次执行期实时加载并贴近工作区渲染，同时 `_build_supplemental` 自动省略重复字段。
  - **自动回退**：当当前 `agent-core` 尚未提供 `dynamic_context_provider` 时，`enqueue_user_message` / `enqueue_assistant_message` 自动通过 `_build_supplemental` 写入 `supplemental`（相同片段在多条用户消息合并时自动去重）。
- **自定义心跳引导**：`SchedulerSettings` 接入 `ASSISTANT_HEARTBEAT_MESSAGE`（[`app/agent/assistant/prompt/__init__.py`](../../../../app/agent/assistant/prompt/__init__.py)），引导模型在空闲心跳时结合记忆、待办与当前主用户三分区画像按实际需要补充新增或清理过时条目；无需要变更的内容时不必勉强修改，也无需无故打扰用户。
- **探索模式只读边界**：探索模式不直连本地私有画像库，不接触其他助理画像，也不提供写/删画像工具；当接入中间件后，仅通过 `ExplorationUserContextLoader`（[`app/service/exploration_user_context.py`](../../../../app/service/exploration_user_context.py)）只读拉取中间件 `/api/user/info` 中已同步的主用户基础资料与三分区画像并紧随工作区注入，配合 `_EXPLORATION_USER_PORTRAIT_PROMPT` 遵守只读与事实边界。

---

## 2. 三分区私有画像与同事检索工具

所有画像对象统一按 `section` 划分为三个分区：

| 分区标识（`section`） | 中文名称 | 用途边界 |
| --- | --- | --- |
| `preference` | 用户偏好区 | 沟通风格、答复格式偏好、称呼与协作习惯。 |
| `work_scope` | 主要工作范围区 | 长期岗位职责、核心业务域，明确该用户是干什么的。 |
| `recent_work` | 近期工作区 | 当前阶段重点跟进事项或短期目标；过时后应及时清理。 |

三条画像内容质量硬约束（详见 `ASSISTANT_PORTRAIT_PROMPT` 与 `AddPortraitArguments.content`）：
1. **脱离上下文独立可读**：写清对象/项目/系统全称与适用条件，禁止保留对话代词；
2. **绝对日期替代相对时间词**：禁止写入“今天/本周/下周/周五/下个月”等相对时间；
3. **单条聚焦活跃事项**：`recent_work` 仅记当下推进或待推进的新事项，删除旧事后不把已结束旧事写回新条目。

工具契约与实现（均已接入 `FeedbackOnlyHook` 渲染模型可见正文）：

| 工具名 | 源码位置 | 职责 |
| --- | --- | --- |
| `search_assistants` / `view_assistant_query` | `app/agent/assistant/tool/{search_assistants,view_assistant_query}.py` | 检索本项目在职员工与助理标识并分页查看。 |
| `search_portraits` / `view_portrait_query` | [`portrait_query.py`](../../../../app/agent/assistant/tool/portrait_query.py) | 按员工姓名及可选 `section` 检索当前助理私有画像，按对象 → 三分区分层分页展示。 |
| `add_portrait` / `delete_portrait` | [`portrait_mutation.py`](../../../../app/agent/assistant/tool/portrait_mutation.py) | 按 `(section, content)` 追加或按稳定数字 `key` 单条删除；凭 `agent-core` `current_tool_call_id` 与 `_resolve_ledger_task_id` 补齐 `assistant_task_executions` 外键后幂等直写落库（更新主用户画像可直接凭上下文注入的 `key` 操作）。 |

---

## 3. 定时同步主用户画像到中间件

- **同步范围**：`AssistantPortraitSyncService`（[`app/service/assistant_portrait_sync.py`](../../../../app/service/assistant_portrait_sync.py)）仅调用 `list_all_owner_portraits()` 抽取 `owner_userid == subject_userid` 的非空主用户三分区画像正文列表，**不同步**对其他助理的私有评估画像。
- **配置与去重**：受 `ASSISTANT_PORTRAIT_SYNC_ENABLED`、`ASSISTANT_PORTRAIT_SYNC_INTERVAL_SECONDS`、`ASSISTANT_PORTRAIT_SYNC_OPERATION_TIMEOUT_SECONDS`（[`app/config/portrait_sync.py`](../../../../app/config/portrait_sync.py)）控制；按 `(userid, preference, work_scope, recent_work)` 纯内容计算 SHA-256 摘要，内容未变化时跳过推送；若全部清空也会同步 `[]` 以清理中间件侧残留。
- **出站端点**：通过 `MiddlewareClient.replace_user_portraits` 向 `POST middleware-service/api/user/portraits/full-table` 推送 `MiddlewareUserPortrait` 列表；401 时失效本地平台会话 token 等待重登，网络或 4xx/5xx 异常仅记录脱敏日志并在下个周期重试。

---

## 4. 隔离与安全约束

- 画像严格按 `owner_userid` 隔离，任何助理只能读写所属用户自己的私有画像，不能跨用户查询或修改。
- 新增与删除均基于 `(task_id, operation_hash)` 唯一约束幂等去重，`PortraitMutationTools` 通过 `resolve_portrait_task_id` 确保 `task_id` 在 `assistant_task_executions` 中有效登记，避免 `'tool_call'` 触发外键约束错误。
