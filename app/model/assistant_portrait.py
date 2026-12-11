"""助理私有画像的目标、三分区单条记录与查询分组；所有者由可信宿主绑定。"""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Identifier = Annotated[str, Field(strict=True, min_length=1, max_length=128, pattern=r'^\S+$')]
PortraitText = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1)]
# 保留旧别名以兼容既有调用方类型引用。
PreferenceText = PortraitText

PortraitSection = Literal['preference', 'work_scope', 'recent_work']
PORTRAIT_SECTIONS: tuple[PortraitSection, ...] = ('preference', 'work_scope', 'recent_work')
PORTRAIT_SECTION_LABELS: dict[PortraitSection, str] = {
    'preference': '用户偏好区',
    'work_scope': '主要工作范围区',
    'recent_work': '近期工作区',
}


class PortraitModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra='forbid')


class PortraitSubject(PortraitModel):
    userid: Identifier = Field(
        description='画像目标的准确员工 userid；等于当前助理所属 userid 时表示所属用户本人，否则表示该员工的 AI 助理，不另建员工画像。',
    )


class PortraitRecord(PortraitModel):
    key: int = Field(
        strict=True,
        ge=1,
        le=2**64 - 1,
        description='存储端递增分配的单条画像 key，稳定正整数；删除时原样填写，不是页内序号，删除后不重排、不复用，允许空号。',
    )
    section: PortraitSection = Field(
        default='preference',
        description='画像所属分区：preference 为用户偏好区，work_scope 为用户主要工作范围区，recent_work 为用户近期工作区。',
    )
    content: PortraitText = Field(
        description='对应分区下的一条画像正文，可在文本中说明依据、适用情境及待确认之处；不代表企业事实或额外权限。',
    )


class PortraitGroup(PortraitModel):
    subject: PortraitSubject = Field(description='该组画像的唯一目标；按 userid 聚合，不拆成员工和助理两组。')
    name: str = Field(
        strict=True,
        min_length=1,
        pattern=r'\S',
        description='目标员工的已确认姓名；展示其他对象时由程序附加“的助理”，不由模型推断姓名。',
    )
    portraits: tuple[PortraitRecord, ...] = Field(
        min_length=1,
        description='该对象在本次查询快照中的全部单条画像；按稳定顺序展示，不因同一目标有多条而重复分页对象。',
    )

    @model_validator(mode='after')
    def unique_records(self):
        if len({row.key for row in self.portraits}) != len(self.portraits):
            raise ValueError('同一对象的画像 key 不能重复')
        return self


class OwnerPortraitSnapshot(PortraitModel):
    """主用户（owner_userid == subject_userid）的三分区画像快照。"""

    userid: Identifier = Field(description='主用户（当前助理直接服务对象）的员工 userid。')
    preference: tuple[PortraitRecord, ...] = Field(
        default=(),
        description='用户偏好区记录列表，表达沟通风格、答复格式与协作习惯等个人偏好。',
    )
    work_scope: tuple[PortraitRecord, ...] = Field(
        default=(),
        description='用户主要工作范围区记录列表，明确该用户的核心岗位职责与长期负责业务范围。',
    )
    recent_work: tuple[PortraitRecord, ...] = Field(
        default=(),
        description='用户近期工作区记录列表，记录当前阶段重点跟进的项目或短期事项。',
    )

    @property
    def is_empty(self) -> bool:
        return not (self.preference or self.work_scope or self.recent_work)

    @model_validator(mode='after')
    def validate_sections_and_keys(self):
        all_keys: list[int] = []
        for section_name in PORTRAIT_SECTIONS:
            records = getattr(self, section_name)
            for record in records:
                if record.section != section_name:
                    raise ValueError(f'分区 {section_name} 包含不匹配的画像条目：{record.section}')
                all_keys.append(record.key)
        if len(set(all_keys)) != len(all_keys):
            raise ValueError('同一主用户跨分区的画像 key 不能重复')
        return self
