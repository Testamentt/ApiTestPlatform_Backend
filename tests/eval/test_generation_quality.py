# 本项目编码格式：UTF-8（无 BOM）。
# AI 生成质量黄金评估集。
#
# why 需要这一层：默认门禁里的生成测试用 FakeLlmClient，验证的是「管线是否接通」；
# 它无法回答「换一版 prompt / 换一个模型后，产出质量是否退化」。本文件用真实 LLM 跑一批
# 有代表性的黄金 fixture，把「能生成几条 / trust_score 多少 / 必填是否被覆盖 / 枚举是否被遵循」
# 变成可回归的断言，并与 baseline.json 做相对比较（相对阈值，避免绝对值脆断）。
#
# 运行方式（eval 不进默认门禁）：
#   .venv\Scripts\python.exe -m pytest -m eval -o addopts= -q        # 真 LLM + 离线契约全跑
#   $env:DEEPSEEK_API_KEY=""; ... -m pytest -m eval -o addopts= -q   # 无 key：离线用例必须 passed
#   重新生成基线：$env:EVAL_WRITE_BASELINE="1"; ... -m pytest -m eval -k baseline -o addopts= -q
#
# ⚠️ pytest 8.4：`-m pytest -q` 会与 addopts 的 -q 叠加成 -qq，-qq 不输出最后的 "N passed"
# 汇总行（exit code 仍正确）。核对计数请用 `-o addopts=`，否则容易误判成「没跑」。
#
# 用例分两类：
#   离线（永不 skip）：fixture 完整性、expect↔parser 反漂移、parser 契约、空文档不调 LLM、baseline 自检
#   live（无 key 必 skip）：真实 LLM 生成质量、采纳率基线回归
# 无 key 时离线用例的 passed 数就是「评估集没有空转」的证据；全 skip 才是空转。
from __future__ import annotations

import hashlib
import json
import os
import statistics
import warnings
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from app.models.enums import CaseType
from app.schemas.generate import GeneratedCase
from app.services.generation_validators import (
    contract_from_operation,
    path_matches,
    schema_leaves,
    validate_case,
)
from app.utils.openapi_parser import ParsedOperation, parse_openapi
from app.utils.prompt_util import PROMPT_VERSION, PROMPTS_DIR

from tests.eval.conftest import (
    MIN_FIXTURES,
    REQUIRED_COVERAGE,
    VALID_MODES,
    build_document,
    load_fixtures,
    needs_llm,
)

# 本目录全部用例都属于 eval 分层；live 用例额外标 slow（见下方装饰器）
pytestmark = [pytest.mark.eval]

EVAL_DIR = Path(__file__).resolve().parent
BASELINE_PATH = EVAL_DIR / "baseline.json"
FIXTURES_DIR = EVAL_DIR / "fixtures"

# 当前已知缺口：唯一事实源。
#
# why 抽成模块常量而不是直接写字面量进记录器：初版把这两条只写在记录器里，
# baseline.json 里却还是上一批的旧字符串——因为「改记录器」和「重生成基线」是两个动作，
# 中间态就产生了不一致，而自检当时只校验「非空」。抽常量后，记录器与自检用同一份，
# 漂移会在自检里直接报红。
KNOWN_GAPS = [
    "auth_path_heuristic: 登录/注册类端点靠路径特征判为公开（文档没写 per-op "
    "`security: []`，按 OpenAPI 语义会继承文档级声明）。这是对「文档没写全」的兜底，"
    "不是标准实现——文档若把登录接口也正当地标了 security，无法从文档本身区分。",
    "adoption_rate_source: 采纳率只反映人工 confirm 行为，不反映用例执行是否通过。",
]

FIXTURES = load_fixtures()
LIVE_FIXTURES = [f for f in FIXTURES if f["mode"] == "live"]
OFFLINE_FIXTURES = [f for f in FIXTURES if f["mode"] != "live"]

_FIXTURE_IDS = [f["_file"].removesuffix(".json") for f in FIXTURES]
_LIVE_IDS = [f["_file"].removesuffix(".json") for f in LIVE_FIXTURES]
_PARSER_FIXTURES = [f for f in FIXTURES if f["mode"] == "parser"]
_OP_CONTRACT_FIXTURES = [f for f in FIXTURES if isinstance(f["expect"].get("op_contract"), dict)]
_OP_CONTRACT_IDS = [f["_file"].removesuffix(".json") for f in _OP_CONTRACT_FIXTURES]

_LIVE_REQUIRED_KEYS = (
    "min_cases",
    "max_cases",
    "must_cover_case_types",
    "min_case_trust_score",
    "min_avg_trust_score",
    "min_field_assertions_per_case",
    "max_rejected",
)


# ------------------------------------------------------------------ 公共工具
def _prompt_fingerprint() -> str:
    """prompt 指纹：三个模板文件的内容哈希（**换行归一化后**）。

    why 不只依赖 PROMPT_VERSION：本轮 task-2 改了 system.md 却仍叫 v1——版本号是人工维护的，
    会滞后。基线必须绑定「实际 prompt 文本」，否则 prompt 一改，旧 baseline 会在无意间失效。

    why 必须归一化换行：`read_bytes()` 的哈希对 CRLF/LF 敏感，而同一份内容在不同机器上
    检出的换行不同——仓库里存的是 CRLF（`git show HEAD:prompts/v1/system.md` 可见），
    Windows 工作区原样是 CRLF，Linux/CI 检出会转成 LF。于是同一份 prompt 在两个平台
    算出两个哈希，基线只能绑定其中一个：本机生成时记 CRLF 版 51d1928a…，
    CI 算出 LF 版 d08a0446…，门禁在 CI 上恒定红——而这与 prompt 是否真被改过毫无关系。
    归一化到 LF 后，哈希只反映「模板内容」，不反映「检出时的换行风格」。
    """
    digest = hashlib.sha256()
    for name in ("system.md", "user.md", "boundary_rules.md"):
        raw = (PROMPTS_DIR / PROMPT_VERSION / name).read_bytes()
        digest.update(raw.replace(b"\r\n", b"\n"))
    return digest.hexdigest()


