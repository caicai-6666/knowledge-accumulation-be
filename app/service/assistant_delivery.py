"""消费权威发送记录；消息先提交后发送，结果不明时不盲目重发机器人消息。"""
import logging
from app.infrastructure.dingtalk_robot import RobotUnavailable
from app.model.question_tree import utc_now
from app.service.assistant_runtime import AssistantEnqueueError

logger=logging.getLogger(__name__)


class AssistantDeliveryService:
    def __init__(self,repository,robot,*,dispatcher=None,publication_retry_window_seconds=3600,file_delivery=None,employees=None):
        self.repository,self.robot,self.dispatcher=repository,robot,dispatcher
        self.publication_retry_window_seconds=publication_retry_window_seconds
        self.file_delivery,self.employees=file_delivery,employees

    def bind_dispatcher(self, dispatcher) -> None:
        self.dispatcher = dispatcher

    async def flush(self,task_id):
        for item in await self.repository.deliveries(task_id):
            if not await self.deliver(item):return False
        return True

    async def deliver(self,item,*,retry_after_seconds=None):
        if item.status=='sent':return True
        if item.error_code=='delivery_unknown':
            if item.destination=='user':return False
            # 重试窗口必须短于持久化幂等保留期，超过窗口的未知结果只保留待核对。
            if (utc_now()-item.created_at).total_seconds()>self.publication_retry_window_seconds:return False
        attempt_options={} if retry_after_seconds is None else {"retry_after_seconds":retry_after_seconds}
        if not await self.repository.delivery_attempt(item,**attempt_options):return False
        try:
            if item.destination=='user':
                # 提交与消费之间员工状态可能变化；交付前再核对，离职后不发送。
                try:
                    if self.employees is not None:
                        employee = await self.employees.find_by_userid(item.recipient_userid)
                        if employee is None or employee.employment_status == 'resigned':
                            raise ValueError('接收员工不允许通知')
                    attachment = None
                    if item.file_id is not None:
                        if self.file_delivery is None or item.recipient_userid != item.userid:
                            raise ValueError('附件交付未绑定或接收者不匹配')
                        stored = await self.repository.get_task(item.task_id)
                        if stored.record.userid != item.userid:
                            raise ValueError('附件任务归属不匹配')
                        attachment = await self.file_delivery.load(item.userid, stored.record.tree_id, item.file_id)
                except Exception:
                    # 本分支尚未调用机器人，明确未发送，不保留误导性的 unknown。
                    raise RobotUnavailable('file_prepare' if item.file_id else 'recipient') from None
                if attachment is None:
                    response=await self.robot.send_markdown(item.recipient_userid,'助理回复',item.message)
                else:
                    response=await self.robot.send_file(item.recipient_userid,*attachment)
                receipt={'processQueryKey':response.processQueryKey}
            else:
                if self.dispatcher is None:
                    raise AssistantEnqueueError('个人助理运行时分发器未装配', uncertain=False)
                receipt = await self.dispatcher.enqueue_assistant_message(
                    recipient_userid=item.recipient_userid,
                    source_userid=item.userid,
                    message=item.message,
                    request_id=item.request_id,
                    created_at=item.created_at,
                )
            await self.repository.delivery_result(item,receipt=receipt)
        except (RobotUnavailable,AssistantEnqueueError) as error:
            # 明确未成功可稍后重试。超时/取消/回执未能持久化保留预先写入的 unknown。
            if not error.uncertain:
                await self.repository.delivery_result(item,retryable=True)
            logger.warning('助理消息交付未完成：destination=%s error_type=%s uncertain=%s',
                           item.destination,type(error).__name__,error.uncertain)
            return False
        except Exception as error:
            logger.warning('助理消息交付未确认：error_type=%s',type(error).__name__)
            return False
        return True
