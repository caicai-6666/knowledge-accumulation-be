"""主用户画像定时同步中间件配置；环境变量优先于项目根目录 .env。"""

import os
from pathlib import Path

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.config.middleware import PROJECT_ROOT


class PortraitSyncSettings(BaseModel):
    """主用户画像定时同步到中间件服务的运行配置。"""

    model_config = ConfigDict(frozen=True, extra='forbid')

    enabled: bool = Field(
        default=False,
        description='是否启用主用户画像定期同步到中间件；默认关闭。',
    )
    interval_seconds: float = Field(
        default=300,
        gt=0,
        allow_inf_nan=False,
        description='后台定时推送主用户三分区画像到中间件的轮询间隔秒数。',
    )
    operation_timeout_seconds: float = Field(
        default=30,
        gt=0,
        allow_inf_nan=False,
        description='单次读取主用户画像库并推送到中间件的超时时间（秒）。',
    )


def load_portrait_sync_settings(env_file: Path | None = None) -> PortraitSyncSettings:
    """从 `.env` 与环境变量加载主用户画像同步配置；进程环境变量优先。"""
    values = {
        **dotenv_values(env_file if env_file is not None else PROJECT_ROOT / '.env', interpolate=False),
        **os.environ,
    }
    try:
        return PortraitSyncSettings(
            enabled=values.get('ASSISTANT_PORTRAIT_SYNC_ENABLED', 'false'),
            interval_seconds=values.get('ASSISTANT_PORTRAIT_SYNC_INTERVAL_SECONDS', '300'),
            operation_timeout_seconds=values.get('ASSISTANT_PORTRAIT_SYNC_OPERATION_TIMEOUT_SECONDS', '30'),
        )
    except (ValidationError, ValueError, TypeError):
        raise ValueError('主用户画像定时同步配置不合法，请检查开关、同步间隔与操作超时') from None
