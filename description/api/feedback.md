# 用户需求反馈 API

> **用途：** 本文档描述用户需求反馈的通道状态探活、反馈提交（JSON 与截图上传）、个人反馈历史与处理结果查询，以及已读确认接口契约。全局前缀、鉴权及错误格式见 [API 参考](readme.md)，截图文件读取接口见 [资源文件 API](resource.md#读取用户反馈截图)。

---

## 接口目录

| 接口 | 方法 | 完整路径 |
| --- | --- | --- |
| [查询反馈通道状态](#查询反馈通道状态) | `GET` | `/knowledge-accumulation/api/feedbacks/channel-status` |
| [发起用户反馈](#发起用户反馈) | `POST` | `/knowledge-accumulation/api/feedbacks` |
| [获取本人反馈列表](#获取本人反馈列表) | `GET` | `/knowledge-accumulation/api/feedbacks` |
| [获取本人单条反馈详情](#获取本人单条反馈详情) | `GET` | `/knowledge-accumulation/api/feedbacks/{feedback_id}` |
| [标记反馈结果已读](#标记反馈结果已读) | `POST` | `/knowledge-accumulation/api/feedbacks/{feedback_id}/read` |

所有接口均携带 `Authorization: Bearer <用户 access_token>`，由服务端通过 `AuthenticatedUserDependency` 自动绑定当前统一认证用户 `userid`；前端无需也不得透传他人 `userid`。所有响应均附带 `Cache-Control: no-store`。

---

## 业务流程与存储边界

1. 前端在展示反馈入口或提交表单前，先调用 `GET /feedbacks/channel-status` 向中间件确认全局反馈通道是否开启以及当前用户在本批次是否已提交。
2. 用户通过 `POST /feedbacks` 提交反馈（无截图使用 `application/json`，含截图使用 `multipart/form-data`）；后端校验后通过平台会话令牌转发至中间件 `POST /middleware-service/api/feedbacks/publish`，成功后将反馈主体及截图的 SHA-256 校验副本原子写入本地独立 SQLite（`FEEDBACK_DIRECTORY/feedbacks.db` 与 `FEEDBACK_DIRECTORY/files/`，默认 `data/feedback/`）。
3. 后台消费任务 `FeedbackResultConsumer` 按 `FEEDBACK_RESULT_POLL_INTERVAL_SECONDS`（默认 30s）定时从中间件拉取处理结果消息（每次最多 `FEEDBACK_RESULT_BATCH_SIZE` 条），核对目标平台代号后**先经 `asyncio.to_thread` 写入本地 SQLite**（若本地尚无原记录则创建 `orphan_result=1` 孤儿兜底记录），确认提交成功后才向中间件发送 `ack`。
4. **多次处理结果更新与幂等边界**：同一 `feedback_id` 支持接收多次来自中间件的更新结果（包括原 `deferred` 反馈结转修复，以及多点拆分反馈首次已为 `resolved` 后再次补充修复剩余点带来的新 `message_id`）。只要 `message_id` 为新值（或此前尚未收到结果），本地记录即更新为最新结论并**显式将 `result_read_at` 重置为 `NULL`**，使该记录重新计入 `unread_count` 提醒用户；若再次收到完全相同的 `message_id` 且状态与说明一致，则视为幂等重试并**保留现有 `result_read_at` 已读态**；同一 `message_id` 携带矛盾载荷、跨反馈复用 `message_id` 或归属 `userid` 不一致时，抛出冲突错误并保留原状态、不发送 `ack`。
5. 每次提交均视为独立反馈记录；本批次或后续批次重新提交与历史记录互不关联。本地记录长期保留，不做自动定时清理。

---

## 配置项

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `FEEDBACK_DIRECTORY` | `data/feedback` | 本地反馈 SQLite 数据库与截图副本存储根目录（测试须显式覆盖为临时目录，禁止写入 `data/`）。 |
| `FEEDBACK_RESULT_POLL_INTERVAL_SECONDS` | `30` | `FeedbackResultConsumer` 后台轮询中间件结果队列的间隔秒数。 |
| `FEEDBACK_RESULT_BATCH_SIZE` | `10` | 单次轮询最多认领并确认的反馈处理结果条数。 |
| `FEEDBACK_MAX_FILES` | `5` | 单条反馈允许上传的最大截图数量。 |
| `FEEDBACK_MAX_FILE_BYTES` | `10485760` | 单张反馈截图最大字节数（默认 10 MiB）。 |

配置由 [反馈配置模块](../../app/config/feedback.py) 管理，接入随 `MIDDLEWARE_BASE_URL` / `MIDDLEWARE_SECRET` 启用并自动装配至 [应用组合根](../../app/main.py)。

---

## 查询反馈通道状态

```http
GET /knowledge-accumulation/api/feedbacks/channel-status
Authorization: Bearer <用户 access_token>
```

禁止额外 query 或请求体（多余参数返回 `422`）。成功响应 `200 OK`：

```json
{
  "enabled": true,
  "batch_id": "20261201-batch-01",
  "created_at": "2026-12-01T08:00:00Z",
  "updated_at": "2026-12-01T08:00:00Z",
  "has_submitted": false,
  "feedback_id": null
}
```

当中间件反馈通道关闭且无活跃批次时，`enabled` 为 `false`，其余批次及提交状态字段为 `null`；当通道未接入中间件时返回 `503`。

---

## 发起用户反馈

```http
POST /knowledge-accumulation/api/feedbacks
Authorization: Bearer <用户 access_token>
```

### 请求方式

- **无截图附件**：使用 `Content-Type: application/json`。
- **含截图附件**：使用 `Content-Type: multipart/form-data`，文本字段不可重复，可选空白字符串（`page_title`、`suggestion`、`request_id`）按 `null` 归一化；`files` 字段最多上传 `FEEDBACK_MAX_FILES` 张（默认 5），单张不超过 `FEEDBACK_MAX_FILE_BYTES`（默认 10 MiB），支持 `png`、`jpg`、`jpeg`、`webp` 格式（按分块上限流式读取并在超限时直接返回 `413`）。

### 字段说明

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `page_url` | string | 是 | 用户发起反馈所在页面 URL（去空白后 1~512 字符）。 |
| `page_title` | string | 否 | 所在页面标题（1~128 字符）。 |
| `category` | enum | 是 | 反馈类别：`bug`、`feature` 或 `data_issue`。 |
| `description` | string | 是 | 问题描述或需求正文（去空白后 1~2000 字符）。 |
| `suggestion` | string | 否 | 用户建议方案（1~2000 字符）。 |
| `request_id` | string | 否 | 前端幂等请求编号（1~128 字符）。 |
| `files` | binary[] | 否 | 仅 `multipart/form-data` 支持，最多 5 张截图文件。 |

### 成功响应（`201 Created`）

```json
{
  "status": "published",
  "duplicate": false,
  "feedback": {
    "feedback_id": "fb-01",
    "batch_id": "20261201-batch-01",
    "userid": "alice",
    "page_url": "/contracts/123",
    "page_title": "合同详情页",
    "category": "bug",
    "description": "筛选项无法清空",
    "suggestion": "建议增加一键重置按钮",
    "request_id": null,
    "files": [
      {
        "file_id": "file-01",
        "file_extension": "png",
        "content_type": "image/png",
        "size_bytes": 10240
      }
    ],
    "result_status": "pending",
    "result_description": null,
    "result_received_at": null,
    "result_read_at": null,
    "is_unread": false,
    "created_at": "2026-12-01T08:10:00Z",
    "updated_at": "2026-12-01T08:10:00Z"
  }
}
```

### 错误响应

| 状态码 | 含义 |
| --- | --- |
| `401` | 用户访问令牌缺失、无效或已过期。 |
| `409` | 反馈通道未开启；或同批次同用户已提交（返回 `detail: {"message": ..., "feedback_id": ...}`）；或 `request_id` 内容冲突。 |
| `413` | 上传截图超出单文件大小上限。 |
| `415` | 非法提交 Content-Type 或截图扩展名/媒体类型不受支持。 |
| `422` | 参数缺失、超长、多余字段、空文件或附件数量超过上限。 |
| `429` | 中间件容量或限流触发，请稍后重试。 |
| `503` | 中间件会话未就绪或上游反馈服务暂不可用。 |

---

## 获取本人反馈列表

```http
GET /knowledge-accumulation/api/feedbacks?limit=50&offset=0
Authorization: Bearer <用户 access_token>
```

仅允许 `limit`（1~200，默认 50）与 `offset`（>=0，默认 0）两个查询参数。按 `created_at DESC, feedback_id DESC` 返回当前用户本地持久化保存的全部反馈及结果状态，响应包含 `total`、`unread_count`（满足 `result_status != 'pending'` 且 `result_read_at IS NULL` 的条数）与 `items`。

---

## 获取本人单条反馈详情

```http
GET /knowledge-accumulation/api/feedbacks/{feedback_id}
Authorization: Bearer <用户 access_token>
```

仅允许本人查询；不存在或归属其他用户时返回 `404`。

---

## 标记反馈结果已读

```http
POST /knowledge-accumulation/api/feedbacks/{feedback_id}/read
Authorization: Bearer <用户 access_token>
```

将已收到处理结果（`resolved`、`rejected` 或 `deferred`）的本人反馈标记为已读并记录 `result_read_at`。

- `200 OK`：返回 `{feedback_id, result_read_at, is_unread: false}`；同一结果阶段内重复调用幂等返回原已读时间；若后续收到同一 `feedback_id` 携带新 `message_id` 的更新结果，`result_read_at` 会自动重置为 `null`，用户可再次调用本接口标记最新结果已读。
- `404`：记录不存在或不属于当前用户。
- `409`：反馈尚处于 `pending` 等待结果状态，不可标记已读。