def _operation(parsed, operation_id: str) -> ParsedOperation:
    for op in parsed.operations:
        if op.operation_id == operation_id:
            return op
    raise AssertionError(f"文档中找不到 operation_id={operation_id}")


def _case_for(op: ParsedOperation, *, path: str, status: int, case_type: str = "positive"):
    """构造一条最小合法用例，用于验证校验器的判定口径（不落库、不调 LLM）。"""
    return GeneratedCase.model_validate(
        {
            "name": "probe",
            "method": op.method,
            "path": path,
            "expected_status": status,
            "case_type": case_type,
            "assertions": [{"path": "status_code", "op": "eq", "value": status}],
        }
    )


def _assertion_violations(op: ParsedOperation, assertion_path: str) -> list[str]:
    """单独给某条字段断言定级，返回命中的 rule 列表（空 = 放行）。"""
    case = GeneratedCase.model_validate(
        {
            "name": "probe",
            "method": op.method,
            "path": _concrete_path(op.path),
            "expected_status": 200,
            "assertions": [
                {"path": "status_code", "op": "eq", "value": 200},
                {"path": assertion_path, "op": "eq", "value": "x"},
            ],
        }
    )
    return [v.rule for v in validate_case(case, contract_from_operation(op))]


def _concrete_path(path: str) -> str:
    """把 path 模板实例化：语义校验的 path_matches 允许 /users/{id} ↔ /users/1。"""
    for token in [p for p in path.split("/") if p.startswith("{")]:
        path = path.replace(token, "1")
    return path


def _case_field_assertion_count(case: dict) -> int:
    return sum(1 for a in (case.get("assertions") or []) if a.get("path") != "status_code")


def _response_schema_for(op: ParsedOperation, status: int) -> dict | None:
    entry = op.responses.get(str(status)) or {}
    schema = entry.get("schema")
    return schema if isinstance(schema, dict) else None


# ------------------------------------------------------------------ ① 离线：素材完整性
def test_fixtures_are_discovered_and_wellformed():
    """素材自检：少一个 fixture / 少一个判据键 / 少一个覆盖维度，都在这里红。

    why 这是「防空转」的第二层：pytest 的 -m 语义被误改、或 fixtures 目录被清空时，
    收集阶段可能只剩 live 用例（无 key 就全 skip）——那套绿色毫无信息量。
    本用例不依赖任何外部服务，是评估集自身的完整性守卫。
    """
    assert len(FIXTURES) >= MIN_FIXTURES, f"fixture 数量 {len(FIXTURES)} 少于下限 {MIN_FIXTURES}"
    # 目录里每个 JSON 都必须被解析到（防「文件在但没被识别」）
    assert len(list(FIXTURES_DIR.glob("*.json"))) == len(FIXTURES)

    names: set[str] = set()
    covered: set[str] = set()
    live_names: list[str] = []
    for fixture in FIXTURES:
        name = fixture["name"]
        assert name not in names, f"fixture 重名: {name}"
        names.add(name)
        assert fixture["mode"] in VALID_MODES, f"{fixture['_file']}: 未知 mode={fixture['mode']}"
        assert fixture["coverage"], f"{fixture['_file']}: coverage 不能为空"
        covered |= set(fixture["coverage"])
        assert fixture.get("description"), (
            f"{fixture['_file']}: 缺 description（评估集必须能自解释）"
        )
        assert "document" in fixture, f"{fixture['_file']}: 缺 document"

        expect = fixture["expect"]
        if fixture["mode"] == "live":
            live_names.append(name)
            for key in _LIVE_REQUIRED_KEYS:
                assert key in expect, f"{fixture['_file']}: expect 缺 {key}"
            assert expect["min_cases"] >= 1
            assert expect["max_cases"] >= expect["min_cases"]
            assert expect["max_cases"] <= 10, (
                "prompt 契约是每接口 2-5 条，但实测抖动范围 3-8 条（缺必填用例放行后负向用例变多）；"
                "上限取 GeneratedCaseList 硬上限 10，只用于防爆炸，不作为 prompt 合规判据——"
                "「有没有跑偏」由基线里的 cases 总数与 avg_trust_score 看住"
            )
            assert set(expect["must_cover_case_types"]) <= {c.value for c in CaseType}
            assert expect["min_avg_trust_score"] >= expect["min_case_trust_score"], (
                f"{fixture['_file']}: 平均值下限不应低于单条下限"
            )
            # why 单条下限不得高于 60：prompt 规则 1 要求覆盖 4xx，模型必然产出
            # positive+未声明4xx 的探索用例，其分数构成是
            # 100 - 20(期望码未声明) - 10(前置条件矛盾) - 10(无字段断言) = 60。
            # 把下限定在 60 以上，等于把「prompt 明确要求的负向探索」判成缺陷——
            # 实测 f13 定 70 时 5 轮采样里会出现 1/4 概率的偶发红（n=1 采样偏差）。
            # 这条断言把「阈值必须容得下被要求的行为」固化下来，避免下一个 fixture 重犯。
            assert expect["min_case_trust_score"] <= 60, (
                f"{fixture['_file']}: min_case_trust_score={expect['min_case_trust_score']} "
                "高于 60——prompt 要求覆盖 4xx，positive+未声明4xx 用例的理论下限就是 60，"
                "定更高会把被要求的行为判成缺陷"
            )
            assert 0 <= expect["min_case_trust_score"] <= 100
            assert fixture.get("operation_ids"), (
                f"{fixture['_file']}: live fixture 必须声明 operation_ids"
            )
            # 旧键名必须绝迹：min_trust_score 语义含糊（单条？平均？），已被拆成两个键
            assert "min_trust_score" not in expect, (
                f"{fixture['_file']}: 旧键 min_trust_score 已废弃，用 min_case_trust_score + min_avg_trust_score"
            )
        elif fixture["mode"] == "parser":
            assert "parser" in expect, f"{fixture['_file']}: parser fixture 缺 expect.parser"
        else:
            assert "failure" in expect, f"{fixture['_file']}: failure fixture 缺 expect.failure"

        if fixture.get("source") == "synthetic":
            assert fixture.get("why_synthetic"), (
                f"{fixture['_file']}: 合成素材必须写明 why_synthetic，否则后人会误以为是真实文档"
            )

    missing = REQUIRED_COVERAGE - covered
    assert not missing, f"缺少必需覆盖维度: {sorted(missing)}"
    assert len(set(live_names)) == len(live_names)


