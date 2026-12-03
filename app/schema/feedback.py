"""用户需求反馈接口的请求与响应模型定义。"""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

# 中间件允许的截图扩展名（小写）及对应只读响应 MIME 类型
ALLOWED_FEEDBACK_EXTENSIONS: frozenset[str] = frozenset({'png', 'jpg', 'jpeg', 'webp'})
FEEDBACK_MEDIA_TYPES: dict[str, str] = {
    'png': 'image/png',
    'jpg': 'image/jpeg',
    'jpeg': 'image/jpeg',
    'webp': 'image/webp',
}

PageUrlText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]
PageTitleText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
DescriptionText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
RequestIdText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
UserIdText = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r'\S')]


class FeedbackCategory(StrEnum):
    """用户反馈类别，与中间件枚举保持一致。"""

    BUG = 'bug'
    FEATURE = 'feature'
    DATA_ISSUE = 'data_issue'


class FeedbackResultStatus(StrEnum):
    """反馈处理状态：pending 表示本地等待结果，其余值对应中间件处理结果。"""

    PENDING = 'pending'
    RESOLVED = 'resolved'
    REJECTED = 'rejected'
    DEFERRED = 'deferred'


class FeedbackChannelStatusResponse(BaseModel):
    """当前反馈通道状态与当前用户的提交状态响应。"""

    model_config = ConfigDict(extra='forbid')

    enabled: bool = Field(description='中间件当前反馈通道是否开启。')
    batch_id: str | None = Field(default=None, description='当前开启的反馈批次编号；通道关闭或无活跃批次时为空。')
    created_at: datetime | None = Field(default=None, description='当前批次创建时间。')
    updated_at: datetime | None = Field(default=None, description='当前批次状态最后更新时间。')
    has_submitted: bool | None = Field(default=None, description='当前用户在当前活跃批次是否已提交过反馈；无活跃批次时为 false 或空。')
    feedback_id: str | None = Field(default=None, description='当前用户在当前活跃批次已提交的反馈编号；未提交或无活跃批次时为空。')


class FeedbackPublishRequest(BaseModel):
    """JSON 格式发起用户反馈的请求体；multipart 表单提交也复用此模型校验文本字段。"""

    model_config = ConfigDict(extra='forbid')

    page_url: PageUrlText = Field(description='用户发起反馈时所在的页面 URL，去除首尾空白后长度 1~512。')
    page_title: PageTitleText | None = Field(default=None, description='用户所在页面的标题，可选，长度 1~128。')
    category: FeedbackCategory = Field(description='反馈类别：bug、feature 或 data_issue。')
    description: DescriptionText = Field(description='问题描述或需求说明，去除首尾空白后长度 1~2000。')
    suggestion: DescriptionText | None = Field(default=None, description='用户建议方案，可选，去除首尾空白后长度 1~2000。')
    request_id: RequestIdText | None = Field(default=None, description='前端幂等请求编号，可选，去除首尾空白后长度 1~128。')


class FeedbackFileView(BaseModel):
    """本地持久化的反馈截图元数据视图。"""

    model_config = ConfigDict(extra='forbid')

    file_id: str = Field(description='中间件分配的截图文件唯一标识。')
    file_extension: str = Field(description='截图文件扩展名（png、jpg、jpeg 或 webp）。')
    content_type: str = Field(description='截图只读下载响应的 MIME 类型。')
    size_bytes: int = Field(ge=0, description='本地存储的截图文件字节数。')


class FeedbackRecordView(BaseModel):
    """面向用户展示的反馈记录与处理结果视图。"""

    model_config = ConfigDict(extra='forbid')

    feedback_id: str = Field(description='反馈记录唯一编号。')
    batch_id: str = Field(description='反馈所属收集批次编号；仅通过结果补偿落库的孤儿记录为空字符串。')
    userid: UserIdText = Field(description='提交反馈的统一认证用户标识。')
    page_url: str = Field(description='用户提交反馈时的页面 URL。')
    page_title: str | None = Field(default=None, description='用户提交反馈时的页面标题。')
    category: FeedbackCategory = Field(description='反馈类别。')
    description: str = Field(description='反馈内容正文。')
    suggestion: str | None = Field(default=None, description='用户建议方案。')
    request_id: str | None = Field(default=None, description='提交时的幂等请求编号。')
    files: list[FeedbackFileView] = Field(default_factory=list, description='随反馈保存的截图附件元信息列表。')
    result_status: FeedbackResultStatus = Field(description='反馈处理结果状态：pending、resolved、rejected 或 deferred。')
    result_description: str | None = Field(default=None, description='中间件回传的处理结果说明。')
    result_received_at: datetime | None = Field(default=None, description='平台消费者首次收到处理结果的时间。')
    result_read_at: datetime | None = Field(default=None, description='用户将处理结果标记为已读的时间。')
    is_unread: bool = Field(description='是否存在用户尚未阅读的处理结果。')
    created_at: datetime = Field(description='反馈提交时间。')
    updated_at: datetime = Field(description='本地记录最后更新时间。')


class FeedbackPublishResponse(BaseModel):
    """发起反馈成功响应。"""

    model_config = ConfigDict(extra='forbid')

    status: Literal['published'] = Field(default='published', description='固定为 published，表示中间件已受理发布。')
    duplicate: bool = Field(description='是否为基于 request_id 的幂等重复命中。')
    feedback: FeedbackRecordView = Field(description='已持久化的本地反馈记录详情。')


class FeedbackListResponse(BaseModel):
    """当前用户反馈列表响应。"""

    model_config = ConfigDict(extra='forbid')

    total: int = Field(ge=0, description='当前用户本地保存的反馈总数。')
    unread_count: int = Field(ge=0, description='当前用户已有处理结果但尚未阅读的反馈数量。')
    items: list[FeedbackRecordView] = Field(default_factory=list, description='按时间倒序排列的用户反馈记录列表。')


class FeedbackReadResponse(BaseModel):
    """标记反馈结果已读响应。"""

    model_config = ConfigDict(extra='forbid')

    feedback_id: str = Field(description='被标记已读的反馈编号。')
    result_read_at: datetime = Field(description='记录的已读时间。')
    is_unread: bool = Field(description='标记后的未读状态，通常为 false。')
