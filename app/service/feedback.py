"""用户需求反馈编排服务：探活通道、转发反馈并落盘本地记录与截图副本。"""

import asyncio
from pathlib import Path
from typing import Any

import httpx

from app.config.feedback import FeedbackSettings
from app.config.middleware import MiddlewareSettings
from app.infrastructure.feedback_store import FeedbackConflictError, FeedbackFileError, SQLiteFeedbackStore
from app.infrastructure.middleware import MiddlewareClient
from app.schema.feedback import (
    ALLOWED_FEEDBACK_EXTENSIONS,
    FEEDBACK_MEDIA_TYPES,
    FeedbackChannelStatusResponse,
    FeedbackListResponse,
    FeedbackPublishRequest,
    FeedbackPublishResponse,
    FeedbackReadResponse,
    FeedbackRecordView,
)
from app.service.middleware_session import MiddlewareSessionService

_ACCEPTED_UPLOAD_CONTENT_TYPES = frozenset({
    'image/png',
    'image/jpeg',
    'image/jpg',
    'image/webp',
    'application/octet-stream',
})


class FeedbackServiceError(Exception):
    """对外可明确映射 HTTP 状态码的用户反馈业务或上游异常。"""

    def __init__(self, status_code: int, detail: Any):
        super().__init__(str(detail))
        self.status_code = status_code
        self.detail = detail


def _extract_error_detail(response: httpx.Response) -> Any:
    try:
        data = response.json()
    except ValueError:
        return None
    if isinstance(data, dict):
        return data.get('detail')
    return None


def _map_middleware_http_error(exc: httpx.HTTPStatusError) -> FeedbackServiceError:
    status = exc.response.status_code
    detail = _extract_error_detail(exc.response)

    if status == 401:
        return FeedbackServiceError(503, '中间件平台会话鉴权失败，请稍后重试')
    if status == 403:
        return FeedbackServiceError(503, '平台无权访问中间件反馈服务')
    if status == 409:
        # 保留中间件在重复提交时返回的 feedback_id，方便前端跳转或展示既有反馈。
        if isinstance(detail, dict) and isinstance(detail.get('message'), str) and isinstance(detail.get('feedback_id'), str):
            return FeedbackServiceError(409, {'message': detail['message'], 'feedback_id': detail['feedback_id']})
        if isinstance(detail, str) and detail.strip():
            return FeedbackServiceError(409, detail)
        return FeedbackServiceError(409, '反馈状态冲突，无法提交')
    if status == 413:
        return FeedbackServiceError(413, detail if isinstance(detail, str) and detail.strip() else '上传的截图文件超出大小限制')
    if status == 415:
        return FeedbackServiceError(415, detail if isinstance(detail, str) and detail.strip() else '仅支持 png、jpg、jpeg、webp 格式截图')
    if status == 422:
        return FeedbackServiceError(422, detail if isinstance(detail, str) and detail.strip() else '反馈参数校验失败')
    if status == 429:
        return FeedbackServiceError(429, '反馈请求过于频繁，请稍后重试')
    return FeedbackServiceError(503, '反馈服务暂不可用，请稍后重试')