# ------------------------------------------------------------------ ② 离线：expect ↔ parser 反漂移
@pytest.mark.parametrize("fixture", _OP_CONTRACT_FIXTURES, ids=_OP_CONTRACT_IDS)
def test_fixture_expectations_match_parser(fixture):
    """用 parser 重算 fixture 声明的契约并逐项比对。

    why：fixture 的判据是手写的，示例文档一改（换 springdoc 版本、增删字段），判据就会
    静默过期——评估集仍在绿，但它评的已经是另一份文档。这里让「文档变而判据未更新」直接红。
    """
    document = build_document(fixture)
    parsed = parse_openapi(document)
    assert parsed.warnings == [], f"{fixture['_file']}: 切片后产生 parse warning: {parsed.warnings}"

    expected = fixture["expect"]["op_contract"]
    op = _operation(parsed, expected["operation_id"])

    assert op.method == expected["method"]
    assert op.path == expected["path"]
    assert sorted(p["name"] for p in op.parameters) == sorted(expected["param_names"])

    body = op.request_body or {}
    schema = body.get("schema") or {}
    assert sorted(schema.get("required") or []) == sorted(expected["body_required"])
    if "body_properties_count" in expected:
        assert len(schema.get("properties") or {}) == expected["body_properties_count"]
    if "request_body_required_flag" in expected:
        assert bool(body.get("required")) is expected["request_body_required_flag"]
    if "path_params" in expected:
        actual = sorted(p["name"] for p in op.parameters if p["in"] == "path")
        assert actual == sorted(expected["path_params"])

    assert sorted(op.responses) == sorted(expected["response_codes"])
    # 响应 schema 是否可解析，是 fixture 判据的关键前提（无 schema 时才允许 0 条字段断言）
    assert (_response_schema_for(op, 200) is not None) is expected["response_schema_declared"]


# ------------------------------------------------------------------ ③ 离线：parser 契约（mode=parser）
def _assert_aggregate_parser(parsed, document: dict, spec: dict) -> None:
    """全量口径断言（f11/f12）：对整篇文档而不是单个 operation 做声明式核对。"""
    if "total_operations" in spec:
        assert len(parsed.operations) == spec["total_operations"]
    if "parse_warnings" in spec:
        assert len(parsed.warnings) == spec["parse_warnings"]
    if "operations_with_declared_response_schema" in spec:
        with_schema = [
            op
            for op in parsed.operations
            if any((r or {}).get("schema") is not None for r in op.responses.values())
        ]
        assert len(with_schema) == spec["operations_with_declared_response_schema"], (
            f"以下 operation 竟然解析出了响应 schema: {[o.operation_id for o in with_schema][:5]}"
        )
    if "all_operation_response_codes" in spec:
        expected_codes = sorted(spec["all_operation_response_codes"])
        for op in parsed.operations:
            assert sorted(op.responses) == expected_codes, (
                f"{op.operation_id}: 响应码 {sorted(op.responses)} 与全量口径 {expected_codes} 不一致"
            )
    if "top_level_security" in spec:
        schemes = [next(iter(item)) for item in (document.get("security") or [])]
        assert schemes == spec["top_level_security"]
    if "security_scheme" in spec:
        raw = (document.get("components") or {}).get("securitySchemes") or {}
        name = spec["security_scheme"]["name"]
        assert name in raw, f"securitySchemes 缺少 {name}"
        assert raw[name].get("type") == spec["security_scheme"]["type"]
        assert raw[name].get("scheme") == spec["security_scheme"]["scheme"]
    if "operations_with_own_security" in spec:
        # 用原始文档判定：per-op 声明数量是文档事实，不能拿 ParsedOperation 反证
        own = [
            f"{method.upper()} {path}"
            for path, item in (document.get("paths") or {}).items()
            if isinstance(item, dict)
            for method, op in item.items()
            if isinstance(op, dict) and "security" in op
        ]
        assert len(own) == spec["operations_with_own_security"], (
            f"以下 op 声明了自有 security: {own[:5]}"
        )
    # 鉴权口径：正向与反向都要断言，否则改了期望值却跳过分支，夹具会变成装饰
    if spec.get("parser_exposes_security") is True:
        op0 = parsed.operations[0]
        assert hasattr(op0, "requires_auth"), "parser 应已提取鉴权声明，requires_auth 缺失"
        assert op0.contract.get("requires_auth") is not None, (
            "requires_auth 必须进契约快照，否则 confirm 链路做不了同一条自洽检查"
        )
        if "public_paths" in spec:
            public = {op.path for op in parsed.operations if not op.requires_auth}
            assert sorted(public) == sorted(spec["public_paths"]), (
                f"判定为公开的端点与期望不符：实际 {sorted(public)}"
            )
        if "operations_requiring_auth" in spec:
            n_auth = sum(1 for op in parsed.operations if op.requires_auth)
            assert n_auth == spec["operations_requiring_auth"], (
                f"需要鉴权的 operation 数 {n_auth} 与期望 {spec['operations_requiring_auth']} 不符"
            )
    elif spec.get("parser_exposes_security") is False:
        assert not hasattr(parsed.operations[0], "security"), (
            "ParsedOperation 新增了 security 字段：当前设计边界变了，请更新 fixture 与基线"
        )


