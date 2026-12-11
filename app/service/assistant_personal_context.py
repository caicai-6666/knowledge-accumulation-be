"""为当前所属用户提供最小员工事实背景与主用户三分区私有画像，不加载全员资料或其他助理的画像。"""

from __future__ import annotations

import logging
from typing import Any

from agent_core import ContextInjection

from app.agent.assistant.context import AssistantContext, ContextMaterial, build_context
from app.agent.assistant.rendering import employee_field as display, render_departments
from app.agent.assistant.tool.portrait_contract import render_owner_portrait_context
from app.auth.model import AuthenticatedUser
from app.repository.employee import MySQLEmployeeRepository

logger = logging.getLogger(__name__)


def _format_employee_information(
    user: AuthenticatedUser,
    *,
    title: str | None,
    manager_userid: str | None,
    manager_name: str | None,
) -> str:
    return '\n'.join((
        '════════════ 所属用户信息 ════════════',
        '',
        '姓名：' + display(user.name),
        '用户ID：' + display(user.userid),
        '在职状态：' + {'employed': '在职', 'resigned': '离职'}[user.employment_status],
        '',
        render_departments(user.departments, legacy_name=user.department_name),
        '职位：' + display(title),
        '',
        '所属主管：' + display(manager_name),
        '所属主管ID：' + display(manager_userid),
        '',
        '════════════ 用户信息结束 ════════════',
    ))


class AssistantEmployeeContextLoader:
    def __init__(self, employees: MySQLEmployeeRepository, *, portraits: Any | None = None):
        self._employees = employees
        self._portraits = portraits

    async def _load_profile_material(self, user: AuthenticatedUser) -> ContextMaterial:
        profile = await self._employees.find_work_profile(user.userid)
        if profile is None:
            raise ValueError('当前员工资料已不存在，不能继续加载个人背景')
        manager = None
        if profile.manager_userid is not None:
            manager = await self._employees.find_by_userid(profile.manager_userid)
        information = _format_employee_information(
            user,
            title=profile.title,
            manager_userid=profile.manager_userid,
            manager_name=manager.name if manager is not None else None,
        )
        return ContextMaterial(
            content=information,
            source='企业员工资料：当前已保存的姓名、部门和任职记录',
            status='confirmed',
        )

    async def _load_owner_portrait_material(self, userid: str) -> list[ContextMaterial]:
        if self._portraits is None:
            return []
        try:
            snapshot = await self._portraits.list_owner_portraits(userid)
        except Exception as error:
            logger.warning(
                '主用户画像加载失败：userid=%s error_type=%s',
                userid,
                type(error).__name__,
            )
            return [
                ContextMaterial(
                    content='主用户个人画像暂不可用，本次未加载；不能据此判断主用户没有画像。',
                    source='个人助理私有画像查询失败回执',
                    status='unverified',
                )
            ]
        return [
            ContextMaterial(
                content=render_owner_portrait_context(snapshot),
                source='个人助理私有画像：主用户偏好、主要工作范围与近期工作记录',
                status='user_reported',
            )
        ]

    async def __call__(self, user: AuthenticatedUser) -> AssistantContext:
        # user 由消费宿主从 SQL 权威员工表取得；模型不能指定当前资料的所属用户。
        profile_material = await self._load_profile_material(user)
        portrait_materials = await self._load_owner_portrait_material(user.userid)
        return AssistantContext(profile=[profile_material], preferences=portrait_materials)

    async def render_dynamic_context(
        self,
        user_or_userid: AuthenticatedUser | str,
        *,
        include_platform_permissions: bool = True,
    ) -> str:
        """组装主用户动态只读上下文（平台访问等级 + 员工事实档案 + 主用户三分区画像）。"""
        if isinstance(user_or_userid, str):
            user = await self._employees.find_by_userid(user_or_userid)
            if user is None:
                raise ValueError('当前员工资料已不存在，不能继续加载个人背景')
        else:
            user = user_or_userid

        sections: list[str] = []
        if include_platform_permissions and user.platform_permissions:
            lines = ['### 平台访问等级']
            for code, level in sorted(user.platform_permissions.items()):
                lines.append(f'- {code}: 等级 {level}')
            sections.append('\n'.join(lines))

        profile_materials: list[ContextMaterial] = []
        if hasattr(self._employees, 'find_work_profile'):
            try:
                profile_materials.append(await self._load_profile_material(user))
            except Exception as error:
                logger.warning(
                    '员工工作档案加载失败，保留基础身份：userid=%s error_type=%s',
                    user.userid,
                    type(error).__name__,
                )
                profile_materials.append(
                    ContextMaterial(
                        content=_format_employee_information(
                            user,
                            title=None,
                            manager_userid=None,
                            manager_name=None,
                        ),
                        source='企业员工基础身份（职位与汇报关系暂未加载）',
                        status='unverified',
                    )
                )
        else:
            profile_materials.append(
                ContextMaterial(
                    content=_format_employee_information(
                        user,
                        title=None,
                        manager_userid=None,
                        manager_name=None,
                    ),
                    source='企业员工基础身份',
                    status='confirmed',
                )
            )

        portrait_materials = await self._load_owner_portrait_material(user.userid)
        personal = AssistantContext(profile=profile_materials, preferences=portrait_materials)
        rendered_personal = build_context(ContextInjection(), personal).supplemental
        if rendered_personal:
            sections.append(rendered_personal)
        return '\n\n'.join(sections)
