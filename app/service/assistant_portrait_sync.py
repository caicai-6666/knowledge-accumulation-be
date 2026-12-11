"""定时将主用户三分区私有画像全表同步到中间件，按纯内容摘要去重推送。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
import hashlib
import json
import logging
from typing import Any

import httpx

from app.config.portrait_sync import PortraitSyncSettings
from app.infrastructure.middleware import MiddlewareClient
from app.model.assistant_portrait import OwnerPortraitSnapshot
from app.model.middleware_user import MiddlewareUserPortrait
from app.model.question_tree import utc_now
from app.service.middleware_session import MiddlewareSessionService

logger = logging.getLogger(__name__)


def _snapshot_digest(items: list[MiddlewareUserPortrait]) -> str:
    payload = [
        [item.userid, item.preference, item.work_scope, item.recent_work]
        for item in sorted(items, key=lambda row: row.userid)
    ]
    raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def _to_middleware_portraits(
    snapshots: list[OwnerPortraitSnapshot],
    *,
    synced_at: datetime,
) -> list[MiddlewareUserPortrait]:
    items: list[MiddlewareUserPortrait] = []
    for snap in snapshots:
        if snap.is_empty:
            continue
        items.append(
            MiddlewareUserPortrait(
                userid=snap.userid,
                preference=[row.content for row in sorted(snap.preference, key=lambda r: r.key)],
                work_scope=[row.content for row in sorted(snap.work_scope, key=lambda r: r.key)],
                recent_work=[row.content for row in sorted(snap.recent_work, key=lambda r: r.key)],
                updated_at=synced_at,
            )
        )
    return items


class AssistantPortraitSyncService:
    """后台定期同步主用户三分区画像到中间件（仅同步 owner_userid == subject_userid）。"""

    def __init__(
        self,
        settings: PortraitSyncSettings,
        portraits: Any,
        sessions: MiddlewareSessionService,
        client: MiddlewareClient,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        now: Callable[[], datetime] = utc_now,
    ) -> None:
        self._settings = settings
        self._portraits = portraits
        self._sessions = sessions
        self._client = client
        self._sleep = sleep
        self._now = now
        self._task: asyncio.Task | None = None
        self._closed = False
        self._last_synced_digest: str | None = None

    @property
    def last_synced_digest(self) -> str | None:
        return self._last_synced_digest

    async def sync_once(self, *, force: bool = False) -> bool:
        """执行一次全表检查与同步；摘要未变化或缺少会话令牌时跳过推送并返回 False。"""
        if self._closed:
            return False
        token = self._sessions.get_access_token()
        if token is None:
            logger.debug('中间件平台会话暂不可用，跳过本轮主用户画像同步')
            return False

        async with asyncio.timeout(self._settings.operation_timeout_seconds):
            snapshots = await self._portraits.list_all_owner_portraits()
            items = _to_middleware_portraits(snapshots, synced_at=self._now())
            digest = _snapshot_digest(items)
            if not force and digest == self._last_synced_digest:
                return False
            try:
                count = await self._client.replace_user_portraits(items, token)
            except httpx.HTTPStatusError as error:
                if error.response.status_code == 401:
                    self._sessions.invalidate_access_token(token)
                raise
            self._last_synced_digest = digest
            logger.info('主用户画像同步中间件成功：count=%s', count)
            return True

    async def _loop(self) -> None:
        while not self._closed:
            try:
                await self.sync_once()
            except asyncio.CancelledError:
                raise
            except httpx.HTTPStatusError as error:
                logger.warning(
                    '主用户画像同步中间件失败：error_type=%s status=%s',
                    type(error).__name__,
                    error.response.status_code,
                )
            except Exception as error:
                logger.warning('主用户画像同步中间件失败：error_type=%s', type(error).__name__)
            await self._sleep(self._settings.interval_seconds)

    async def start(self) -> None:
        if self._closed:
            raise RuntimeError('主用户画像定时同步服务已关闭')
        if self._settings.enabled and self._task is None:
            self._task = asyncio.create_task(self._loop(), name='assistant-portrait-sync')

    async def close(self) -> None:
        self._closed = True
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
