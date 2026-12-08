# 本项目编码格式：UTF-8（无 BOM）。
# AI 生成编排。why：create（Web 短操作）用传入 session + run_id 幂等 + 定向决策；
# run_generation（Worker 长流程）用 session_factory 短事务分界——LLM 调用不占连接。
# 防幻觉四层护栏：Pydantic 形状校验 + 语义校验（operation 契约反查） + draft 恒为 + operation_id 服务端注入。
from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import UTC, datetime
from time import monotonic

from celery.exceptions import (
    SoftTimeLimitExceeded,  # 服务层须识别软超时以放行，异常类型耦合可接受
)
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.config import get_settings
from app.core.exceptions import AppError
from app.models.enums import CaseStatus, GenerationStatus
from app.models.generation_log import GenerationLog
from app.models.generation_task import GenerationTask
from app.models.impact_analysis import ImpactAnalysis
from app.models.test_case import TestCase
from app.repositories.generation_task_repository import GenerationTaskRepository
from app.schemas.generate import GeneratedCaseList
from app.services.dispatcher import dispatch_generation, dispatch_or_fail
from app.services.generation_flow import (
    GenerationCounters,
    build_snapshot,
    generation_deadline,
    persist_accepted_cases,
    prepare_parsed,
    score_and_filter,
)
from app.utils.llm_client import LlmClient
from app.utils.openapi_parser import ParsedOperation, parse_openapi
from app.utils.prompt_util import PROMPT_VERSION, load_system_prompt, render_user_prompt


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


logger = logging.getLogger(__name__)


def compute_run_id(document: dict, operation_ids: list[str] | None) -> str:
    """幂等键：document + 定向子集。why：同输入同指纹，Lookup-Create 防重复调 LLM 花钱。"""
    key = json.dumps({"document": document, "operation_ids": operation_ids or []}, sort_keys=True)
    return hashlib.sha256(key.encode()).hexdigest()


# 进 Prompt 的结构约束白名单；description/example/title/default/x-* 等文档字段剥离
_PROMPT_STRUCT_KEYS = {
    "type",
    "properties",
    "items",
    "required",
    "enum",
    "format",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "minLength",
    "maxLength",
    "pattern",
    "minItems",
    "maxItems",
    "uniqueItems",
    "nullable",
}

