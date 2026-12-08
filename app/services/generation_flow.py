# 本项目编码格式：UTF-8（无 BOM）。
"""生成编排的内部步骤：解析准备 / 单接口产出处理。

why 从 generation_service 抽出：`_run_generation` 原本 274 行，一个函数同时承担
状态迁移、解析、定向过滤、超时预算、敏感扫描、LLM 调用、语义校验、指纹去重、
落库、审计与收尾——任何一处改动都要在 274 行里定位，review 与测试都难以聚焦。
这里按「一次操作的完整处理」与「落库」切开，编排层只保留循环与终态。

不放 repository：这些步骤内部需要短事务分界（先关事务再算/再调 LLM），
属于业务流程而非数据访问。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from app.core.config import get_settings
from app.models.enums import CaseSource, CaseStatus
from app.models.generation_log import GenerationLog
from app.models.test_case import TestCase
from app.schemas.generate import GeneratedCaseList
from app.services.case_quality import score_case
from app.services.generation_validators import (
    contract_from_operation,
    has_error,
    validate_case,
)
from app.utils.openapi_parser import ParsedApi, ParsedOperation, parse_openapi
from app.utils.prompt_util import PROMPT_VERSION, load_system_prompt, render_user_prompt

logger = logging.getLogger(__name__)


@dataclass
class GenerationCounters:
    """一次生成任务的累计计数（落在编排层，逐接口累加）。

    why 用 dataclass 累积而不是在函数间传 5 个局部变量：脱敏计数要用可变容器
    （Python 闭包不能重绑定外层变量），混着一堆局部变量最容易漏更新。
    """

    generated: int = 0
    draft_created: int = 0
    rejected: int = 0
    redacted_total: int = 0
    cost_total: float = 0.0
    skipped_by_filter: int = 0
    rejected_detail: list[dict] = field(default_factory=list)
    skipped_detail: list[str] = field(default_factory=list)


@dataclass
class PreparedGeneration:
    """解析后的生成输入（无 Session 依赖，可在关闭事务后安全持有）。"""

    parsed: ParsedApi
    ops_map: dict[str, ParsedOperation]
    target_ids: list[str]
    skipped_by_filter: int
    skipped_detail: list[str]
    warnings_any: bool


def prepare_parsed(document: dict, operation_ids: list[str] | None) -> PreparedGeneration:
    """解析文档并按定向 ids 过滤。解析失败由调用方捕获 AppError 转 FAILED(parse)。

    why 单独成函数：这一步是纯 CPU、无 IO、无事务，抽出来后编排层的短事务分界才看得清。
    """
    parsed = parse_openapi(document)
    ops_map = {op.operation_id: op for op in parsed.operations}
    target_ids = list(parsed.operation_ids)
    skipped_by_filter = 0
    skipped_detail: list[str] = []
    if operation_ids:
        wanted = set(operation_ids)
        target_ids = [oid for oid in parsed.operation_ids if oid in wanted]
        # why 记录而不是静默忽略：用户点名了但文档里没有的 id，是「文档换了」的直接线索
        skipped = sorted(wanted - set(parsed.operation_ids))
        skipped_by_filter = len(skipped)
        skipped_detail = [f"operation_id '{x}' not found in document" for x in skipped]
    return PreparedGeneration(
        parsed=parsed,
        ops_map=ops_map,
        target_ids=target_ids,
        skipped_by_filter=skipped_by_filter,
        skipped_detail=skipped_detail,
        warnings_any=bool(parsed.warnings),
    )


def build_prompt_inputs(op: ParsedOperation) -> tuple[str, str]:
    """返回 (system, user) prompt。`GeneratedCaseList` 的 JSON Schema 每次都重算没必要，
    但它是纯函数产物且体积小，这里保持内联以免引入跨调用的可变缓存。"""
    import json

    from app.schemas.generate import GeneratedCaseList as _GCL

    system = load_system_prompt()
    json_schema = json.dumps(_GCL.model_json_schema(), ensure_ascii=False)
    from app.services.generation_service import _operation_to_json  # noqa: PLC0415

    return system, render_user_prompt(_operation_to_json(op), json_schema)


def persist_accepted_cases(
    session,
    *,
    task_id: int,
    op_id: str,
    accepted: list,
    usage,
    latency_ms: int,
    counters: GenerationCounters,
    model: str,
    cost_per_1k: float,
    fingerprint_exists,
    case_fingerprint,
    sanitize,
) -> None:
    """把通过语义校验的用例落库，并写审计日志。

    why 收在这里：这段逻辑同时涉及「跨次去重（查库）」「指纹按清洗后字段重算」
    「显式传 case_type」三个容易改错的决定，集中一处比散在 274 行里安全。

    依赖以参数注入（fingerprint_exists / case_fingerprint / sanitize）而不是
    直接 import：generation_service 里那几个工具函数是该模块的私有实现，
    反向 import 会形成循环。
    """
    usage_dict = {
        "prompt_tokens": usage.prompt_tokens,
        "completion_tokens": usage.completion_tokens,
        "total_tokens": usage.total_tokens,
    }
    cost = round(usage.total_tokens * cost_per_1k / 1000, 6)
    # why 可变容器：闭包不能重绑定外层变量，脱敏计数要逐条累加
    redactions = [0]
    seen_fingerprints: set[str] = set()
    for c, quality in accepted:
        fingerprint = case_fingerprint(c)
        # 跨次去重：同接口已有相同「请求 + 期望」的用例则跳过
        if fingerprint in seen_fingerprints or fingerprint_exists(session, op_id, fingerprint):
            counters.skipped_detail.append(
                f"operation_id '{op_id}' 已存在相同请求与期望的用例，跳过重复用例"
            )
            counters.skipped_by_filter += 1
            continue
        seen_fingerprints.add(fingerprint)
        case = TestCase(
            name=sanitize(c.name, counter=redactions),
            method=c.method,
            path=sanitize(c.path, counter=redactions),
            operation_id=op_id,  # 【防幻觉】服务端注入，不信任 LLM 输出
            params=sanitize(c.params or None, counter=redactions),
            body=sanitize(c.body, counter=redactions),
            expected_status=c.expected_status,
            # why 必须显式传 case_type：少了这一行，LLM 产出的 anonymous / invalid_token
            # 会被列的 server_default('positive') 覆盖——能力做了、prompt 也要求了，
            # 却在落库这一步被静默降级成 positive（评估集实测出来过）。
            case_type=c.case_type,
            # why AssertionItem → dict 落 JSON 列；value 仍过 LLM 清洗（防存储注入），
            # path/op 已被 schema 白名单约束无需清洗
            assertions=[sanitize(a.model_dump(), counter=redactions) for a in c.assertions],
            status=CaseStatus.DRAFT,  # draft 恒为，人工 confirm 才 active
            source=CaseSource.AI,
            trust_score=quality.score,
            quality_flags=[f.to_dict() for f in quality.flags] or None,
        )
        case.generated_task_id = task_id
        # why 指纹按**清洗后**字段算，而不是上面去重用的 raw `c`：LLM 输出若命中脱敏，
        # 落库内容与 raw 不同；按 raw 存快照会让该用例在统计侧永远显示「被人改过」，
        # 而它其实一直是库里的原样。快照必须描述「库里存了什么」，不是「LLM 说了什么」。
        case.generated_fingerprint = case_fingerprint(case)
        session.add(case)
        counters.draft_created += 1
    session.add(
        GenerationLog(
            generation_task_id=task_id,
            operation_id=op_id,
            model=model,
            prompt_version=PROMPT_VERSION,
            status="success",
            usage=usage_dict,
            latency_ms=latency_ms,
            cost_estimate=cost,
        )
    )
    if redactions[0]:
        # why 脱敏是「改写用户数据」，必须留痕——否则排查「为什么用例里出现 [REDACTED]」无迹可循
        logger.warning("operation %s LLM 输出命中敏感片段，已脱敏 %d 处", op_id, redactions[0])
        counters.redacted_total += redactions[0]
    counters.cost_total += cost


def score_and_filter(
    parsed_cases: GeneratedCaseList, op: ParsedOperation, *, op_has_warnings: bool
):
    """语义校验 + 逐条评分，返回 (accepted, rejected_entries)。

    why 放在落库前而不是执行前：打错接口的用例一旦进 draft，人工审核只看 name
    就会 confirm 进执行池；拒在入库口才真正阻断「DELETE 打到 GET 接口」的路径。
    """
    contract = contract_from_operation(op)
    accepted: list = []
    rejected: list[dict] = []
    for c in parsed_cases.cases:
        violations = validate_case(c, contract)
        if has_error(violations):
            rejected.append(
                {
                    "operation_id": op.operation_id,
                    "reason": "语义校验未通过: "
                    + "; ".join(v.detail for v in violations if v.level == "error"),
                    "violations": [
                        {"rule": v.rule, "level": v.level, "detail": v.detail} for v in violations
                    ],
                }
            )
            continue
        quality = score_case(
            violations,
            has_field_assertion=any(
                (a.path if hasattr(a, "path") else a.get("path")) != "status_code"
                for a in c.assertions
            ),
            op_has_warnings=op_has_warnings,
        )
        accepted.append((c, quality))
    return accepted, rejected


def build_snapshot(counters: GenerationCounters, **extra) -> dict:
    """result_summary 快照。why 集中一处：消费方（前端/报表）依赖这些键的语义唯一性。"""
    return {
        "generated": counters.generated,
        "draft_created": counters.draft_created,
        "rejected": counters.rejected,
        # why 把「失败数」单列一个键：`rejected` 是计数，`partial` 是它推导出的**结论**。
        # 消费方只关心「这次交付完整不完整」，让它自己拿 rejected > 0 去判断，
        # 口径就会散落在每个调用点；这里一次判完，语义唯一。
        "failed_operations": counters.rejected,
        # why 用 `> 0` 而不是「有部分成功」：全失败也算 partial——两种情况的处置都是
        # 「任务有产出但缺了接口」，需要人看一眼；把它排除会让「0 条草稿 + 3 个接口全拒」
        # 落进「完整成功」的桶，是最不该被当成成功的一种结局。
        # 边界：超时路径（build_snapshot(timed_out=True)）中断时未跑到的接口不在这里计数——
        # 那条路径的事实由 `timed_out` 键单独承载，两个信号各管一类「不完整」，不互相冒充。
        "partial": counters.rejected > 0,
        "rejected_detail": counters.rejected_detail,
        "skipped_by_filter": counters.skipped_by_filter,
        "skipped_detail": counters.skipped_detail,
        "prompt_version": PROMPT_VERSION,
        "cost_total": round(counters.cost_total, 6),
        "redacted": counters.redacted_total,  # LLM 输出被脱敏的片段数（0 = 未命中）
        **extra,
    }


def generation_deadline() -> float:
    """任务级生成预算的绝对时间点（monotonic 口径）。

    why 必须由任务自己守：Celery 的 soft/hard time_limit 在 `--pool=solo`
    （Windows 本地与 docker-compose 都用它）下被静默关闭，此前这条链路没有总时长上限，
    数百个 operation 串行循环可以跑几小时。
    """
    from time import monotonic

    return monotonic() + get_settings().llm.task_timeout_seconds
