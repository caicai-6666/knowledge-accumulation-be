"""探索模式只读用户背景与画像加载器：从中间件 /api/user/info 拉取基础资料与主用户三分区画像。"""

from __future__ import annotations

import asyncio
import logging
import math

import httpx

from app.infrastructure.middleware import MiddlewareClient
from app.model.assistant_portrait import PORTRAIT_SECTION_LABELS, PORTRAIT_SECTIONS
from app.model.middleware_user import MiddlewareUserBasicInfo
from app.service.middleware_session import MiddlewareSessionService

logger = logging.getLogger(__name__)


def _single_line(text: str) -> str:
    return text.replace('\r', '\\r').replace('\n', '\\n')


def render_exploration_user_context(info: MiddlewareUserBasicInfo) -> str:
    """渲染探索模式工作区后的当前用户只读背景与三分区画像（不暴露写工具或数据库 key）。"""
    info = MiddlewareUserBasicInfo.model_validate(info.model_dump())
    departments = '、'.join(_single_line(item) for item in info.departments) if info.departments else '未知'
    status_label = {'employed': '在职', 'resigned': '离职'}[info.employment_status]

    lines = [
        '════════════ 当前用户背景与画像（只读参考） ════════════',
        '以下资料仅作只读背景参考，帮助理解当前用户的岗位职责、近期关注与表达偏好；'
        '不代表权威业务事实或额外权限，探索模式不提供修改或删除画像的工具，用户本轮明确要求优先于历史偏好。',
        '',
        '姓名：' + _single_line(info.username),
        '所属部门：' + departments,
        '在职状态：' + status_label,
    ]

    portrait = info.portrait
    has_records = portrait is not None and any(getattr(portrait, sec) for sec in PORTRAIT_SECTIONS)
    if has_records and portrait is not None:
        for sec in PORTRAIT_SECTIONS:
            lines += ['', f'■ {PORTRAIT_SECTION_LABELS[sec]}（{sec}）']
            entries = getattr(portrait, sec)
            if not entries:
                lines.append('  （暂无记录）')
                continue
            for entry in entries:
                entry_lines = entry.replace('\r\n', '\n').replace('\r', '\n').split('\n')
                lines.append('  - ' + entry_lines[0])
                lines.extend('    ' + extra_line for extra_line in entry_lines[1:])
    else:
        lines += ['', '用户画像：当前暂无已同步的画像记录。']

    lines += ['', '════════════ 当前用户背景结束 ════════════']
    return '\n'.join(lines)


class ExplorationUserContextLoader:
    """从中间件 `/api/user/info` 只读加载用户背景与三分区画像；异常时温和降级不阻断问答。"""

    def __init__(
        self,
        sessions: MiddlewareSessionService,
        client: MiddlewareClient,
        *,
        timeout_seconds: float = 5.0,
    ) -> None:
        if not isinstance(timeout_seconds, (int, float)) or isinstance(timeout_seconds, bool) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError('用户背景加载超时时间必须为正数')
        self._sessions = sessions
        self._client = client
        self._timeout_seconds = float(timeout_seconds)

    async def render_dynamic_context(self, userid: str) -> str | None:
        if not isinstance(userid, str) or not userid.strip():
            return None
        token = self._sessions.get_access_token()
        if token is None:
            return None
        try:
            async with asyncio.timeout(self._timeout_seconds):
                info = await self._client.get_user_basic_info(userid, token)
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            if status == 401:
                self._sessions.invalidate_access_token(token)
            logger.warning(
                '探索模式拉取用户画像失败：userid=%s error_type=%s status=%s',
                userid,
                type(error).__name__,
                status,
            )
            return None
        except Exception as error:
            logger.warning(
                '探索模式拉取用户画像失败：userid=%s error_type=%s',
                userid,
                type(error).__name__,
            )
            return None
        if info is None:
            return None
        return render_exploration_user_context(info)
