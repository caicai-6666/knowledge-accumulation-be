"""画像增删工具；基于 agent-core 契约，在 execute 内凭 current_tool_call_id 与任务账本 ID 幂等落库。"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
import inspect
import logging
from textwrap import dedent

from agent_core import (
    FeedbackOnlyHook,
    RegisteredTool,
    ToolExecutionResult,
)
from agent_core.core.tool.feedback import with_feedback
from agent_core.core.tool.registry import current_tool_call_id

from app.model.assistant_portrait import (
    PORTRAIT_SECTION_LABELS,
    PortraitRecord,
    PortraitSubject,
)
from .portrait_contract import (
    PORTRAIT_TOOL_CONTRACTS,
    AddPortraitArguments,
    AddPortraitResult,
    DeletePortraitArguments,
    DeletePortraitResult,
)

logger = logging.getLogger(__name__)


def render_add_portrait_feedback(arguments, execution, context):
    result = execution.result.tool_result
    if execution.result.status != 'succeeded':
        text = dedent("""
            ### 画像新增

            状态：新增失败，本次未提交
            原因及处理方向：{message}
        """).strip().format(**result)
    else:
        portrait = result['portrait']
        section = portrait['section']
        section_label = PORTRAIT_SECTION_LABELS.get(section, section)
        text = dedent("""
            ### 画像新增

            状态：已新增一条画像
            所属分区：{section_label}（{section}）
            用户 ID：{userid}
            画像 key：{key}
            下一步：{next_step}
        """).strip().format(
            section_label=section_label,
            section=section,
            userid=result['subject']['userid'],
            key=portrait['key'],
            next_step=result['message'],
        )
    return with_feedback(execution, text)


def render_delete_portrait_feedback(arguments, execution, context):
    result = execution.result.tool_result
    if execution.result.status != 'succeeded':
        text = dedent("""
            ### 画像删除

            状态：删除失败，本次未提交
            原因及处理方向：{message}
        """).strip().format(**result)
    else:
        text = dedent("""
            ### 画像删除

            状态：{state}
            画像 key：{key}
            结果及下一步：{message}
        """).strip().format(
            **result,
            state='已删除' if result['deleted'] else '已不存在，无需删除',
        )
    return with_feedback(execution, text)


class PortraitMutationTools:
    """私有画像增删工具；支持按 `current_tool_call_id` 幂等直写落库并绑定权威任务账本。"""

    def __init__(
        self,
        repository,
        owner_userid: str,
        *,
        resolve_task_id: Callable[[], Awaitable[str]] | None = None,
    ):
        self.repository = repository
        self.owner_userid = PortraitSubject(userid=owner_userid).userid
        self._resolve_task_id = resolve_task_id

    async def add(self, args: AddPortraitArguments) -> ToolExecutionResult:
        if len(args.content.encode('utf-8')) > 65535:
            return ToolExecutionResult(
                status='failed',
                tool_result={
                    'code': 'portrait_too_large',
                    'message': '这一条画像内容过长，请精简后再新增。',
                },
            )
        if not await self.repository.target_exists(args.subject.userid):
            return ToolExecutionResult(
                status='failed',
                tool_result={
                    'code': 'portrait_target_unavailable',
                    'message': '未找到该用户，请先确认目标的准确 userid。',
                },
            )
        call_id = current_tool_call_id.get()
        task_id = await self._resolve_task_id() if self._resolve_task_id is not None else None
        if hasattr(self.repository, 'add_idempotent'):
            params = inspect.signature(self.repository.add_idempotent).parameters
            accepts_kwargs = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
            kwargs: dict[str, object] = {
                'owner_userid': self.owner_userid,
                'subject_userid': args.subject.userid,
                'operation_id': call_id,
            }
            if 'section' in params or accepts_kwargs:
                kwargs['section'] = args.section
            if 'content' in params or accepts_kwargs or 'preference' not in params:
                kwargs['content'] = args.content
            else:
                kwargs['preference'] = args.content
            if task_id is not None and ('task_id' in params or accepts_kwargs):
                kwargs['task_id'] = task_id
            key = await self.repository.add_idempotent(**kwargs)
        else:
            key = await self.repository.reserve_key()
            if hasattr(self.repository, 'insert'):
                params = inspect.signature(self.repository.insert).parameters
                kwargs = {
                    'key': key,
                    'owner_userid': self.owner_userid,
                    'subject_userid': args.subject.userid,
                }
                if 'section' in params:
                    kwargs['section'] = args.section
                if 'content' in params:
                    kwargs['content'] = args.content
                elif 'preference' in params:
                    kwargs['preference'] = args.content
                await self.repository.insert(**kwargs)
        result = AddPortraitResult(
            subject=args.subject,
            portrait=PortraitRecord(key=key, section=args.section, content=args.content),
        )
        is_owner = args.subject.userid == self.owner_userid
        next_step = (
            '已写入主用户画像，后续轮次上下文将自动带出最新条目；本次无需再检索。'
            if is_owner
            else '既有查询结果是快照，若需核对对方助理最新画像请重新搜索。'
        )
        return ToolExecutionResult(
            status='succeeded',
            tool_result={
                **result.model_dump(mode='json'),
                'message': next_step,
            },
        )

    async def delete(self, args: DeletePortraitArguments) -> ToolExecutionResult:
        call_id = current_tool_call_id.get()
        task_id = await self._resolve_task_id() if self._resolve_task_id is not None else None
        if hasattr(self.repository, 'delete_idempotent'):
            params = inspect.signature(self.repository.delete_idempotent).parameters
            accepts_kwargs = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
            kwargs: dict[str, object] = {
                'owner_userid': self.owner_userid,
                'key': args.key,
                'operation_id': call_id,
            }
            if task_id is not None and ('task_id' in params or accepts_kwargs):
                kwargs['task_id'] = task_id
            deleted = bool(await self.repository.delete_idempotent(**kwargs))
        else:
            existing = await self.repository.find(self.owner_userid, args.key)
            deleted = existing is not None
            if deleted and hasattr(self.repository, 'delete'):
                await self.repository.delete(self.owner_userid, args.key)
        result = DeletePortraitResult(key=args.key, deleted=deleted)
        return ToolExecutionResult(
            status='succeeded',
            tool_result={
                **result.model_dump(),
                'message': (
                    '已删除这一条画像；如为主用户画像，后续轮次上下文将自动同步最新状态；其他对象请重新搜索核对。'
                    if deleted
                    else '当前助理的画像中已不存在这一条，无需重复删除。'
                ),
            },
        )

    def registrations(self) -> tuple[RegisteredTool, RegisteredTool]:
        def build(name, model, execute, description, render):
            async def guarded(args):
                try:
                    return await execute(args)
                except Exception as error:
                    logger.warning('画像增删操作失败：operation=%s error_type=%s', name, type(error).__name__)
                    return ToolExecutionResult(
                        status='failed',
                        failure_mode='failed',
                        tool_result={
                            'code': 'portrait_mutation_unavailable',
                            'message': '画像操作暂不可用，本次未提交；请稍后重试，不能据此判断画像已新增、删除或不存在。',
                        },
                    )

            return RegisteredTool(
                name,
                description,
                model,
                lambda tool_name, raw, workspace, arguments: workspace,
                executor=guarded,
                hooks=(FeedbackOnlyHook(render),),
                persist_result=True,
            )

        return (
            build(
                'add_portrait',
                AddPortraitArguments,
                self.add,
                PORTRAIT_TOOL_CONTRACTS[2].description,
                render_add_portrait_feedback,
            ),
            build(
                'delete_portrait',
                DeletePortraitArguments,
                self.delete,
                PORTRAIT_TOOL_CONTRACTS[3].description,
                render_delete_portrait_feedback,
            ),
        )


__all__ = [
    'PortraitMutationTools',
    'render_add_portrait_feedback',
    'render_delete_portrait_feedback',
]
