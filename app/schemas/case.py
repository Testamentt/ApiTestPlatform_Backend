# 本项目编码格式：UTF-8（无 BOM）。
# 用例出入参。why：operation_id 必填（影响分析血缘）；method 白名单；status 不允许外部直接改。
from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from app.models.enums import CaseType
from app.schemas.assertion import AssertionItem

HTTP_METHODS = Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]

# why：strip_whitespace 先于长度校验执行——纯空白串在 min_length=1 处被拒（min_length 单独用会放过 "   "，
# 而 name/path/operation_id 会进生成代码与血缘检索，空白值等于脏数据）；长度上限对齐表列长
NameStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
PathStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1024)]
# why：HTTP 状态码有效区间——无界时 99999 这类值会静默进执行池（断言必然失败，且排障时看不出是脏数据）
STATUS_CODE_MIN = 100
STATUS_CODE_MAX = 599
ExpectedStatus = Annotated[int, Field(ge=STATUS_CODE_MIN, le=STATUS_CODE_MAX)]

# 请求头值必须「看起来是占位符」，而不是「看起来像凭据」。两道正则都要：
# 字符集挡注入与换行；占位符形态挡「填一个长得像真 key 的字符串」——后者才是本字段真风险
# （headers 会 repr 进生成的执行产物，凭据不得落盘）。
_HEADER_VALUE_CHARS = r"^[A-Za-z0-9_\-.<>\/ ]{1,256}$"
# 占位符形态：整体被尖括号包裹，或纯字母枚举（INVALID_TOKEN / anonymous）。
# why 允许纯字母：占位符不该被尖括号绑架；但纯字母天然排除 base64/hex/JWT 段。
_HEADER_PLACEHOLDER_RE = r"^(?:<[A-Za-z0-9_\- .]{1,120}>|[A-Za-z][A-Za-z0-9_]{2,63})$"


def _validate_headers_shape(headers: dict | None) -> dict | None:
    """请求头白名单：只允许「一个鉴权头 + 占位符值」。

    why 收得这么紧：headers 是「用数据表达前置条件」的逃生口，不是通配的 header 编辑器。
    放宽到任意 KV 会同时打开两个面——绕过 execution.auth_token_prefix 的配置一致性，
    以及把真实凭据经用例落进执行产物。要表达的新场景先加 case_type，再考虑放开。
    """
    if headers is None:
        return None
    if not isinstance(headers, dict) or len(headers) != 1:
        raise ValueError("headers 只允许一个键（鉴权头），其余请求头由执行层统一注入")
    key, value = next(iter(headers.items()))
    if not isinstance(key, str) or not key.strip():
        raise ValueError("headers 的键必须是非空字符串")
    if not isinstance(value, str):
        raise ValueError("headers 的值必须是字符串占位符（如 <INVALID_TOKEN>）")
    if not re.match(_HEADER_VALUE_CHARS, value):
        raise ValueError("headers 的值只允许占位符形态（字母数字与 _-.<>/ 和空格），不得填真实密钥")
    if not re.match(_HEADER_PLACEHOLDER_RE, value):
        raise ValueError(
            "headers 的值必须是占位符（<INVALID_TOKEN> 这类）或纯字母枚举（invalid_token）；"
            "不接受长得像真实凭据的字符串——headers 会写进生成的执行文件"
        )
    return headers


class CaseCreate(BaseModel):
    name: NameStr
    method: HTTP_METHODS
    path: PathStr
    operation_id: NameStr
    params: dict | None = None
    body: dict | None = None
    expected_status: ExpectedStatus = 200
    # why：逐条 AssertionItem 结构校验（path 白名单/op 白名单）——渲染进生成代码前消灭注入面
    assertions: list[AssertionItem] | None = None
    # why 默认 positive：不传时行为与加列前完全一致（存量 API 调用方无需改动）
    case_type: CaseType = CaseType.POSITIVE
    headers: dict | None = None

    @field_validator("path")
    @classmethod
    def _path_starts_with_slash(cls, v: str) -> str:
        if not v.startswith("/"):
            raise ValueError("path 必须以 / 开头")
        return v

    @field_validator("headers")
    @classmethod
    def _headers_whitelist(cls, v: dict | None) -> dict | None:
        return _validate_headers_shape(v)


class CaseUpdate(BaseModel):
    name: NameStr | None = None
    method: HTTP_METHODS | None = None
    path: PathStr | None = None
    operation_id: NameStr | None = None
    params: dict | None = None
    body: dict | None = None
    expected_status: ExpectedStatus | None = None
    assertions: list[AssertionItem] | None = None
    # why 都设 None：exclude_unset 部分更新语义——不传即不改；二者都属语义字段，
    # 变更会触发 active→draft 降级（case_service.update_case 的语义闸，无需额外代码）
    case_type: CaseType | None = None
    headers: dict | None = None

    @field_validator("path")
    @classmethod
    def _path_starts_with_slash(cls, v: str | None) -> str | None:
        if v is not None and not v.startswith("/"):
            raise ValueError("path 必须以 / 开头")
        return v

    @field_validator("headers")
    @classmethod
    def _headers_whitelist(cls, v: dict | None) -> dict | None:
        return _validate_headers_shape(v)


class CaseRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    method: str
    path: str
    operation_id: str
    params: dict | None
    body: dict | None
    expected_status: int
    assertions: list | None
    status: str
    source: str
    trust_score: int  # 血缘可信度 0-100，AI 用例逐条计算（扣分原因见 quality_flags）
    quality_flags: list | None  # [{reason, penalty}]，手工用例为 null
    reviewer: str | None
    case_type: str
    headers: dict | None
    created_at: datetime
    updated_at: datetime


class ConfirmBody(BaseModel):
    reviewer: str = Field(min_length=1)

    @field_validator("reviewer")
    @classmethod
    def _reviewer_not_blank(cls, v: str) -> str:
        # why：min_length 不拦纯空白——批准人审计字段不能收 "  "；strip 后落库
        if not v.strip():
            raise ValueError("reviewer 不能为空白")
        return v.strip()


class ConfirmResult(BaseModel):
    case_id: int
    status: str