@pytest.mark.parametrize(
    "fixture", _PARSER_FIXTURES, ids=[f["_file"].removesuffix(".json") for f in _PARSER_FIXTURES]
)
def test_parser_contract(fixture):
    """离线核对 parser 契约：$ref 展开、根数组不可判、enum 丢失、全量无 schema、鉴权口径。

    这些断言不调 LLM，所以它们在任何环境都必须 passed —— 它们是「评估集还在跑」的证据。
    """
    document = build_document(fixture)
    parsed = parse_openapi(document)
    spec = fixture["expect"]["parser"]

    if "total_operations" in spec and "op_contract" not in fixture["expect"]:
        _assert_aggregate_parser(parsed, document, spec)
        return

    op = _operation(parsed, fixture["expect"]["op_contract"]["operation_id"])

    if "response_schema_type" in spec:
        schema = _response_schema_for(op, int(spec["response_status"]))
        assert schema is not None
        assert schema.get("type") == spec["response_schema_type"]

    if "response_items_properties_include" in spec:
        schema = _response_schema_for(op, int(spec["response_status"])) or {}
        props = ((schema.get("items") or {}).get("properties")) or {}
        missing = set(spec["response_items_properties_include"]) - set(props)
        assert not missing, f"items.$ref 未展开，缺少字段 {sorted(missing)}"
        if "response_items_properties_count" in spec:
            assert len(props) == spec["response_items_properties_count"]

    if "response_schema_declared" in spec:
        assert (_response_schema_for(op, int(spec["response_status"])) is not None) is spec[
            "response_schema_declared"
        ]

    if "request_body_required" in spec:
        schema = (op.request_body or {}).get("schema") or {}
        assert sorted(schema.get("required") or []) == sorted(spec["request_body_required"])
    if "request_body_properties_include" in spec:
        schema = (op.request_body or {}).get("schema") or {}
        props = set(schema.get("properties") or {})
        missing = set(spec["request_body_properties_include"]) - props
        assert not missing, f"请求体 $ref 未展开，缺少字段 {sorted(missing)}"

    if "response_schema_leaves" in spec or "response_schema_opaque" in spec:
        schema = _response_schema_for(op, int(spec["response_status"]))
        leaves, opaque = schema_leaves(schema)
        assert sorted(leaves) == sorted(spec.get("response_schema_leaves") or []), (
            f"已知叶子变了: {sorted(leaves)}"
        )
        assert sorted(opaque) == sorted(spec.get("response_schema_opaque") or []), (
            f"不可判前缀变了: {sorted(opaque)}"
        )

    for assertion_path, allowed in (spec.get("assertion_allowance") or {}).items():
        rules = _assertion_violations(op, assertion_path)
        hit = "assertion_path_unknown" in rules
        assert hit is not allowed, (
            f"断言 {assertion_path!r} 期望{'放行' if allowed else '被判'}，"
            f"实际命中 {rules}（口径变化会让评估集的语义校验前提失效）"
        )

    if "raw_enum" in spec:
        enum_spec = spec["raw_enum"]
        schema_name = enum_spec["schema"]
        raw = (document.get("components") or {}).get("schemas") or {}
        assert schema_name in raw, f"原始文档缺少 schema {schema_name}"
        node = (raw[schema_name].get("properties") or {}).get(enum_spec["property"]) or {}
        values = node.get("enum") or []
        assert len(values) == enum_spec["values_count"], (
            f"{schema_name}.{enum_spec['property']} 的 enum 数量变了: {len(values)}"
        )
        # 关键：enum 存在，但 parser 因 media type 不符丢弃了它 —— 这就是「已知缺口」的探针
        assert _response_schema_for(op, int(spec["response_status"])) is None, (
            "parser 竟然解析出了 text/html 响应 schema：缺口已被修复，"
            "请更新本 fixture 与 baseline.json（这条断言就是为这次修复准备的红灯）"
        )

    if "gap_note" in spec:
        assert spec["gap_note"], "已知缺口必须写明来龙去脉，否则后人无法判断它是否仍然成立"


# ------------------------------------------------------------------ ④ 离线：prompt 输入完整性
def test_prompt_includes_body_property_names_and_enum():
    """prompt 必须带上请求体字段名与 enum，否则「枚举合法/非法」「字段层断言」两维没有判据。

    why 这条曾经是「缺口探针」：`_strip_doc_fields` 曾把 properties 的属性名当 schema 关键字过滤掉，
    createOrder 的 13 个字段进 prompt 只剩 1 个（仅因恰好叫 items）、jsherp 登录 29 个字段归零、
    enum 一并丢失。缺陷修复后改写为正断言——它现在保护的是「prompt 输入完整」这个前提本身：
    一旦字段名再次丢失，f13 的枚举/字段断言判据会变成空转，必须先在这里红。
    """
    from app.services.generation_service import _operation_to_json

    fixture = next(f for f in FIXTURES if f["name"] == "booking_create_order")
    op = _operation(parse_openapi(build_document(fixture)), "createOrder")
    parsed_props = list((op.request_body or {}).get("schema", {}).get("properties") or {})
    assert len(parsed_props) == 13, f"parser 解出的 properties 数量变了: {len(parsed_props)}"

    prompt_op = json.loads(_operation_to_json(op))
    prompt_props = list(
        (prompt_op.get("request_body") or {}).get("schema", {}).get("properties") or {}
    )
    assert sorted(prompt_props) == sorted(parsed_props), (
        f"prompt 里缺属性名 {sorted(set(parsed_props) - set(prompt_props))}："
        "模型将只能靠 required 猜字段，字段层断言与枚举判据都会退化为空转"
    )

    enum_fixture = next(f for f in FIXTURES if f["name"] == "synthetic_enum_body")
    enum_op = _operation(parse_openapi(build_document(enum_fixture)), "createPaymentWithEnum")
    enum_prompt = json.dumps(json.loads(_operation_to_json(enum_op)), ensure_ascii=False)
    for value in ("alipay", "wechat", "balance"):
        assert value in enum_prompt, f"prompt 里看不到枚举值 {value!r}，枚举判据会失去依据"


