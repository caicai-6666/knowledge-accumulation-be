"""平台公开基础字段与中间件目录读取契约；上游新增字段不自动扩散到门户响应。"""

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.model.personnel import PlatformCode


class PlatformInfo(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra='forbid')

    code: PlatformCode = Field(description='平台代码。')
    name: str = Field(min_length=1, pattern=r'\S', description='平台名称。')
    description: str = Field(min_length=1, pattern=r'\S', description='平台用途说明。')
    # 静态展示标记完全取自中间件，不由在线状态、SQL 管理员或当前用户权限推断。
    supports_a2a: bool = Field(description='中间件配置声明的平台是否参与 A2A 协议，不代表通信能力已就绪。')
    is_sub_management_platform: bool = Field(description='中间件配置声明的是否为子管理平台，不授予用户管理权限。')
    is_management_entry: bool = Field(description='中间件配置声明的是否作为管理平台入口，与子管理平台标记独立。')
    is_alive: bool = Field(description='中间件平台会话是否存活，不代表业务健康；离线平台仍在列表中。')


class MiddlewarePlatformInfo(PlatformInfo):
    """完整上游响应；内部职责与能力标记供内部使用，且忽略上游新增元数据字段，不扩散至门户公开字段。"""

    # 中间件目录可能随上游演进追加公开元数据标记；内部目录读取允许忽略未知字段，门户响应模型仍保持 extra='forbid'。
    model_config = ConfigDict(frozen=True, strict=True, extra='ignore')

    a2aresponsibility: str = Field(description='平台在 A2A 协作中的职责；参与 A2A 的子管理平台为非空说明，其他平台未配置或未开启 A2A 时为空字符串。')
    supports_auto_ops: bool = Field(
        default=False,
        description='中间件配置声明的平台是否参与自动化运维；仅用于兼容上游目录结构，不进入门户公开响应。',
    )
    supports_agent_channel: bool = Field(
        default=False,
        description='中间件配置声明的平台是否具备主 Agent 智能并接入 ops-platform 智能化管理通道（agent-channel）；仅用于兼容上游目录结构，不进入门户公开响应。',
    )

    @model_validator(mode='after')
    def require_sub_platform_responsibility(self):
        # 对齐中间件配置边界：仅对实际开启 A2A 的子管理平台强制声明职责，关闭 supports_a2a 时允许留空。
        if self.is_sub_management_platform and self.supports_a2a and not self.a2aresponsibility.strip():
            raise ValueError('参与A2A的子管理平台的A2A职责不能为空')
        return self