class FeedbackService:
    """协调中间件反馈接口与本地 SQLite 持久化存储。"""

    def __init__(
        self,
        *,
        store: SQLiteFeedbackStore,
        middleware_session: MiddlewareSessionService,
        settings: FeedbackSettings,
        middleware_settings: MiddlewareSettings,
        client: MiddlewareClient | None = None,
        owns_client: bool = False,
    ):
        self._store = store
        self._middleware_session = middleware_session
        self._settings = settings
        self._middleware_settings = middleware_settings
        self._client = client
        self._owns_client = owns_client
        self._closed = False

    def _get_client(self) -> MiddlewareClient:
        if self._client is None:
            if not self._middleware_settings.base_url:
                raise FeedbackServiceError(503, '中间件服务地址未配置，反馈服务暂不可用')
            self._client = MiddlewareClient(
                str(self._middleware_settings.base_url),
                timeout_seconds=self._middleware_settings.request_timeout_seconds,
            )
            self._owns_client = True
        return self._client

    async def close(self) -> None:
        self._closed = True
        if self._owns_client and self._client is not None:
            await self._client.close()
        self._client = None

    async def _call_middleware(self, fn):
        """使用当前有效平台会话令牌调用中间件；遇到 401 失效旧令牌并按新令牌安全重试一次。"""
        if self._closed:
            raise FeedbackServiceError(503, '反馈服务正在关闭')
        token = self._middleware_session.get_access_token()
        if token is None:
            raise FeedbackServiceError(503, '中间件平台会话尚未就绪，请稍后重试')

        client = self._get_client()
        timeout = self._middleware_settings.request_timeout_seconds
        try:
            async with asyncio.timeout(timeout):
                return await fn(client, token)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 401:
                raise _map_middleware_http_error(exc) from exc
            self._middleware_session.invalidate_access_token(token)
            refreshed = self._middleware_session.get_access_token()
            if refreshed is None or refreshed == token:
                raise _map_middleware_http_error(exc) from exc
            try:
                async with asyncio.timeout(timeout):
                    return await fn(client, refreshed)
            except httpx.HTTPStatusError as retry_exc:
                raise _map_middleware_http_error(retry_exc) from retry_exc
            except (httpx.HTTPError, TimeoutError, ValueError) as retry_exc:
                raise FeedbackServiceError(503, '反馈服务暂不可用，请稍后重试') from retry_exc
        except (httpx.HTTPError, TimeoutError, ValueError) as exc:
            raise FeedbackServiceError(503, '反馈服务暂不可用，请稍后重试') from exc

    def _prepare_attachments(
        self,
        attachments: list[tuple[str, bytes, str | None]] | None,
    ) -> tuple[list[tuple[str, bytes, str, str]], list[bytes]]:
        if not attachments:
            return [], []
        max_files = self._settings.max_files
        max_file_bytes = self._settings.max_file_bytes
        if len(attachments) > max_files:
            raise FeedbackServiceError(422, f'单次最多上传 {max_files} 张截图')

        prepared_for_middleware: list[tuple[str, bytes, str, str]] = []
        raw_contents: list[bytes] = []
        for idx, (file_name, content_bytes, provided_content_type) in enumerate(attachments, start=1):
            ext = Path(file_name or '').suffix.lstrip('.').lower()
            if ext not in ALLOWED_FEEDBACK_EXTENSIONS:
                raise FeedbackServiceError(415, '仅支持 png、jpg、jpeg、webp 格式截图')
            if provided_content_type:
                normalized_type = provided_content_type.split(';')[0].strip().lower()
                if normalized_type not in _ACCEPTED_UPLOAD_CONTENT_TYPES:
                    raise FeedbackServiceError(415, '上传截图的 Content-Type 不受支持')
            if not content_bytes:
                raise FeedbackServiceError(422, f'第 {idx} 张截图文件内容不能为空')
            if len(content_bytes) > max_file_bytes:
                raise FeedbackServiceError(413, '单个截图文件超出大小限制')

            safe_name = Path(file_name or f'screenshot-{idx}.{ext}').name or f'screenshot-{idx}.{ext}'
            canonical_content_type = FEEDBACK_MEDIA_TYPES[ext]
            prepared_for_middleware.append((safe_name, content_bytes, ext, canonical_content_type))
            raw_contents.append(content_bytes)
        return prepared_for_middleware, raw_contents

    async def get_channel_status(self, *, userid: str) -> FeedbackChannelStatusResponse:
        """向中间件实时查询反馈通道状态及当前用户本批次的提交状态。"""
        upstream = await self._call_middleware(
            lambda client, token: client.get_feedback_channel_status(token=token, userid=userid)
        )
        return FeedbackChannelStatusResponse(
            enabled=upstream.enabled,
            batch_id=upstream.batch_id,
            created_at=upstream.created_at,
            updated_at=upstream.updated_at,
            has_submitted=upstream.has_submitted,
            feedback_id=upstream.feedback_id,
        )

    async def submit_feedback(
        self,
        *,
        userid: str,
        payload: FeedbackPublishRequest,
        attachments: list[tuple[str, bytes, str | None]] | None = None,
    ) -> FeedbackPublishResponse:
        """校验截图后向中间件提交反馈，并将提交结果和截图副本持久化到本地 SQLite。"""
        prepared_files, raw_contents = self._prepare_attachments(attachments)
        upstream = await self._call_middleware(
            lambda client, token: client.publish_feedback(
                token=token,
                userid=userid,
                page_url=payload.page_url,
                page_title=payload.page_title,
                category=payload.category.value,
                description=payload.description,
                suggestion=payload.suggestion,
                request_id=payload.request_id,
                files=prepared_files,
                timeout_seconds=self._middleware_settings.request_timeout_seconds,
            )
        )
        if upstream.feedback.userid != userid:
            raise FeedbackServiceError(502, '中间件返回的反馈归属用户与当前用户不一致')

        try:
            record = await asyncio.to_thread(
                self._store.save_submission,
                upstream.feedback,
                file_contents=raw_contents,
            )
        except (FeedbackConflictError, FeedbackFileError) as exc:
            raise FeedbackServiceError(409, str(exc)) from exc

        return FeedbackPublishResponse(
            status='published',
            duplicate=upstream.duplicate,
            feedback=record,
        )

    async def list_feedbacks(self, *, userid: str, limit: int = 50, offset: int = 0) -> FeedbackListResponse:
        """列出当前用户本地保存的反馈历史及未读处理结果计数。"""
        return await asyncio.to_thread(self._store.list_by_user, userid, limit=limit, offset=offset)

    async def get_feedback(self, *, userid: str, feedback_id: str) -> FeedbackRecordView:
        """按 feedback_id 读取当前用户的单条反馈详情。"""
        record = await asyncio.to_thread(self._store.get_by_user, userid, feedback_id)
        if record is None:
            raise FeedbackServiceError(404, '反馈记录不存在')
        return record

    async def mark_result_read(self, *, userid: str, feedback_id: str) -> FeedbackReadResponse:
        """将当前用户已收到处理结果的反馈标记为已读。"""
        try:
            result = await asyncio.to_thread(self._store.mark_result_read, userid, feedback_id)
        except FeedbackConflictError as exc:
            raise FeedbackServiceError(409, str(exc)) from exc
        if result is None:
            raise FeedbackServiceError(404, '反馈记录不存在')
        return result

    async def read_feedback_file(self, *, userid: str, feedback_id: str, file_id: str) -> tuple[bytes, str, str]:
        """读取当前用户所属反馈的本地截图附件内容。"""
        try:
            loaded = await asyncio.to_thread(self._store.read_file, userid, feedback_id, file_id)
        except FeedbackFileError as exc:
            raise FeedbackServiceError(409, str(exc)) from exc
        if loaded is None:
            raise FeedbackServiceError(404, '反馈截图不存在')
        return loaded