# ------------------------------------------------------------------ ⑤ 离线：空文档不调 LLM
def test_empty_document_fails_at_parse_not_llm():
    """空文档必须在 parse 阶段失败，**且一次 LLM 都不能调**。

    why 这是成本闸门而不是功能测试：解析失败花 0 元，LLM 调用花真钱。用记录型 fake 证明
    「调用次数 == 0」，比断言状态码更直接——状态可以是 FAILED，但钱已经花了。
    """
    from app.core.database import Base
    from app.models.generation_log import GenerationLog
    from app.models.generation_task import GenerationTask
    from app.models.test_case import TestCase
    from app.services.generation_service import run_generation
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from tests.fakes import FakeLlmClient

    fixture = next(f for f in FIXTURES if f["mode"] == "failure")
    expect = fixture["expect"]["failure"]

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    try:
        factory = sessionmaker(bind=engine, expire_on_commit=False)
        with factory() as session:
            task = GenerationTask(
                run_id="eval-empty-document",
                document=build_document(fixture),
                status="pending",
            )
            session.add(task)
            session.commit()
            task_id = task.id

        spy = FakeLlmClient()
        run_generation(factory, task_id, llm=spy)  # 注入记录型 fake：它若被调用会留下 calls

        with factory() as session:
            task = session.get(GenerationTask, task_id)
            assert task.status == "failed"
            assert task.error_stage == expect["error_stage"], (
                f"应在 {expect['error_stage']} 阶段失败，实际 {task.error_stage}"
            )
            assert expect["error_msg_contains"] in (task.error_msg or ""), task.error_msg
            assert session.query(TestCase).count() == expect["draft_count"]
            assert session.query(GenerationLog).count() == 0
        assert len(spy.calls) == expect["llm_calls"], (
            f"parse 阶段就失败了却调用了 {len(spy.calls)} 次 LLM（prompt: {spy.calls[0]['user'][:200]!r}）"
        )
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()


# ------------------------------------------------------------------ ⑥ live：真实生成质量（session 级只跑一遍）
def _run_one_live(fixture: dict, factory) -> dict[str, Any]:
    """跑一个 live fixture：create_generation_task（真实服务层）→ eager worker 真调 LLM → 读结果。

    why 走 create_generation_task 而不是直接 run_generation：要覆盖 run_id 幂等、定向过滤、
    dispatch 全链路——评估集评的是「用户点生成按钮之后发生的事」，不是内部函数。
    """
    from app.models.generation_task import GenerationTask
    from app.services.generation_service import GenerationService, run_generation

    document = build_document(fixture)
    with factory() as session:
        task = GenerationService(session).create_generation_task(
            document=document, operation_ids=fixture["operation_ids"]
        )
        task_id = task.id

    metrics = _collect_metrics(factory, fixture, task_id)
    # 单接口 fixture 整批被拒时重试一次：LLM 偶发返回不完整 JSON（实测 "Unterminated string"）
    # 属于 provider 抖动而不是生成质量退化，一次抖动不该把整套评估打成红；
    # 但重试次数必须计入结果与基线（transient_retries），让 flake 率始终可见、不会静默累积。
    retries = 0
    while metrics["generated"] == 0 and metrics["rejected"] > 0 and retries < 1:
        with factory() as session:
            task = session.get(GenerationTask, task_id)
            task.status = "pending"
            task.error_stage = None
            task.error_msg = None
            task.result_summary = None
            task.started_at = None
            task.finished_at = None
            session.commit()
        run_generation(factory, task_id)
        retries += 1
        metrics = _collect_metrics(factory, fixture, task_id)
    metrics["transient_retries"] = retries
    return metrics


def _collect_metrics(factory, fixture: dict, task_id: int) -> dict[str, Any]:
    """把一次生成任务的库内结果压成可断言的指标。

    why 逐条读库而不只信 result_summary：summary 是被测方自报的，评估集若只用它，
    被测方统计口径错了评估集也跟着错；以库内 TestCase 行为准才能独立复核。
    """
    from app.models.generation_log import GenerationLog
    from app.models.generation_task import GenerationTask
    from app.models.test_case import TestCase

    with factory() as session:
        task = session.get(GenerationTask, task_id)
        assert task is not None
        summary = dict(task.result_summary or {})
        status = task.status
        error_stage = task.error_stage
        error_msg = task.error_msg
        cases = (
            session.query(TestCase)
            .filter(TestCase.operation_id.in_(fixture["operation_ids"]))
            .all()
        )
        logs = (
            session.query(GenerationLog).filter(GenerationLog.generation_task_id == task_id).all()
        )
        case_rows = [
            {
                "case_type": case.case_type,
                "method": case.method,
                "path": case.path,
                "body": case.body,
                "expected_status": case.expected_status,
                "assertions": list(case.assertions or []),
                "trust_score": case.trust_score,
                "quality_flags": list(case.quality_flags or []),
            }
            for case in cases
        ]
        usage = sum((log.usage or {}).get("total_tokens", 0) for log in logs)

    trust_scores = [c["trust_score"] for c in case_rows]
    return {
        "status": status,
        "error_stage": error_stage,
        "error_msg": error_msg,
        "generated": summary.get("generated", 0),
        "draft_created": summary.get("draft_created", 0),
        "rejected": summary.get("rejected", 0),
        "rejected_detail": summary.get("rejected_detail") or [],
        "prompt_version": summary.get("prompt_version"),
        "cost_total": summary.get("cost_total", 0.0),
        "total_tokens": usage,
        "llm_calls": len(logs),
        "cases": case_rows,
        "avg_trust_score": round(statistics.fmean(trust_scores), 2) if trust_scores else 0.0,
        "avg_assertions_per_case": (
            round(statistics.fmean([len(c["assertions"]) for c in case_rows]), 2)
            if case_rows
            else 0.0
        ),
    }


