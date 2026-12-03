"""用户需求反馈本地持久化与中间件结果轮询配置；环境变量优先于项目根目录 .env。"""

import os
from pathlib import Path

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.config.middleware import PROJECT_ROOT


class FeedbackSettings(BaseModel):
    """用户需求反馈与结果消费运行配置。"""

    model_config = ConfigDict(frozen=True, extra='forbid')

    directory: Path = Field(
        default=PROJECT_ROOT / 'data/feedback',
        description='本地反馈 SQLite 数据库与截图副本存储根目录。',
    )
    result_poll_interval_seconds: float = Field(
        default=30,
        gt=0,
        allow_inf_nan=False,
        description='后台轮询中间件反馈处理结果队列的间隔秒数。',
    )
    result_batch_size: int = Field(
        default=10,
        gt=0,
        description='单次轮询最多认领并确认的反馈处理结果条数。',
    )
    max_files: int = Field(
        default=5,
        gt=0,
        description='单条反馈允许上传的截图附件数量上限。',
    )
    max_file_bytes: int = Field(
        default=10485760,
        gt=0,
        description='单张反馈截图允许上传的最大字节数。',
    )

    @field_validator('directory', mode='before')
    @classmethod
    def resolve_directory(cls, value: object) -> Path:
        raw = '' if value is None else str(value).strip()
        if not raw:
            raise ValueError('用户反馈存储目录不能为空')
        folder = Path(raw)
        return (folder if folder.is_absolute() else PROJECT_ROOT / folder).resolve()


def load_feedback_settings(env_file: Path | None = None) -> FeedbackSettings:
    """从 `.env` 与环境变量加载用户需求反馈配置；进程环境优先。"""
    values = {
        **dotenv_values(env_file if env_file is not None else PROJECT_ROOT / '.env', interpolate=False),
        **os.environ,
    }
    try:
        return FeedbackSettings(
            directory=values.get('FEEDBACK_DIRECTORY', 'data/feedback'),
            result_poll_interval_seconds=values.get('FEEDBACK_RESULT_POLL_INTERVAL_SECONDS', '30'),
            result_batch_size=values.get('FEEDBACK_RESULT_BATCH_SIZE', '10'),
            max_files=values.get('FEEDBACK_MAX_FILES', '5'),
            max_file_bytes=values.get('FEEDBACK_MAX_FILE_BYTES', '10485760'),
        )
    except (ValidationError, ValueError, TypeError):
        raise ValueError('用户反馈配置不合法，请检查存储目录、轮询间隔与附件限制') from None
