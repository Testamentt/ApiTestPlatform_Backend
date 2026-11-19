# 本项目编码格式：UTF-8（无 BOM）。
# 用例模型。why：operation_id 必填——影响分析的血缘映射依据（创建即绑定）。
from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, DateTime, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.base import TimestampMixin
from app.models.enums import CaseSource, CaseStatus, CaseType


class TestCase(TimestampMixin, Base):
    # why：__test__=False——pytest 会把 Test 前缀类当测试类收集（测试内 import 本模型时报
    # PytestCollectionWarning），显式排除避免误收集。
    __test__ = False

    __tablename__ = "test_cases"

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    method: Mapped[str] = mapped_column(String(16), nullable=False)
    path: Mapped[str] = mapped_column(String(1024), nullable=False)
    operation_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    params: Mapped[dict | None] = mapped_column(JSON)
    body: Mapped[dict | None] = mapped_column(JSON)
    expected_status: Mapped[int] = mapped_column(
        Integer, nullable=False, default=200, server_default=text("200")
    )
    assertions: Mapped[list | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=CaseStatus.DRAFT, server_default=text("'draft'")
    )
    source: Mapped[str] = mapped_column(
        String(16), nullable=False, default=CaseSource.MANUAL, server_default=text("'manual'")
    )
    # 血缘可信度 0-100。计算口径：
    # - 手工创建 = 100
    # - AI 生成 = 逐条计算（app/services/case_quality.py）：100 起评，按未声明期望码 /
    #   断言字段不可判 / 无字段层断言 / 接口解析告警 / 重复 逐项扣分
    # 不再是由 document 级 warnings 决定的固定标签——同一文档内不同用例分数可以不同，
    # 扣分原因见 quality_flags。低分用例需重点 Review（confirm 是进 active 的唯一入口，天然兜底）。
    trust_score: Mapped[int] = mapped_column(
        Integer, nullable=False, default=100, server_default=text("100")
    )
    # 扣分原因（JSON 数组，每项 {reason, penalty}）。why：分数必须能解释到「因为什么扣了几分」，
    # 否则它又变成一个不可追问的数字。手工用例为 NULL。
    quality_flags: Mapped[list | None] = mapped_column(JSON)
    # why：批准人审计（confirm 需传入 reviewer）——draft→active 的责任追溯字段，
    # 仅 confirm 接口写入；模型加列后 dev 库需 reset（create_all 不 ALTER，见 docs/database.md）
    reviewer: Mapped[str | None] = mapped_column(String(64))
    # 用例前置条件类型，决定执行层渲染出的请求头（见 app/utils/case_generator.py）。
    # why server_default：存量行读出 positive 而非报错——迁移后行为与加列前完全一致，
    # 这是「可安全回滚」的根据（回滚代码不需要删列，残留列不影响 ORM 读写）。
    case_type: Mapped[str] = mapped_column(
        String(24), nullable=False, default=CaseType.POSITIVE, server_default=text("'positive'")
    )
    # 显式请求头覆盖（JSON 对象）。why 不做成任意 KV：取值会 repr 进生成的 Python 文件，
    # 任意键会绕过 execution.auth_token_prefix 配置、让「密钥不落生成文件」这条既有断言失效。
    # 放行范围由 app/schemas/case.py 的白名单校验收口（只允许鉴权头一个键）。
    headers: Mapped[dict | None] = mapped_column(JSON)
    # 溯源：这条用例由哪次生成任务产出（手工/导入的用例为 NULL）。
    # why 不建外键约束：它只是审计线索，不是关系——生成任务被清理不该连带删掉已被人采纳的用例；
    # 且加外键要做表重建，与「create_all 不 ALTER」的迁移策略冲突（见 docs/database.md §4）。
    generated_task_id: Mapped[int | None] = mapped_column(Integer, index=True)
    # 生成时的内容指纹（sha256，口径同 app/services/generation_service.py 的去重指纹）。
    # why 要落库：采纳率里的「改过没有」只能在生成那一刻拍快照，事后无法反推——用例内容一旦被
    # 人编辑，原样就没了。指纹算法必须与统计侧共用同一个函数，否则 edit_rate 会恒为 100%。
    generated_fingerprint: Mapped[str | None] = mapped_column(String(64))
    # 确认时间（draft→active 的时刻）。why 单独一列而不复用 updated_at：updated_at 任何字段改动
    # 都会刷新（含 active 被改回 draft），无法回答「是不是在生成后立刻被采纳」。
    # 时间口径与项目其它时间戳一致：UTC naive（写入用 generation_service 同款 _utcnow）。
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime)

    __table_args__ = (Index("idx_test_cases_status", "status"),)
