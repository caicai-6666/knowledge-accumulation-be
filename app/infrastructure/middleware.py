"""中间件平台登录与心跳的异步 HTTP 适配。"""

from datetime import datetime
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, TypeAdapter, model_validator

from app.model.platform_admin import PlatformAdminTable, PlatformAdminTableResult
from app.model.middleware_user import (
    MiddlewareUserBasicInfo,
    MiddlewareUserInfo,
    MiddlewareUserLoginQueryStatus,
    MiddlewareUserLoginStatus,
    MiddlewareUserPortrait,
    MiddlewareUserPortraitTableResult,
    MiddlewareUserTableResult,
)
from app.model.platform import MiddlewarePlatformInfo


class MiddlewareSessionResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    code: str = Field(pattern=r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
    expires_in_seconds: int = Field(gt=0, strict=True)
    heartbeat_interval_seconds: int = Field(gt=0, strict=True)

    @model_validator(mode="after")
    def validate_interval(self):
        if self.heartbeat_interval_seconds >= self.expires_in_seconds:
            raise ValueError("心跳间隔必须小于会话有效期")
        return self


class MiddlewareLoginResponse(MiddlewareSessionResponse):
    access_token: SecretStr = Field(min_length=1, exclude=True)
    token_type: Literal["bearer"]

    @model_validator(mode="after")
    def validate_token(self):
        token = self.access_token.get_secret_value()
        if not token.strip() or token != token.strip():
            raise ValueError("令牌不得为空白或含首尾空白")
        return self


class MiddlewareClient:
    def __init__(
        self, base_url: str, *, timeout_seconds: float = 40,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/", timeout=timeout_seconds,
            follow_redirects=False, trust_env=False, transport=transport,
        )

    @staticmethod
    def _validate_response(response: httpx.Response, model, platform_code: str):
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("中间件成功响应状态必须为 200")
        result = model.model_validate(response.json())
        if result.code != platform_code:
            raise ValueError("中间件响应平台与请求不一致")
        return result

    async def login(self, platform_code: str, secret: SecretStr) -> MiddlewareLoginResponse:
        response = await self._http.post(
            "middleware-service/api/platform/login",
            json={"platform_code": platform_code, "secret": secret.get_secret_value()},
        )
        return self._validate_response(response, MiddlewareLoginResponse, platform_code)

    async def heartbeat(self, platform_code: str, token: SecretStr) -> MiddlewareSessionResponse:
        # 当前契约不需要请求体，身份仅由 Bearer 令牌确定，心跳不承载用户数据。
        response = await self._http.post(
            "middleware-service/api/platform/heartbeat",
            headers={"Authorization": f"Bearer {token.get_secret_value()}"},
        )
        return self._validate_response(response, MiddlewareSessionResponse, platform_code)

    async def close(self) -> None:
        await self._http.aclose()

    async def _user_login(self, method: str, access_token: str, token: SecretStr,
                          *, userid: str | None = None) -> MiddlewareUserLoginStatus:
        body = {'access_token': access_token}
        if method == 'PUT':
            body['userid'] = userid
        response = await self._http.request(method, 'middleware-service/api/user/login-cache',
            headers={'Authorization': f'Bearer {token.get_secret_value()}'}, json=body)
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError('用户登录操作必须返回 200')
        # 查询含名称、部门与任职状态，写入仍返回最小登录回执；离职不等于登录无效。
        response_model = MiddlewareUserLoginQueryStatus if method == 'POST' else MiddlewareUserLoginStatus
        result = response_model.model_validate(response.json())
        if method == 'PUT' and (result.userid != userid or not result.is_logged_in):
            raise ValueError('用户登录响应与请求不一致')
        return result

    async def touch_user_login(self, access_token: str, token: SecretStr) -> MiddlewareUserLoginStatus:
        return await self._user_login('POST', access_token, token)

    async def establish_user_login(self, userid: str, access_token: str, token: SecretStr) -> MiddlewareUserLoginStatus:
        return await self._user_login('PUT', access_token, token, userid=userid)

    async def list_platforms(self, token: SecretStr) -> list[MiddlewarePlatformInfo]:
        response = await self._http.get('middleware-service/api/platform/list',
            headers={'Authorization': f'Bearer {token.get_secret_value()}'})
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError('平台目录必须返回 200')
        platforms = TypeAdapter(list[MiddlewarePlatformInfo]).validate_python(response.json())
        if len({platform.code for platform in platforms}) != len(platforms):
            raise ValueError('平台目录包含重复代号')
        return platforms

    async def replace_user_table(self, users: list[MiddlewareUserInfo], token: SecretStr) -> int:
        if len({user.userid for user in users}) != len(users):
            raise ValueError('用户总表不能包含重复 userid')
        response = await self._http.post(
            'middleware-service/api/user/full-table',
            headers={'Authorization': f'Bearer {token.get_secret_value()}'},
            # 专用 DTO 发送身份、部门名称、任职状态及文件权限，不夹带头像、部门 ID 或管理身份。
            json={'users': [user.model_dump() for user in users]},
        )
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError('用户总表同步必须返回 200')
        result = MiddlewareUserTableResult.model_validate(response.json())
        if result.count != len(users):
            raise ValueError('用户总表响应数量与提交数量不一致')
        # 总数相同不代表保存了正确用户或任职状态；逐项核对后才确认本次登记。
        expected = [(user.userid, user.employment_status) for user in users]
        if [(user.userid, user.employment_status) for user in result.users] != expected:
            raise ValueError('用户总表响应的用户顺序或任职状态与提交内容不一致')
        return result.count

    async def replace_user_portraits(self, portraits: list[MiddlewareUserPortrait], token: SecretStr) -> int:
        if len({item.userid for item in portraits}) != len(portraits):
            raise ValueError('用户画像总表不能包含重复 userid')
        response = await self._http.post(
            'middleware-service/api/user/portraits/full-table',
            headers={'Authorization': f'Bearer {token.get_secret_value()}'},
            json={'portraits': [item.model_dump(mode='json') for item in portraits]},
        )
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError('用户画像全表同步必须返回 200')
        result = MiddlewareUserPortraitTableResult.model_validate(response.json())
        if result.count != len(portraits):
            raise ValueError('用户画像全表响应数量与提交数量不一致')
        return result.count

    async def get_user_basic_info(self, userid: str, token: SecretStr) -> MiddlewareUserBasicInfo | None:
        if not isinstance(userid, str) or not userid.strip():
            raise ValueError('用户标识不能为空')
        response = await self._http.post(
            'middleware-service/api/user/info',
            headers={'Authorization': f'Bearer {token.get_secret_value()}'},
            json={'userid': userid},
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError('用户基础资料查询必须返回 200')
        result = MiddlewareUserBasicInfo.model_validate(response.json())
        if result.userid != userid:
            raise ValueError('用户基础资料响应中的 userid 与请求不一致')
        return result

    async def replace_platform_admin_table(self, admins: dict[str, list[str]], token: SecretStr) -> int:
        table = PlatformAdminTable(admins=admins)
        response = await self._http.post('middleware-service/api/platform/admins/full-table',
            headers={'Authorization': f'Bearer {token.get_secret_value()}'}, json=table.model_dump())
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError('管理员全表同步必须返回 200')
        count = PlatformAdminTableResult.model_validate(response.json()).admin_count
        if count != table.relation_count:
            raise ValueError('管理员全表响应关系数与提交数量不一致')
        return count

    async def get_feedback_channel_status(
        self, *, token: SecretStr, userid: str
    ) -> 'MiddlewareFeedbackChannelStatus':
        """查询当前反馈通道开启状态及当前用户在当前批次的提交状态。"""
        response = await self._http.get(
            'middleware-service/api/feedbacks/channel-status',
            params={'userid': userid},
            headers={'Authorization': f'Bearer {token.get_secret_value()}'},
        )
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError('反馈通道状态查询必须返回 200')
        return MiddlewareFeedbackChannelStatus.model_validate(response.json())

    async def publish_feedback(
        self,
        *,
        token: SecretStr,
        userid: str,
        page_url: str,
        page_title: str | None,
        category: Literal['bug', 'feature', 'data_issue'],
        description: str,
        suggestion: str | None,
        request_id: str | None,
        files: list[tuple[str, bytes, str, str]] | None = None,
        timeout_seconds: float | None = None,
    ) -> 'MiddlewareFeedbackPublishResponse':
        """向中间件提交用户需求反馈；存在截图附件时使用 multipart/form-data。"""
        headers = {'Authorization': f'Bearer {token.get_secret_value()}'}
        kwargs: dict = {'headers': headers}
        if timeout_seconds is not None:
            kwargs['timeout'] = timeout_seconds

        attachments = files or []
        if attachments:
            form_data: dict[str, str | list[str]] = {
                'userid': userid,
                'page_url': page_url,
                'category': category,
                'description': description,
                'file_extensions': [ext for _, _, ext, _ in attachments],
            }
            if page_title is not None:
                form_data['page_title'] = page_title
            if suggestion is not None:
                form_data['suggestion'] = suggestion
            if request_id is not None:
                form_data['request_id'] = request_id
            kwargs['data'] = form_data
            kwargs['files'] = [
                ('files', (file_name, content_bytes, content_type))
                for file_name, content_bytes, _, content_type in attachments
            ]
        else:
            payload: dict[str, object] = {
                'userid': userid,
                'page_url': page_url,
                'category': category,
                'description': description,
            }
            if page_title is not None:
                payload['page_title'] = page_title
            if suggestion is not None:
                payload['suggestion'] = suggestion
            if request_id is not None:
                payload['request_id'] = request_id
            kwargs['json'] = payload

        response = await self._http.post('middleware-service/api/feedbacks/publish', **kwargs)
        response.raise_for_status()
        if response.status_code != 201:
            raise ValueError('反馈发布成功响应必须为 201')
        return MiddlewareFeedbackPublishResponse.model_validate(response.json())

    async def pull_feedback_result(
        self, *, token: SecretStr
    ) -> 'MiddlewareFeedbackResultDelivery | None':
        """从中间件拉取一条待确认的用户反馈处理结果；队列为空返回 None。"""
        response = await self._http.post(
            'middleware-service/api/feedback-results/pull',
            headers={'Authorization': f'Bearer {token.get_secret_value()}'},
        )
        response.raise_for_status()
        if response.status_code == 204:
            return None
        if response.status_code != 200:
            raise ValueError('反馈结果拉取必须返回 200 或 204')
        return MiddlewareFeedbackResultDelivery.model_validate(response.json())

    async def ack_feedback_result(
        self, *, token: SecretStr, message_id: str
    ) -> 'MiddlewareFeedbackResultAck':
        """向中间件确认反馈处理结果已在本地持久化落库。"""
        response = await self._http.post(
            'middleware-service/api/feedback-results/ack',
            headers={'Authorization': f'Bearer {token.get_secret_value()}'},
            json={'message_id': message_id},
        )
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError('反馈结果确认必须返回 200')
        result = MiddlewareFeedbackResultAck.model_validate(response.json())
        if result.message_id != message_id:
            raise ValueError('反馈结果确认消息标识与请求不一致')
        return result


class MiddlewareFeedbackFile(BaseModel):
    """中间件返回的反馈截图元数据。"""

    model_config = ConfigDict(frozen=True, extra='ignore')

    file_id: str = Field(min_length=1, max_length=128, strict=True)
    file_extension: Literal['png', 'jpg', 'jpeg', 'webp']

    @model_validator(mode='after')
    def valid_file(self):
        if not self.file_id.strip():
            raise ValueError('反馈截图 file_id 不能为空白')
        return self


class MiddlewareFeedbackChannelStatus(BaseModel):
    """中间件反馈通道及用户提交状态响应。"""

    model_config = ConfigDict(frozen=True, extra='ignore')

    enabled: bool = Field(strict=True)
    batch_id: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    has_submitted: bool | None = Field(default=None, strict=True)
    feedback_id: str | None = None

    @model_validator(mode='after')
    def valid_status(self):
        for dt in (self.created_at, self.updated_at):
            if dt is not None and dt.utcoffset() is None:
                raise ValueError('反馈通道时间必须包含时区')
        if self.enabled:
            if not self.batch_id or not self.batch_id.strip():
                raise ValueError('开启反馈通道时必须返回 batch_id')
            if self.has_submitted is None:
                raise ValueError('开启反馈通道并携带 userid 时必须返回 has_submitted')
        return self


class MiddlewareFeedbackItem(BaseModel):
    """中间件发布接口返回的反馈主体信息。"""

    model_config = ConfigDict(frozen=True, extra='ignore')

    feedback_id: str = Field(min_length=1, max_length=128, strict=True)
    batch_id: str = Field(min_length=1, max_length=128, strict=True)
    source_platform_code: str = Field(pattern=r'^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$')
    userid: str = Field(min_length=1, max_length=128, strict=True)
    page_url: str = Field(min_length=1, max_length=512, strict=True)
    page_title: str | None = Field(default=None, max_length=128)
    category: Literal['bug', 'feature', 'data_issue']
    description: str = Field(min_length=1, max_length=2000, strict=True)
    suggestion: str | None = Field(default=None, max_length=2000)
    request_id: str | None = Field(default=None, max_length=128)
    files: list[MiddlewareFeedbackFile] = Field(default_factory=list)
    created_at: datetime

    @model_validator(mode='after')
    def valid_item(self):
        if any(not v.strip() for v in (self.feedback_id, self.batch_id, self.userid, self.page_url, self.description)):
            raise ValueError('反馈主体必填字段不能为空白')
        if self.created_at.utcoffset() is None:
            raise ValueError('反馈创建时间必须包含时区')
        return self


class MiddlewareFeedbackPublishResponse(BaseModel):
    """中间件反馈发布接口 201 响应。"""

    model_config = ConfigDict(frozen=True, extra='ignore')

    status: Literal['published']
    duplicate: bool = Field(strict=True)
    feedback: MiddlewareFeedbackItem


class MiddlewareFeedbackResultMessage(BaseModel):
    """中间件反馈处理结果队列消息体。"""

    model_config = ConfigDict(frozen=True, extra='ignore')

    message_id: str = Field(min_length=1, max_length=128, strict=True)
    target_platform_code: str = Field(pattern=r'^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$')
    feedback_id: str = Field(min_length=1, max_length=128, strict=True)
    userid: str = Field(min_length=1, max_length=128, strict=True)
    status: Literal['resolved', 'rejected', 'deferred']
    description: str = Field(max_length=2000, strict=True)
    created_at: datetime

    @model_validator(mode='after')
    def valid_message(self):
        if any(not v.strip() for v in (self.message_id, self.feedback_id, self.userid)):
            raise ValueError('反馈结果消息标识与用户不得为空白')
        if self.status == 'rejected' and not self.description.strip():
            raise ValueError('拒绝处理结果必须包含说明')
        if self.created_at.utcoffset() is None:
            raise ValueError('反馈结果时间必须包含时区')
        return self


class MiddlewareFeedbackResultDelivery(BaseModel):
    """中间件反馈处理结果拉取响应（无 offset，按租约和 message_id 确认）。"""

    model_config = ConfigDict(frozen=True, extra='ignore')

    message: MiddlewareFeedbackResultMessage
    lease_expires_at: datetime

    @model_validator(mode='after')
    def valid_delivery(self):
        if self.lease_expires_at.utcoffset() is None:
            raise ValueError('反馈结果租约时间必须包含时区')
        return self


class MiddlewareFeedbackResultAck(BaseModel):
    """中间件反馈处理结果确认响应。"""

    model_config = ConfigDict(frozen=True, extra='ignore')

    message_id: str = Field(min_length=1, max_length=128, strict=True)
    status: Literal['acknowledged']
    duplicate: bool = Field(strict=True)