@pytest.fixture(scope="session")
def live_results() -> dict[str, dict[str, Any]]:
    """一次性跑完全部 live fixture 并缓存结果。

    why session 级：每个 fixture 至少一次真实 LLM 调用（要花钱），逐用例重复跑会让
    「逐条质量断言」和「基线回归断言」各烧一遍钱。同时保证两条断言看到的是同一批产出。
    """
    import app.tasks.generate_cases as generate_cases_module
    from app.core.database import Base
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    # eager 模式下 worker 在进程内执行，但它读的是模块级 SessionLocal → 指向本 fixture 的内存库
    original_session_local = generate_cases_module.SessionLocal
    generate_cases_module.SessionLocal = factory
    results: dict[str, dict[str, Any]] = {}
    try:
        for fixture in LIVE_FIXTURES:
            try:
                results[fixture["name"]] = _run_one_live(fixture, factory)
            except Exception as exc:  # noqa: BLE001  # 单条失败不能拖垮其它 fixture，但必须带现场
                results[fixture["name"]] = {
                    "error": f"{type(exc).__name__}: {exc}",
                    "cases": [],
                    "generated": 0,
                    "rejected": 0,
                    "avg_trust_score": 0.0,
                }
    finally:
        generate_cases_module.SessionLocal = original_session_local
        Base.metadata.drop_all(engine)
        engine.dispose()
    return results