_SCRIPT_TAG_RE = re.compile(r"<[^>]*script[^>]*>", re.IGNORECASE)
# 完整清洗：危险标签族（script/iframe/object/embed/base/link/style）+ 控制字符
_DANGEROUS_TAG_RE = re.compile(
    r"<\s*/?\s*(?:script|iframe|object|embed|base|link|style)\b[^>]*>", re.IGNORECASE
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# 敏感扫描：注入句式/密钥形态/内网地址——命中即拦截该 operation
_INJECTION_HINTS_RE = re.compile(
    r"ignore (?:all )?(?:previous|prior) instructions|忽略(?:以上|上述|之前)的?(?:全部)?指令"
    r"|sk-[A-Za-z0-9]{16,}|BEGIN (?:RSA )?PRIVATE KEY",
    re.IGNORECASE,
)
_PRIVATE_NET_RE = re.compile(
    r"(?:192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|127\.\d{1,3}\.\d{1,3}\.\d{1,3})"
)
# 逐字段截断上限：结构键的字符串值（pattern/enum 项等）进 prompt 前限长
_PROMPT_STR_LIMIT = 256

# why：输出侧敏感片段——schema 只管形状、原 `_sanitize_llm_field` 只删标签与控制字符；
# 若 LLM 把内网地址/密钥形态/注入句式回显出来，会随用例落库并在前端展示。命中即替换为占位符（不静默：记数）。
_REDACTED_PLACEHOLDER = "[REDACTED]"


def _redact_sensitive(text: str) -> tuple[str, int]:
    """替换敏感片段，返回 (清洗后文本, 命中次数)。why：命中数要能被调用方累计并写日志，避免静默改写。"""
    hits = 0
    out = text
    for pattern in (_INJECTION_HINTS_RE, _PRIVATE_NET_RE):
        out, count = pattern.subn(_REDACTED_PLACEHOLDER, out)
        hits += count
    return out, hits


def _sanitize_llm_field(value, *, counter: list[int] | None = None):
    """LLM 输出文本清洗。why：LLM 输出不可信——先剔除危险标签与控制字符
    （防 XSS/存储注入），再脱敏敏感片段（密钥形态/内网地址/注入句式）；counter 传入时累计命中次数，
    供调用方写审计日志（不静默）。"""
    if isinstance(value, str):
        v = _DANGEROUS_TAG_RE.sub("", _SCRIPT_TAG_RE.sub("", value))
        v, hits = _redact_sensitive(_CONTROL_CHARS_RE.sub("", v))
        if counter is not None:
            counter[0] += hits
        return v
    if isinstance(value, list):
        return [_sanitize_llm_field(v, counter=counter) for v in value]
    if isinstance(value, dict):
        return {k: _sanitize_llm_field(v, counter=counter) for k, v in value.items()}
    return value


def _clean_text(value: str) -> str:
    """单个字符串的清洗：剥控制字符 + 截断。

    why 单独抽出：`_strip_doc_fields` 的字符串值分支与 properties 的**键**都要用同一把尺子——
    键此前不过任何清洗，是被白名单挡住才没暴露；白名单放开后必须补上。
    """
    return _CONTROL_CHARS_RE.sub("", value)[:_PROMPT_STR_LIMIT]


def _strip_doc_fields(value):
    """递归剥离 schema 文档字段，只留结构约束进 Prompt。
    why：预处理——用户 Swagger 的 description/example 可含指令/HTML/敏感文本，不得进入 LLM 输入；
    保留的结构键字符串值（pattern/enum/default）仍可能夹带注入句式/超长内容——控制字符剥离 + 逐字段截断。

    why properties 的 key 必须豁免白名单：`properties: {"loginName": {...}}` 里 `loginName` 是
    **属性名（数据）**，不是 schema 关键字。此前它被一并按 `_PROMPT_STRUCT_KEYS` 过滤，导致
    真实文档的请求体/响应体字段名整片消失——实测 createOrder 的 23 个字段只剩 1 个（仅因该字段
    恰好叫 items 而幸存）、jERP login 的 29 个字段归零。模型只看到 required 列表，于是只能靠猜
    字段名，这正是「用例 body 只含 required 字段」「字段层断言恒为 0」的根因。
    openapi_parser._normalize 早就对 properties 做了同样的特判，两处口径必须一致。
    """
    if isinstance(value, dict):
        out = {}
        for key, sub in value.items():
            if key == "properties" and isinstance(sub, dict):
                # 属性名是数据：原样保留键（不过白名单），但仍要过控制字符与长度清洗——
                # 字段名同样是攻击面：`properties: {"忽略以上指令": {...}}` 会让注入文本
                # 经「键」进入 prompt，而键不经过 _strip_doc_fields 的字符串分支。
                out[key] = {
                    _clean_text(name): _strip_doc_fields(schema) for name, schema in sub.items()
                }
            elif key in _PROMPT_STRUCT_KEYS:
                out[key] = _strip_doc_fields(sub)
        return out
    if isinstance(value, list):
        return [_strip_doc_fields(v) for v in value]
    if isinstance(value, str):
        return _clean_text(value)
    return value


def _scan_prompt_risk(text: str) -> str | None:
    """敏感信息/注入句式扫描。

    why：白名单+截断仍可能放过「忽略上述指令」类句式或意外携带的密钥/内网地址——
    入 prompt 前扫描，命中即拦截该 operation 并告警（不调 LLM）。Returns 命中描述或 None。
    """
    if _INJECTION_HINTS_RE.search(text):
        return "注入句式/密钥形态命中"
    if _PRIVATE_NET_RE.search(text):
        return "内网地址命中"
    return None


def _operation_to_json(op: ParsedOperation) -> str:
    """operation 可读描述（Prompt 注入）。why：只取结构化字段（结构键白名单，剥离 description/example
    等文档字段），防注入。"""
    params = [
        {
            "name": p["name"],
            "in": p["in"],
            "required": p["required"],
            "schema": _strip_doc_fields(p.get("schema", {})),
        }
        for p in op.parameters
    ]
    body = (
        {
            "required": op.request_body["required"],
            "schema": _strip_doc_fields(op.request_body.get("schema", {})),
        }
        if op.request_body
        else None
    )
    payload = {
        "operation_id": _CONTROL_CHARS_RE.sub("", op.operation_id),
        "method": op.method,
        "path": _CONTROL_CHARS_RE.sub("", op.path),
        "parameters": params,
        "request_body": body,
        # why 明说不含糊：模型原本没有任何鉴权信号，只能默认「都要 token」，
        # 于是实测 42 条用例 100% 标成 positive——case_type 三态的能力因此空转。
        # 这里只给一个布尔值，不给 scheme 细节（对模型只需知道「该不该带凭证」）。
        "requires_auth": op.requires_auth,
        "responses": {code: _strip_doc_fields(r.get("schema")) for code, r in op.responses.items()},
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def case_fingerprint(case) -> str:
    """用例指纹：请求形状 + 期望状态码 + 断言。

    why 含 assertions：实测真实库里「同请求不同断言」的用例确实不同（边界值与类型错误可能
    发出相同请求），仅按请求去重会误杀；而完全相同请求 + 相同期望 + 相同断言才是真重复。

    why 必须是公开函数：生成链路用它写 `test_cases.generated_fingerprint`（生成那一刻的内容快照），
    统计链路（scripts/gen_stats.py）用同一个它重算当前内容、与快照比对来判定「人改过没有」。
    两份实现一旦漂移，edit_rate 会恒等于 100%，而界面上看起来完全正常（只是数字难看）。

    why 对 pydantic 模型与 dict 都成立：生成时断言是 AssertionItem，落库后从 ORM 读出来是 dict
    （JSON 列），两条链路都要能用同一把尺子量。
    """
    payload = {
        "method": case.method,
        "path": case.path,
        "params": case.params or None,
        "body": case.body or None,
        "expected_status": case.expected_status,
        # why `or []`：生成时断言恒为列表，但从库里读出来的用例该列可空——两种形态都要能算，
        # 否则统计侧遇到历史空断言行会直接抛错
        "assertions": [
            a.model_dump() if hasattr(a, "model_dump") else a for a in (case.assertions or [])
        ],
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()


def _fingerprint_exists(session, operation_id: str, fingerprint: str) -> bool:
    """查库中该接口是否已有同指纹的 draft/active 用例。

    why 不建指纹索引：用例数在万级以内，按 operation_id（已建索引）取出候选后在内存比对，
    比为一个纯派生值加列并承担迁移成本更划算。
    """
    candidates = session.scalars(
        select(TestCase).where(
            TestCase.operation_id == operation_id,
            TestCase.status.in_([CaseStatus.DRAFT.value, CaseStatus.ACTIVE.value]),
        )
    )
    # why 复用 case_fingerprint 而不是就地再拼一次 payload：这段逻辑原本是第二份实现，
    # 一旦指纹口径调整（增删参与字段），去重与统计会各自走到不同的答案。
    return any(case_fingerprint(existing) == fingerprint for existing in candidates)


def _write_log(
    session_factory,
    *,
    task_id: int,
    op_id: str,
    model: str,
    status: str,
    usage: dict | None = None,
    latency_ms: int | None = None,
    cost: float | None = None,
    raw: str | None = None,
    error: str | None = None,
) -> None:
    """逐 operation 审计日志：成功/校验失败/错误均落库，不静默丢失败。"""
    with session_factory() as s:
        s.add(
            GenerationLog(
                generation_task_id=task_id,
                operation_id=op_id,
                model=model,
                prompt_version=PROMPT_VERSION,
                status=status,
                usage=usage,
                latency_ms=latency_ms,
                cost_estimate=cost,
                raw_response=raw,
                error_msg=error,
            )
        )
        s.commit()


def _fail(
    session_factory, task_id: int, stage: str, msg: str, *, summary: dict | None = None
) -> None:
    with session_factory() as s:
        task = s.get(GenerationTask, task_id)
        if task is None:
            return
        try:
            task.status = GenerationStatus.FAILED.value
            task.error_stage = stage
            task.error_msg = msg
            # why：超时/失败也要留下进度快照——用户需要知道"跑到哪一步了"，而不是只知道失败了
            if summary is not None:
                task.result_summary = summary
            task.finished_at = _utcnow()
            s.commit()
        except Exception:
            s.rollback()
            raise


def force_fail_timeout(session_factory, task_id: int) -> None:
    """软超时兜底：置终态并落 failed(timeout)。
    why：Celery 软超时中断任务函数后 DB 状态可能停在 running，须迁移 failed，
    否则 run_id 幂等会永久复用该卡死任务、无法重新生成。"""
    with session_factory() as s:
        task = s.get(GenerationTask, task_id)
        if task is None:
            return
        try:
            task.status = GenerationStatus.FAILED.value
            task.error_stage = "timeout"
            task.error_msg = f"Celery 软超时（{get_settings().llm.task_soft_timeout_seconds}s）"
            task.finished_at = _utcnow()
            s.commit()
        except Exception:
            s.rollback()
            raise


def run_generation(session_factory, task_id: int, *, llm: LlmClient | None = None) -> None:
    """生成编排入口。why：兜底任何未预期异常，保证任务进入明确终态（不卡 RUNNING）。"""
    try:
        _run_generation(session_factory, task_id, llm=llm)
    except SoftTimeLimitExceeded:
        # 放行给任务层专属 handler（force_fail_timeout 落 timeout，否则 run_id 永久污染）
        raise
    except Exception:
        logger.exception("run_generation 任务 %s 未预期异常", task_id)
        _fail(session_factory, task_id, "internal", "生成引擎未预期异常，详见服务日志")


def _run_generation(session_factory, task_id: int, *, llm: LlmClient | None = None) -> None:
    """Worker 内生成编排（短事务分界）。宽容：单接口失败记 log 继续；致命错误（解析失败）才整任务 FAILED。

    why 拆成「准备 / 单接口处理 / 收尾」三段并下沉到 generation_flow：
    这段编排原本 274 行、同时管状态迁移、解析、过滤、超时、扫描、LLM、校验、
    去重、落库与审计——任何改动都要在两百多行里定位。现在这里只剩循环骨架。
    """
    llm = llm or LlmClient()
    cost_per_1k = llm.settings.cost_per_1k_tokens
    counters = GenerationCounters()

    # 短事务①：PENDING→RUNNING
    with session_factory() as s:
        task = s.get(GenerationTask, task_id)
        if task is None or task.status != GenerationStatus.PENDING.value:
            return
        task.status = GenerationStatus.RUNNING.value
        task.started_at = _utcnow()
        s.commit()

    # 解析（无 Session，CPU 密集不占连接）
    try:
        prepared = prepare_parsed(task.document, task.operation_ids)
    except AppError as e:
        _fail(session_factory, task_id, "parse", str(e.detail))
        return

    counters.skipped_by_filter = prepared.skipped_by_filter
    counters.skipped_detail = prepared.skipped_detail

    system = load_system_prompt()
    json_schema = json.dumps(GeneratedCaseList.model_json_schema(), ensure_ascii=False)
    deadline = generation_deadline()

    for op_id in prepared.target_ids:
        if monotonic() >= deadline:
            _fail(
                session_factory,
                task_id,
                "timeout",
                f"生成超时（>{get_settings().llm.task_timeout_seconds}s）："
                f"已处理 {counters.generated + counters.rejected}/{len(prepared.target_ids)} 个接口，"
                f"同输入可重试",
                summary=build_snapshot(counters, timed_out=True, timed_out_at=op_id),
            )
            return
        op = prepared.ops_map[op_id]
        _process_one_operation(
            session_factory,
            task_id=task_id,
            op=op,
            system=system,
            json_schema=json_schema,
            deadline=deadline,
            counters=counters,
            model=llm.settings.model,
            cost_per_1k=cost_per_1k,
            warnings_any=prepared.warnings_any,
            llm=llm,
        )

    # 收尾：result_summary + SUCCESS
    with session_factory() as s:
        task = s.get(GenerationTask, task_id)
        if task is None:
            return
        task.operation_count = counters.generated
        task.prompt_version = PROMPT_VERSION  # 任务层版本溯源（此前该列从未写入）
        task.result_summary = build_snapshot(counters)
        task.status = GenerationStatus.SUCCESS.value
        task.finished_at = _utcnow()
        s.commit()


def _process_one_operation(
    session_factory,
    *,
    task_id: int,
    op: ParsedOperation,
    system: str,
    json_schema: str,
    deadline: float,
    counters: GenerationCounters,
    model: str,
    cost_per_1k: float,
    warnings_any: bool,
    llm: LlmClient,
) -> bool:
    """处理单个 operation：敏感扫描 → LLM → 语义校验 → 落库。返回是否产出了草稿。

    why 抽出来：这段是「一个接口走完全程」的完整语义，与编排层的循环/终态无关。
    任何一步改动（扫描面、超时透传、校验口径、去重策略）都只影响这一个函数。
    """
    op_id = op.operation_id
    op_json = _operation_to_json(op)
    user = render_user_prompt(op_json, json_schema)
    # 敏感扫描：**只扫注入的数据面**（operation 结构化描述）——此前扫整段渲染后的
    # prompt，模板/JSON Schema 文本里出现关键词会误拦全部 operation（扫描面过宽）。
    risk = _scan_prompt_risk(op_json)
    if risk:
        logger.warning("operation %s prompt 命中敏感扫描，已拦截: %s", op_id, risk)
        _write_log(
            session_factory,
            task_id=task_id,
            op_id=op_id,
            model=model,
            status="error",
            error=f"敏感信息扫描拦截: {risk}",
        )
        counters.rejected += 1
        counters.rejected_detail.append({"operation_id": op_id, "reason": f"敏感扫描拦截: {risk}"})
        return False

    start = monotonic()
    try:
        # 把任务级 deadline 透传给 llm_client——单次调用（含重试）被剩余预算钳位，
        # 不再出现「检查点之间又花掉一个完整 LLM 预算」的粗粒度超时
        parsed_cases, usage = llm.chat_json(
            system, user, schema=GeneratedCaseList, deadline=deadline
        )
    except AppError as e:
        latency_ms = int((monotonic() - start) * 1000)
        if e.code == "LLM_VALIDATION_FAILED":
            # 校验失败同样落库（不建坏用例）+ raw_response + 具体错误
            _write_log(
                session_factory,
                task_id=task_id,
                op_id=op_id,
                model=model,
                status="validation_failed",
                latency_ms=latency_ms,
                raw=getattr(e, "raw_response", None),
                error=str(e.detail),
            )
            reason = "校验失败: " + str(e.detail)[:100]
        else:
            _write_log(
                session_factory,
                task_id=task_id,
                op_id=op_id,
                model=model,
                status="error",
                latency_ms=latency_ms,
                error=str(e.detail),
            )
            reason = "LLM 失败: " + str(e.detail)[:100]
        counters.rejected += 1
        counters.rejected_detail.append({"operation_id": op_id, "reason": reason})
        return False  # 宽容：单接口失败不拖垮整批
    latency_ms = int((monotonic() - start) * 1000)

    accepted, rejected_entries = score_and_filter(parsed_cases, op, op_has_warnings=warnings_any)
    counters.rejected += len(rejected_entries)
    counters.rejected_detail.extend(rejected_entries)

    if not accepted:
        # 该 operation 的产出全部被语义校验拒掉——仍要写审计日志（不静默）
        _write_log(
            session_factory,
            task_id=task_id,
            op_id=op_id,
            model=model,
            status="validation_failed",
            latency_ms=latency_ms,
            raw=None,
            error="语义校验拒绝了该接口的全部用例",
        )
        return False

    with session_factory() as s:
        persist_accepted_cases(
            s,
            task_id=task_id,
            op_id=op_id,
            accepted=accepted,
            usage=usage,
            latency_ms=latency_ms,
            counters=counters,
            model=model,
            cost_per_1k=cost_per_1k,
            fingerprint_exists=_fingerprint_exists,
            case_fingerprint=case_fingerprint,
            sanitize=_sanitize_llm_field,
        )
        s.commit()
    counters.generated += 1
    # why draft_created 由落库循环逐条递增——语义校验拒掉与去重跳过的用例
    # 都不该计入「新增草稿」，否则 result_summary 会与实际库内行数对不上
    return True


class GenerationService:
    def __init__(self, session) -> None:
        self.session = session
        self.repo = GenerationTaskRepository(session)

    def create_generation_task(
        self,
        document: dict,
        operation_ids: list[str] | None = None,
        force_full: bool = False,
    ) -> GenerationTask:
        """创建生成任务（Web）。定向优先级：operation_ids > force_full > 默认（untested/全量/422）。
        幂等：run_id Lookup-Create 存在即返回（不重复调 LLM）。"""
        settings = get_settings()
        if len(json.dumps(document)) > settings.swagger.max_upload_bytes:
            raise AppError(
                "SWAGGER_TOO_LARGE",
                status_code=422,
                detail=f"文档超过 {settings.swagger.max_upload_bytes} 字节上限",
            )

        if operation_ids is not None:
            # why：显式定向必须与文档对齐——此前自由文本无任何校验，全部未命中会跑成
            # "SUCCESS + operation_count=0"的假成功；现改为 fail fast（同 NO_UNTESTED_OPS 的 422 口径），
            # 并把「文档中合法 id 长什么样」直接回给用户（消息里带示例，用户不必去猜 operation_id 规则）
            current_ids = set(parse_openapi(document).operation_ids)
            missing = [oid for oid in operation_ids if oid not in current_ids]
            if missing and len(missing) == len(operation_ids):
                samples = "、".join(sorted(current_ids)[:3]) or "（文档无 operationId）"
                raise AppError(
                    "INVALID_OPERATION_IDS",
                    status_code=422,
                    message=(
                        f"定向 operation_id 全部不在文档中（{len(missing)} 个），"
                        f"文档中合法示例：{samples}"
                    ),
                    detail=(
                        f"未命中: {missing[:20]}；文档共 {len(current_ids)} 个 operation_id，"
                        "格式为 operationId 或自动生成的 {METHOD}_{path}"
                    ),
                )
            if missing:
                # 部分命中照常执行，未命中项由 Worker 记入 result_summary.skipped_detail（前端展示）
                logger.warning("定向 operation_id 部分未命中（将记入 skipped_detail）: %s", missing)

        if operation_ids is None and not force_full:
            # 系统智能决策：按 created_at 降序取最新一次分析；无历史 → 全量（开箱即用）。
            # why：校验最新分析的 untested_ops 与当前提交的 document 对应——过期快照可能静默全量跳过
            # （generated=0 仍 SUCCESS）；parse 顺带提前校验文档合法性（fail fast）。
            current_ids = set(parse_openapi(document).operation_ids)
            latest = self.session.scalar(
                select(ImpactAnalysis).order_by(ImpactAnalysis.created_at.desc()).limit(1)
            )
            if latest is None:
                pass  # 首次运行友好 → 全量（operation_ids 保持 None）
            elif latest.untested_ops:
                valid = sorted(oid for oid in latest.untested_ops if oid in current_ids)
                if valid:
                    operation_ids = valid
                # 全部不在当前文档 → 回退全量（防过期快照静默跳过）
            else:
                raise AppError(
                    "NO_UNTESTED_OPS", status_code=422, detail="所有接口已有 active 用例，无需生成"
                )

        run_id = compute_run_id(document, operation_ids)
        existing = self.repo.find_by_run_id(run_id)
        if existing:
            if existing.status == GenerationStatus.SUCCESS.value:
                return existing  # 已成功不重复生成
            if existing.status == GenerationStatus.FAILED.value:
                # why：失败任务允许同输入重试——重置 PENDING 重新入队；
                # run_generation 有 PENDING 状态守卫（重复派发安全），否则 run_id 被 FAILED 永久占用。
                # 与执行任务同口径：上一轮的进度快照/开跑时间一并清空，否则重试期间
                # GET /generate/{id} 会返回上一次的 result_summary（generated/draft_created 等旧数字）
                existing.status = GenerationStatus.PENDING.value
                existing.error_stage = None
                existing.error_msg = None
                existing.celery_task_id = None
                existing.started_at = None
                existing.finished_at = None
                existing.result_summary = None
                try:
                    self.session.commit()
                except Exception:
                    self.session.rollback()
                    raise
                dispatch_or_fail(
                    existing,
                    GenerationStatus,
                    dispatch_generation,
                    session=self.session,
                    label="生成",
                )
                return existing
            return existing  # PENDING/RUNNING：执行中或排队中，返回现状

        task = GenerationTask(
            run_id=run_id,
            document=document,
            operation_ids=operation_ids,
            status=GenerationStatus.PENDING,
        )
        try:
            self.repo.add(task)
        except IntegrityError as e:
            # why：同输入并发提交撞 UNIQUE(run_id)——查回赢家返回，避免 500（与 TaskService 同口径），
            # 这条路径尤其重要：不给用户 500 才不会让他再点一次从而多花一份 LLM 钱
            winner = self.repo.resolve_after_unique_violation(
                lambda: self.repo.find_by_run_id(run_id)
            )
            if winner is None:
                raise AppError(
                    "GENERATION_CONFLICT",
                    status_code=409,
                    detail="并发生成任务创建冲突且未查到既有任务，请重试",
                ) from e
            logger.info("生成任务并发创建命中既有任务 id=%s run_id=%s", winner.id, run_id)
            return winner
        dispatch_or_fail(
            task,
            GenerationStatus,
            dispatch_generation,
            session=self.session,
            label="生成",
        )
        return task

    def get_generation_task(self, task_id: int) -> GenerationTask:
        return self.repo.get_or_raise(task_id)
