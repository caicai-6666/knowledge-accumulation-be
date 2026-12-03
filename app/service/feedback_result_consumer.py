"""定时从中间件拉取用户反馈处理结果并在本地确认落库后再执行 ack。"""

import asyncio
import logging

import httpx

from app.config.feedback import FeedbackSettings
from app.config.middleware import MiddlewareSettings
from app.infrastructure.feedback_store import SQLiteFeedbackStore
from app.infrastructure.middleware import MiddlewareClient
from app.service.middleware_session import MiddlewareSessionService

logger = logging.getLogger(__name__)


class FeedbackResultConsumer:
    """循环消费反馈处理结果队列；本地 SQLite 事务成功落库后才向中间件发送 ack。"""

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
        self._task: asyncio.Task[None] | None = None
        self._closed = False
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        if self._closed:
            raise RuntimeError('用户反馈结果消费服务已关闭')
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name='feedback-result-consumer')

    async def _run(self) -> None:
        while not self._closed:
            try:
                await self.scan_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # 严禁输出响应正文、令牌或用户反馈正文；异常消息不 ack、不跳过。
                logger.warning(
                    '拉取或确认用户反馈处理结果失败：error_type=%s status=%s',
                    type(exc).__name__,
                    exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None,
                )
            await asyncio.sleep(self._settings.result_poll_interval_seconds)

    async def _request(self, method, *, token, **kwargs):
        try:
            async with asyncio.timeout(self._middleware_settings.request_timeout_seconds):
                return await method(token=token, **kwargs)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 401:
                self._middleware_session.invalidate_access_token(token)
            raise

    async def scan_once(self) -> int:
        async with self._lock:
            if self._closed or not self._middleware_settings.base_url:
                return 0
            processed = 0
            for _ in range(self._settings.result_batch_size):
                token = self._middleware_session.get_access_token()
                if token is None:
                    return processed
                if self._client is None:
                    self._client = MiddlewareClient(
                        str(self._middleware_settings.base_url),
                        timeout_seconds=self._middleware_settings.request_timeout_seconds,
                    )
                    self._owns_client = True
                delivery = await self._request(self._client.pull_feedback_result, token=token)
                if delivery is None:
                    return processed
                if delivery.message.target_platform_code != self._middleware_settings.platform_code:
                    raise ValueError('反馈处理结果目标平台与当前平台不一致')

                # 必须先将结果写入本地 SQLite，确认后再向中间件提交 ack，防止提前确认丢消息。
                await asyncio.to_thread(self._store.receive_result, delivery.message)
                token = self._middleware_session.get_access_token()
                if token is None:
                    return processed
                await self._request(
                    self._client.ack_feedback_result,
                    token=token,
                    message_id=delivery.message.message_id,
                )
                processed += 1
            return processed

    async def close(self) -> None:
        self._closed = True
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        if self._owns_client and self._client is not None:
            await self._client.close()
        self._client = None