def _baseline_record(results: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """把一次真实运行压成 baseline.json 的形状。"""
    from app.core.config import get_settings

    fixtures_payload: dict[str, Any] = {}
    for fixture in LIVE_FIXTURES:
        result = results[fixture["name"]]
        fixtures_payload[fixture["name"]] = {
            "generated": result["generated"],
            "rejected": result["rejected"],
            "cases": len(result["cases"]),
            "avg_trust_score": result["avg_trust_score"],
            "avg_assertions_per_case": result["avg_assertions_per_case"],
            "transient_retries": result.get("transient_retries", 0),
        }
    all_cases = [case for result in results.values() for case in result["cases"]]
    trust_scores = [case["trust_score"] for case in all_cases]
    # case_type 分布：当前模型实测 100% positive（prompt 未向 LLM 提供 security 信号，
    # 三态没有可靠落点）。记录进基线而不是断言死值——将来 prompt 补上鉴权信息后，
    # 这条分布自然会变，能被基线看住（分布变化即需要人工确认，而不是静默漂移）。
    case_type_distribution: dict[str, int] = {}
    for case in all_cases:
        case_type_distribution[case["case_type"]] = (
            case_type_distribution.get(case["case_type"], 0) + 1
        )
    return {
        "prompt_version": PROMPT_VERSION,
        "prompt_sha256": _prompt_fingerprint(),
        "model": get_settings().llm.model,
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "total": {
            "generated": sum(r["generated"] for r in results.values()),
            "rejected": sum(r["rejected"] for r in results.values()),
            "cases": len(all_cases),
            "llm_calls": sum(r.get("llm_calls", 0) for r in results.values()),
            "avg_trust_score": round(statistics.fmean(trust_scores), 2) if trust_scores else 0.0,
            "avg_assertions_per_case": (
                round(statistics.fmean([len(c["assertions"]) for c in all_cases]), 2)
                if all_cases
                else 0.0
            ),
            "cost_total": round(sum(r.get("cost_total", 0.0) for r in results.values()), 6),
            "transient_retries": sum(r.get("transient_retries", 0) for r in results.values()),
            "case_type_distribution": case_type_distribution,
        },
        "known_gaps": list(KNOWN_GAPS),
        "fixtures": fixtures_payload,
    }


# ------------------------------------------------------------------ ⑦ 离线：baseline 自检
def test_baseline_is_complete_and_matches_current_prompt():
    """baseline.json 必须存在、字段齐全、且绑定当前 prompt 文本与模型。

    why：相对阈值只有在「基线确实是当前 prompt/模型的产出」时才有意义。prompt 一改而基线
    不重跑，`avg_trust_score ≥ 基线−5` 会变成拿新 prompt 的分数比旧 prompt 的基线——空转的绿。
    本用例不依赖 key，因此在任何环境都能拦住「prompt 改了但基线没重生成」。
    """
    from app.core.config import get_settings

    assert BASELINE_PATH.is_file(), (
        "缺少 baseline.json：请真实跑一次并生成 —— "
        '$env:EVAL_WRITE_BASELINE="1"; python -m pytest -m eval -k baseline -o addopts= -q'
    )
    baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))

    for key in ("prompt_version", "prompt_sha256", "model", "generated_at", "total", "fixtures"):
        assert key in baseline, f"baseline.json 缺字段 {key}"

    assert baseline["prompt_version"] == PROMPT_VERSION, (
        f"prompt 版本已从 {baseline['prompt_version']} 变为 {PROMPT_VERSION}，请重新生成基线"
    )
    assert baseline["prompt_sha256"] == _prompt_fingerprint(), (
        "prompt 文本已变更但 baseline 未重新生成（版本号未必会变，所以这里比对内容哈希）"
    )

    # why 模型这一条只在「本环境真会跑 live 用例」时才强制：基线绑定的是「哪个模型产出的分数」，
    # 而 live 用例（test_generation_quality / test_adoption_baseline_does_not_regress）在无 key 时
    # 全部 skip——拿不到产出的环境里再卡模型名，等于用 A 环境的配置去否决 B 环境的 CI：
    # 本地 .env 配了 deepseek/deepseek-v4.1-flash 生成基线，CI 无 .env 走代码默认 deepseek-chat，
    # 于是「同一份代码」在本地绿、在 CI 红，且红的原因与代码质量无关。
    # 真正会因模型变化而失真的相对阈值只存在于 live 路径，那里必须仍然守住（见下方 SKIP 分支说明）。
    configured_model = get_settings().llm.model
    has_key = bool(os.getenv(get_settings().llm.api_key_env, "").strip())
    if has_key:
        assert baseline["model"] == configured_model, (
            f"模型已从 {baseline['model']} 变为 {configured_model}，"
            "当前环境会真跑 live 用例，相对阈值必须基于同一模型的基线——请重新生成基线"
        )
    elif baseline["model"] != configured_model:
        # 无 key：live 用例会 skip，相对阈值不参与判定，此处只记录差异（不判红）
        warnings.warn(
            f"基线模型 {baseline['model']!r} 与当前配置 {configured_model!r} 不一致；"
            "本环境无 LLM key，live 用例跳过，故不判失败。"
            "若要在该环境跑 live 用例，请先用同一模型重新生成基线。",
            stacklevel=2,
        )

    total = baseline["total"]
    for key in (
        "generated",
        "rejected",
        "cases",
        "llm_calls",
        "avg_trust_score",
        "avg_assertions_per_case",
        "cost_total",
        "case_type_distribution",
        "transient_retries",
    ):
        assert key in total, f"baseline.total 缺字段 {key}"
    assert total["generated"] >= 1, "基线不能是空跑出来的（generated=0 的相对阈值永远成立）"
    assert total["cases"] >= 1
    assert 0 <= total["avg_trust_score"] <= 100
    distribution = total["case_type_distribution"]
    assert isinstance(distribution, dict) and distribution, "case_type 分布不能为空"
    assert set(distribution) <= {c.value for c in CaseType}
    # 鉴权信号必须真的贯通到落库：baseline 里至少要出现一种非 positive 类型。
    #
    # why 用聚合判据而不是逐 fixture 强制：实测 41 条用例里非 positive 共 11 条，
    # 均摊到每个 fixture 不到 1 条，逐 fixture 断言会让一次模型抖动就把整套判红。
    # 而「一条都没有」是质变——它意味着 requires_auth 没进 prompt、或进了但没落库
    # （后者真实发生过：建行时漏传 case_type，被列的 server_default 覆盖成 positive）。
    auth_types = {"anonymous", "invalid_token"}
    assert auth_types & set(distribution), (
        f"case_type 分布里没有任何鉴权类用例（{distribution}）：requires_auth 信号可能"
        f"没进 prompt，或进了但落库时丢了——检查 _operation_to_json 与 TestCase(case_type=...)"
    )
    assert sum(distribution.values()) == total["cases"], "case_type 分布之和应等于用例总数"
    # 已知缺口必须显式记录：评估集允许存在缺口，但不允许「悄悄存在」。
    # 内容也要比对，不能只判非空——「改记录器但没重生成基线」会在中间态留下旧的缺口清单，
    # 而只判非空的断言对这种漂移完全无感。
    assert baseline.get("known_gaps"), (
        "baseline 必须记录当前已知缺口，否则后人无法判断阈值为何这么松"
    )
    assert baseline["known_gaps"] == KNOWN_GAPS, (
        "baseline 的 known_gaps 与 KNOWN_GAPS 不一致：改了缺口清单就要重生成基线"
        f"（或反之）\n基线: {baseline['known_gaps']}\n代码: {KNOWN_GAPS}"
    )

    assert set(baseline["fixtures"]) == {f["name"] for f in LIVE_FIXTURES}, (
        "baseline 的 fixture 集合与当前 live fixture 不一致（新增/删除 fixture 后必须重生成基线）"
    )
    for name, entry in baseline["fixtures"].items():
        assert 0 <= entry["avg_trust_score"] <= 100, name
        assert entry["generated"] >= 0, name


