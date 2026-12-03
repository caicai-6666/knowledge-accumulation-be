"""用户需求反馈接口：探活通道、提交反馈（JSON/Multipart）、列表详情及已读确认。"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response, status
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.router.dependency import AuthenticatedUserDependency, reject_extra_input, user_bearer
from app.schema.auth import AuthErrorResponse
from app.schema.feedback import (
    FeedbackChannelStatusResponse,
    FeedbackListResponse,
    FeedbackPublishRequest,
    FeedbackPublishResponse,
    FeedbackReadResponse,
    FeedbackRecordView,
)
from app.service.feedback import FeedbackService, FeedbackServiceError

router = APIRouter(
    prefix='/feedbacks',
    tags=['feedback'],
    responses={401: {'description': '用户 token 无效或中央登录已失效', 'model': AuthErrorResponse}},
)

_NO_STORE = {'Cache-Control': 'no-store'}
_MULTIPART_TEXT_FIELDS = frozenset({
    'page_url',
    'page_title',
    'category',
    'description',
    'suggestion',
    'request_id',
})
_OPTIONAL_MULTIPART_FIELDS = frozenset({'page_title', 'suggestion', 'request_id'})
_UPLOAD_CHUNK_BYTES = 65536


def get_feedback_service(request: Request) -> FeedbackService:
    service = getattr(request.app.state, 'feedback_service', None)
    if service is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='用户反馈服务暂不可用',
            headers=_NO_STORE,
        )
    return service


FeedbackServiceDependency = Annotated[FeedbackService, Depends(get_feedback_service)]


def _to_http_exception(exc: FeedbackServiceError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail, headers=_NO_STORE)


async def _read_upload_bounded(upload: UploadFile, max_file_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(_UPLOAD_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > max_file_bytes:
            raise HTTPException(
                status.HTTP_413_CONTENT_TOO_LARGE,
                detail='单个截图文件超出大小限制',
                headers=_NO_STORE,
            )
        chunks.append(chunk)
    return b''.join(chunks)


def _validate_publish_dict(data: object) -> FeedbackPublishRequest:
    if not isinstance(data, dict):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail='请求体必须是 JSON 对象', headers=_NO_STORE)
    try:
        return FeedbackPublishRequest.model_validate(data)
    except ValidationError as exc:
        errors = [{**item, 'loc': ('body', *item['loc'])} for item in exc.errors()]
        raise RequestValidationError(errors) from None


async def _parse_publish_payload(
    request: Request,
    *,
    max_files: int,
    max_file_bytes: int,
) -> tuple[FeedbackPublishRequest, list[tuple[str, bytes, str | None]]]:
    content_type = request.headers.get('content-type', '').split(';', 1)[0].strip().lower()
    if content_type == 'application/json':
        try:
            body = await request.json()
        except (ValueError, UnicodeDecodeError):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail='请求体必须是合法 JSON 对象',
                headers=_NO_STORE,
            ) from None
        return _validate_publish_dict(body), []

    if content_type == 'multipart/form-data':
        try:
            form = await request.form(max_files=max_files + 5)
        except StarletteHTTPException:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f'单次最多上传 {max_files} 张截图',
                headers=_NO_STORE,
            ) from None
        raw_fields: dict[str, str | None] = {}
        attachments: list[tuple[str, bytes, str | None]] = []
        try:
            for key, value in form.multi_items():
                if key == 'files':
                    if not isinstance(value, UploadFile):
                        raise HTTPException(
                            status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail='files 字段必须为上传文件',
                            headers=_NO_STORE,
                        )
                    content_bytes = await _read_upload_bounded(value, max_file_bytes)
                    attachments.append((value.filename or '', content_bytes, value.content_type))
                    continue
                if key not in _MULTIPART_TEXT_FIELDS:
                    raise HTTPException(
                        status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail='包含不支持的表单字段',
                        headers=_NO_STORE,
                    )
                if not isinstance(value, str):
                    raise HTTPException(
                        status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail='普通表单字段必须为文本值',
                        headers=_NO_STORE,
                    )
                if key in raw_fields:
                    raise HTTPException(
                        status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail='普通表单字段不允许重复提交',
                        headers=_NO_STORE,
                    )
                raw_fields[key] = None if (key in _OPTIONAL_MULTIPART_FIELDS and not value.strip()) else value
        finally:
            await form.close()
        return _validate_publish_dict(raw_fields), attachments

    raise HTTPException(
        status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
        detail='请使用 application/json 或 multipart/form-data 提交反馈',
        headers=_NO_STORE,
    )


@router.get(
    '/channel-status',
    response_model=FeedbackChannelStatusResponse,
    summary='查询用户反馈通道开启状态及当前用户本批次提交状态',
    dependencies=[Depends(user_bearer)],
    responses={503: {'description': '反馈通道或中间件服务暂不可用', 'model': AuthErrorResponse}},
)
async def get_channel_status(
    request: Request,
    response: Response,
    user: AuthenticatedUserDependency,
    service: FeedbackServiceDependency,
) -> FeedbackChannelStatusResponse:
    await reject_extra_input(request)
    response.headers['Cache-Control'] = 'no-store'
    try:
        return await service.get_channel_status(userid=user.userid)
    except FeedbackServiceError as exc:
        raise _to_http_exception(exc) from None


@router.post(
    '',
    response_model=FeedbackPublishResponse,
    status_code=status.HTTP_201_CREATED,
    summary='发起用户需求反馈（支持 JSON 与 multipart/form-data 截图上传）',
    dependencies=[Depends(user_bearer)],
    openapi_extra={
        'requestBody': {
            'required': True,
            'content': {
                'application/json': {
                    'schema': FeedbackPublishRequest.model_json_schema(),
                },
                'multipart/form-data': {
                    'schema': {
                        'type': 'object',
                        'required': ['page_url', 'category', 'description'],
                        'properties': {
                            'page_url': {'type': 'string', 'description': '发起反馈所在页面 URL，去除首尾空白后长度 1~512。'},
                            'page_title': {'type': 'string', 'description': '页面标题，可选，长度 1~128。'},
                            'category': {
                                'type': 'string',
                                'enum': ['bug', 'feature', 'data_issue'],
                                'description': '反馈类别：bug、feature 或 data_issue。',
                            },
                            'description': {'type': 'string', 'description': '问题描述或需求说明，去除首尾空白后长度 1~2000。'},
                            'suggestion': {'type': 'string', 'description': '用户建议方案，可选，长度 1~2000。'},
                            'request_id': {'type': 'string', 'description': '前端幂等请求编号，可选，长度 1~128。'},
                            'files': {
                                'type': 'array',
                                'items': {'type': 'string', 'format': 'binary'},
                                'description': '可选的反馈截图列表（png、jpg、jpeg、webp），最多受 FEEDBACK_MAX_FILES 限制。',
                            },
                        },
                    },
                },
            },
        }
    },
    responses={
        409: {'description': '通道关闭、同批次同用户已提交或 request_id 冲突'},
        413: {'description': '单张截图超过大小上限'},
        415: {'description': '请求媒体类型或截图格式不受支持'},
        422: {'description': '请求字段或截图参数不合法'},
        429: {'description': '当前批次已达容量上限或请求过于频繁'},
        503: {'description': '反馈服务或中间件会话暂不可用', 'model': AuthErrorResponse},
    },
)
async def submit_feedback(
    request: Request,
    response: Response,
    user: AuthenticatedUserDependency,
    service: FeedbackServiceDependency,
) -> FeedbackPublishResponse:
    await reject_extra_input(request, allow_body=True)
    response.headers['Cache-Control'] = 'no-store'
    payload, attachments = await _parse_publish_payload(
        request,
        max_files=service._settings.max_files,
        max_file_bytes=service._settings.max_file_bytes,
    )
    try:
        return await service.submit_feedback(
            userid=user.userid,
            payload=payload,
            attachments=attachments,
        )
    except FeedbackServiceError as exc:
        raise _to_http_exception(exc) from None


@router.get(
    '',
    response_model=FeedbackListResponse,
    summary='查看当前用户的反馈列表及未读结果计数',
    dependencies=[Depends(user_bearer)],
    responses={503: {'description': '反馈服务暂不可用', 'model': AuthErrorResponse}},
)
async def list_feedbacks(
    request: Request,
    response: Response,
    user: AuthenticatedUserDependency,
    service: FeedbackServiceDependency,
    limit: Annotated[int, Query(ge=1, le=200, description='单页返回条数，默认 50，最大 200。')] = 50,
    offset: Annotated[int, Query(ge=0, description='分页偏移量，默认 0。')] = 0,
) -> FeedbackListResponse:
    if request.query_params and not set(request.query_params.keys()).issubset({'limit', 'offset'}):
        raise HTTPException(422, detail='请求参数不合法', headers=_NO_STORE)
    response.headers['Cache-Control'] = 'no-store'
    return await service.list_feedbacks(userid=user.userid, limit=limit, offset=offset)


@router.get(
    '/{feedback_id}',
    response_model=FeedbackRecordView,
    summary='查看当前用户的单条反馈详情及处理结果',
    dependencies=[Depends(user_bearer)],
    responses={
        404: {'description': '反馈记录不存在或无权查看'},
        503: {'description': '反馈服务暂不可用', 'model': AuthErrorResponse},
    },
)
async def get_feedback(
    request: Request,
    response: Response,
    user: AuthenticatedUserDependency,
    service: FeedbackServiceDependency,
    feedback_id: Annotated[str, Path(min_length=1, max_length=128, pattern=r'\S', description='反馈唯一编号。')],
) -> FeedbackRecordView:
    await reject_extra_input(request)
    response.headers['Cache-Control'] = 'no-store'
    try:
        return await service.get_feedback(userid=user.userid, feedback_id=feedback_id)
    except FeedbackServiceError as exc:
        raise _to_http_exception(exc) from None


@router.post(
    '/{feedback_id}/read',
    response_model=FeedbackReadResponse,
    summary='将当前用户已收到处理结果的反馈标记为已读',
    dependencies=[Depends(user_bearer)],
    responses={
        404: {'description': '反馈记录不存在或无权操作'},
        409: {'description': '反馈尚未收到处理结果'},
        503: {'description': '反馈服务暂不可用', 'model': AuthErrorResponse},
    },
)
async def mark_feedback_read(
    request: Request,
    response: Response,
    user: AuthenticatedUserDependency,
    service: FeedbackServiceDependency,
    feedback_id: Annotated[str, Path(min_length=1, max_length=128, pattern=r'\S', description='反馈唯一编号。')],
) -> FeedbackReadResponse:
    await reject_extra_input(request)
    response.headers['Cache-Control'] = 'no-store'
    try:
        return await service.mark_result_read(userid=user.userid, feedback_id=feedback_id)
    except FeedbackServiceError as exc:
        raise _to_http_exception(exc) from None
