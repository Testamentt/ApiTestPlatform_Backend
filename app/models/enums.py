# 本项目编码格式：UTF-8（无 BOM）。
# 状态枚举。why：状态列用 StrEnum + String（SQLite 无原生 ENUM），代码层校验。
from enum import StrEnum


class CaseStatus(StrEnum):
    DRAFT = "draft"
    ACTIVE = "active"
    ARCHIVED = "archived"


class CaseSource(StrEnum):
    MANUAL = "manual"
    AI = "ai"
    SWAGGER = "swagger"


class CaseType(StrEnum):
    """用例前置条件类型。why：它决定执行层渲染出什么样的请求头。

    缺这一列时「期望 401」与「期望 200」会渲染成逐字节相同的请求（渲染层整批
    注入同一个有效 token），反向用例结构上不可证伪——执行必然失败或恒真。
    """

    POSITIVE = "positive"  # 带有效 token（默认值，与列默认值一致 → 存量行为不变）
    ANONYMOUS = "anonymous"  # 不带鉴权头：验「未登录应被拒」
    INVALID_TOKEN = "invalid_token"  # 头存在但值无效：验「验签失败分支」
    # why 单列它：它不改请求头，只要求 path 带一个不存在的主键。
    # 不标记的话人工审核看不出「这条 404 是设计出来的」，会当成坏数据改掉。
    MISSING_RESOURCE = "missing_resource"


class TaskStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"


class GenerationStatus(StrEnum):
    """AI 生成任务状态机（对齐执行任务 TaskStatus 的简单四态）。"""

    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