# ------------------------------------------------------------------ ⑧ live：逐 fixture 质量断言
@needs_llm
@pytest.mark.slow
@pytest.mark.parametrize("fixture", LIVE_FIXTURES, ids=_LIVE_IDS)
def test_generation_quality(fixture, live_results):
    """真实 LLM 产出必须满足该 fixture 的 expectations。

    判据全部来自 fixture 自带 expect（素材与阈值同源，改一处即可），本函数只负责执行。
    """
    result = live_results[fixture["name"]]
    assert "error" not in result, f"生成链路异常: {result.get('error')}"
    expect = fixture["expect"]

    assert result["status"] == "success", (
        f"任务未成功: status={result['status']} stage={result.get('error_stage')} "
        f"msg={result.get('error_msg')}"
    )
    assert result["generated"] >= 1, f"一个接口都没生成成功: {result.get('rejected_detail')}"
    assert result["prompt_version"] == PROMPT_VERSION

    cases = result["cases"]
    assert expect["min_cases"] <= len(cases) <= expect["max_cases"], (
        f"用例条数 {len(cases)} 不在 [{expect['min_cases']}, {expect['max_cases']}]"
        f"（prompt 契约是每接口 2-5 条）；rejected={result['rejected']} "
        f"{result.get('rejected_detail')}"
    )
    assert result["rejected"] <= expect["max_rejected"], (
        f"语义校验拒绝了 {result['rejected']} 条（上限 {expect['max_rejected']}）: "
        f"{result.get('rejected_detail')}"
    )

    actual_types = {case["case_type"] for case in cases}
    missing_types = set(expect["must_cover_case_types"]) - actual_types
    assert not missing_types, f"缺少用例类型 {sorted(missing_types)}，实际 {sorted(actual_types)}"

    for case in cases:
        assert case["trust_score"] >= expect["min_case_trust_score"], (
            f"单条用例 trust_score={case['trust_score']} 低于 {expect['min_case_trust_score']}："
            f"{case['quality_flags']}"
        )
    assert result["avg_trust_score"] >= expect["min_avg_trust_score"], (
        f"平均 trust_score={result['avg_trust_score']} 低于 {expect['min_avg_trust_score']}"
    )

    # 契约一致性独立复核：不依赖被测方的语义校验自证（它拒掉的不会落库，落库的必须是对的）
    op = _operation(parse_openapi(build_document(fixture)), fixture["operation_ids"][0])
    for case in cases:
        assert case["method"] == op.method, case
        assert path_matches(case["path"], op.path), f"path {case['path']} 不属于 {op.path}"

    # 字段层断言：只对「该期望码声明了响应 schema」的用例生效。
    # 无 schema 的用例强行要求字段断言等于逼模型编造字段，prompt 也明令禁止。
    required_field_assertions = expect["min_field_assertions_per_case"]
    if required_field_assertions:
        for case in cases:
            schema = _response_schema_for(op, case["expected_status"])
            if schema is None:
                continue
            count = _case_field_assertion_count(case)
            assert count >= required_field_assertions, (
                f"status={case['expected_status']} 已声明响应 schema，"
                f"但只有 {count} 条字段层断言（要求 ≥{required_field_assertions}）: {case['assertions']}"
            )

    # enum 遵循度：只要求「至少一条用例用了合法枚举值」——枚举非法用例是 prompt 明确要求产出的
    enum_expect = expect.get("enum_field")
    if enum_expect:
        legal = [
            case
            for case in cases
            if (case.get("body") or {}).get(enum_expect["name"]) in enum_expect["values"]
        ]
        assert len(legal) >= enum_expect["min_cases_with_legal_value"], (
            f"没有任何用例在 body.{enum_expect['name']} 使用合法枚举值 "
            f"{enum_expect['values']}——模型可能没读到 enum 声明"
        )


# ------------------------------------------------------------------ ⑨ live：采纳率基线回归
@needs_llm
@pytest.mark.slow
def test_adoption_baseline_does_not_regress(live_results):
    """与 baseline.json 做相对比较：generated ≥ 基线×0.9、avg_trust_score ≥ 基线−5。

    why 用相对阈值：LLM 输出天然有抖动，绝对值断言会频繁误红；但「掉 10% 生成量」或
    「平均分掉 5 分」是真实的退化信号，不该被抖动淹没。
    $env:EVAL_WRITE_BASELINE=1 时改为重写 baseline（维护入口，不应进 CI）。
    """
    # 维护入口：EVAL_WRITE_BASELINE=1 时重写基线（人工确认后使用，不应进 CI）
    if os.getenv("EVAL_WRITE_BASELINE") == "1":
        record = _baseline_record(live_results)
        BASELINE_PATH.write_text(
            json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        pytest.skip(f"已重写 baseline.json：generated={record['total']['generated']}")

    assert BASELINE_PATH.is_file(), "缺少 baseline.json，先按 test_baseline_is_complete 的提示生成"

    baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    total = baseline["total"]

    generated = sum(r["generated"] for r in live_results.values())
    min_generated = total["generated"] * 0.9
    assert generated >= min_generated, (
        f"生成量退化：本次 {generated}，基线 {total['generated']}（下限 {min_generated:.1f}）"
    )

    all_cases = [case for result in live_results.values() for case in result["cases"]]
    trust_scores = [case["trust_score"] for case in all_cases]
    avg_trust = statistics.fmean(trust_scores) if trust_scores else 0.0
    assert avg_trust >= total["avg_trust_score"] - 5, (
        f"平均 trust_score 退化：本次 {avg_trust:.2f}，基线 {total['avg_trust_score']}"
        f"（下限 {total['avg_trust_score'] - 5:.2f}）"
    )

    # 偶发抖动只能被吸收、不能被掩盖：重试次数超过基线 +1 就说明 provider 稳定性在恶化
    retries = sum(r.get("transient_retries", 0) for r in live_results.values())
    assert retries <= total.get("transient_retries", 0) + 1, (
        f"LLM 偶发失败重试 {retries} 次，基线 {total.get('transient_retries', 0)} 次——"
        "provider 稳定性变差，请查看 generation_logs 的 validation_failed 明细"
    )

    # 逐 fixture 也要看住：整体均分可能被高分 fixture 掩盖掉某个 fixture 的塌方
    for name, entry in baseline["fixtures"].items():
        if name not in live_results:
            continue
        result = live_results[name]
        assert result["generated"] >= entry["generated"] * 0.9, (
            f"{name}: 生成量退化 本次={result['generated']} 基线={entry['generated']}"
        )
        assert result["avg_trust_score"] >= entry["avg_trust_score"] - 10, (
            f"{name}: 平均分退化 本次={result['avg_trust_score']} 基线={entry['avg_trust_score']}"
            "（单个 fixture 只有 3-7 条用例，均值方差大；总口径仍用 −5）"
        )
