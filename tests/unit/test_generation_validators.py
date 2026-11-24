# 本项目编码格式：UTF-8（无 BOM）。
# 语义校验单测：用 operation 契约反向校验 LLM 输出。
# 覆盖重点是「哪些判 error、哪些必须放行」——真实文档大面积不可判，误杀比漏判更伤生成率。
from __future__ import annotations

import pytest
from app.schemas.generate import GeneratedCase
from app.services.generation_validators import (
    _ROOT_OPAQUE,
    _assertion_target,
    _under_opaque,
    contract_from_operation,
    contract_from_snapshot,
    has_error,
    path_matches,
    schema_leaves,
    validate_case,
)
from app.utils.openapi_parser import parse_openapi


def _op(
    *,
    method="GET",
    path="/users",
    operation_id="op",
    parameters=None,
    request_body=None,
    responses=None,
    requires_auth=False,
):
    """构造单个 operation 的 ParsedOperation（走真实解析器，不手搓 dataclass）。

    requires_auth 默认 False：多数用例测的是 method/path/body 这些与鉴权无关的规则，
    显式给一个确定值，避免新加的鉴权自洽规则（auth_case_on_public_op）混进断言。
    要测鉴权相关的组合时显式传 True。
    """
    op: dict = {
        "operationId": operation_id,
        "responses": responses or {"200": {"description": "ok"}},
    }
    if parameters is not None:
        op["parameters"] = parameters
    if request_body is not None:
        op["requestBody"] = request_body
    doc = {"openapi": "3.0.3", "info": {"title": "t", "version": "1"}, "paths": {path: {}}}
    if requires_auth:
        # 走 per-op security：比文档级更明确，也让「显式声明优先」这条语义顺带被覆盖
        op["security"] = [{"Bearer": []}]
        doc["components"] = {"securitySchemes": {"Bearer": {"type": "http", "scheme": "bearer"}}}
    doc["paths"][path][method.lower()] = op
    return parse_openapi(doc).operations[0]


def _case(**over):
    base = {
        "name": "用例",
        "method": "GET",
        "path": "/users",
        "expected_status": 200,
        "assertions": [{"path": "status_code", "op": "eq", "value": 200}],
    }
    base.update(over)
    return GeneratedCase.model_validate(base)


# ---------- 必测四项：method / path / 编造字段 / 断言字段 ----------


def test_method_mismatch_is_error():
    """用户举的反例：文档是 GET，LLM 返回 DELETE —— 确认后执行会真发 DELETE。"""
    contract = contract_from_operation(_op(method="GET"))
    case = _case(method="DELETE")
    violations = validate_case(case, contract)
    assert [v.rule for v in violations] == ["method_mismatch"]
    assert violations[0].level == "error"
    assert has_error(violations)


def test_path_mismatch_is_error():
    contract = contract_from_operation(_op(path="/users/{id}"))
    case = _case(path="/orders/1")
    violations = validate_case(case, contract)
    assert "path_mismatch" in [v.rule for v in violations]
    assert has_error(violations)


def test_path_param_instantiation_allowed():
    """文档 /users/{id} 允许生成 /users/1——参数实例化不是不匹配。"""
    contract = contract_from_operation(_op(path="/users/{id}"))
    assert not has_error(validate_case(_case(path="/users/1"), contract))
    assert not has_error(validate_case(_case(path="/users/abc-def"), contract))


def test_path_extra_segment_rejected():
    contract = contract_from_operation(_op(path="/users/{id}"))
    assert has_error(validate_case(_case(path="/users/1/extra"), contract))


def test_path_trailing_slash_normalized():
    """尾斜杠在多数框架里等价，不该判违规。"""
    contract = contract_from_operation(_op(path="/users"))
    assert not has_error(validate_case(_case(path="/users/"), contract))


def test_unknown_params_is_error():
    contract = contract_from_operation(
        _op(parameters=[{"name": "limit", "in": "query", "schema": {"type": "integer"}}])
    )
    case = _case(params={"page": 1})
    violations = validate_case(case, contract)
    assert "params_unknown" in [v.rule for v in violations]
    assert has_error(violations)


def test_declared_params_allowed():
    contract = contract_from_operation(
        _op(parameters=[{"name": "limit", "in": "query", "schema": {"type": "integer"}}])
    )
    assert not has_error(validate_case(_case(params={"limit": 10}), contract))


def test_body_unknown_key_is_error():
    """properties 可枚举时才判 error——这是能判的 6/96 情形。"""
    contract = contract_from_operation(
        _op(
            method="POST",
            path="/users",
            request_body={
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {"name": {"type": "string"}},
                            "required": ["name"],
                        }
                    }
                },
            },
        )
    )
    case = _case(method="POST", body={"admin": True, "name": "x"})
    violations = validate_case(case, contract)
    assert "body_unknown_key" in [v.rule for v in violations]
    assert has_error(violations)


def test_body_missing_required_is_error():
    contract = contract_from_operation(
        _op(
            method="POST",
            request_body={
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {"name": {"type": "string"}},
                            "required": ["name"],
                        }
                    }
                }
            },
        )
    )
    violations = validate_case(_case(method="POST", body={"other": 1}), contract)
    rules = [v.rule for v in violations]
    assert "body_missing_required" in rules


def _required_name_contract():
    return contract_from_operation(
        _op(
            method="POST",
            request_body={
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {"name": {"type": "string"}},
                            "required": ["name"],
                        }
                    }
                }
            },
        )
    )


def test_missing_required_downgraded_to_warn_for_negative_case():
    """prompt 要求覆盖「缺必填」，负向用例的请求体天然不完整。

    若仍判 error，prompt 要求的这一整类用例会被自己的校验器结构性归零
    （实测 rejected 明细里 createOrder/login 全是这条）。
    """
    # why 用 {"other": 1} 而不是 {}：空 body 走的是「没传请求体」分支，
    # 根本不进字段校验（`if isinstance(body, dict) and body`），测不到规则 4。
    violations = validate_case(
        _case(method="POST", body={"other": 1}, expected_status=400), _required_name_contract()
    )
    missing = [v for v in violations if v.rule == "body_missing_required"]
    assert missing, "负向用例仍应被记录（降级不等于不判）"
    assert missing[0].level == "warn"
    assert not has_error(violations)


def test_missing_required_still_error_for_positive_case():
    """正向用例请求体不合法 = 一定跑不通，必须仍拒。降级只针对负向用例。"""
    violations = validate_case(
        _case(method="POST", body={"other": 1}, expected_status=201), _required_name_contract()
    )
    missing = [v for v in violations if v.rule == "body_missing_required"]
    assert missing and missing[0].level == "error"
    assert has_error(violations)


def test_method_mismatch_still_error_for_negative_case():
    """越权保护不得被负向用例的降级顺带放宽。

    method/path 不符是「打错接口」，与「故意发不合法请求体」是两件事——
    后者的降级不能成为前者的逃生口，否则 DELETE 打到 GET 接口又能进执行池。
    """
    contract = _required_name_contract()
    violations = validate_case(
        _case(method="DELETE", body={"other": 1}, expected_status=404), contract
    )
    mismatch = [v for v in violations if v.rule == "method_mismatch"]
    assert mismatch and mismatch[0].level == "error"
    assert has_error(violations)


def test_body_free_map_is_warn_not_error():
    """真实 ERP 文档 90/96 个请求体是 additionalProperties 自由 map ——
    判 error 会把它们全部拒掉，这里必须只 warn 放行。"""
    contract = contract_from_operation(
        _op(
            method="POST",
            request_body={
                "content": {
                    "application/json": {
                        "schema": {"type": "object", "additionalProperties": {"type": "object"}}
                    }
                }
            },
        )
    )
    violations = validate_case(_case(method="POST", body={"anything": 1}), contract)
    assert not has_error(violations)
    assert [v.rule for v in violations] == ["body_unjudgeable"]
    assert violations[0].level == "warn"


def test_assertion_unknown_field_is_warn_not_error():
    contract = contract_from_operation(
        _op(
            responses={
                "200": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {"code": {"type": "integer"}},
                            }
                        }
                    }
                }
            }
        )
    )
    case = _case(
        assertions=[
            {"path": "status_code", "op": "eq", "value": 200},
            {"path": "code", "op": "eq", "value": 0},
            {"path": "data.fabricated", "op": "eq", "value": 1},
        ]
    )
    violations = validate_case(case, contract)
    assert not has_error(violations)  # 断言问题只降分
    unknown = [v for v in violations if v.rule == "assertion_path_unknown"]
    assert len(unknown) == 1
    assert "data.fabricated" in unknown[0].detail


def test_assertion_under_opaque_node_allowed():
    """真实 ERP 文档 106 个 op 的 200.data 是裸 object ——
    data.records 这类断言无法判定，必须放行而不是判成编造。"""
    contract = contract_from_operation(
        _op(
            responses={
                "200": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "code": {"type": "integer"},
                                    "data": {"type": "object"},
                                },
                            }
                        }
                    }
                }
            }
        )
    )
    case = _case(
        assertions=[
            {"path": "status_code", "op": "eq", "value": 200},
            {"path": "data.records", "op": "exists"},
            {"path": "data.records.0.id", "op": "exists"},
        ]
    )
    violations = validate_case(case, contract)
    assert [v.rule for v in violations] == []


def test_assertion_array_index_normalized():
    """断言写 items.0.name，schema 叶子是 items[].name —— 不归一会全部误判。"""
    contract = contract_from_operation(
        _op(
            responses={
                "200": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "items": {
                                        "type": "array",
                                        "items": {
                                            "type": "object",
                                            "properties": {"name": {"type": "string"}},
                                        },
                                    }
                                },
                            }
                        }
                    }
                }
            }
        )
    )
    case = _case(
        assertions=[
            {"path": "status_code", "op": "eq", "value": 200},
            {"path": "items.0.name", "op": "eq", "value": "a"},
            {"path": "items.3.name", "op": "exists"},
        ]
    )
    assert [v.rule for v in validate_case(case, contract)] == []


# ---------- expected_status：文档没声明 4xx 时不扣分 ----------


def test_undeclared_status_warned_when_doc_declares_4xx():
    contract = contract_from_operation(
        _op(responses={"200": {"description": "ok"}, "404": {"description": "nf"}})
    )
    violations = validate_case(_case(expected_status=500), contract)
    assert [v.rule for v in violations] == ["expected_status_undeclared"]
    assert violations[0].level == "warn"


def test_4xx_case_not_penalized_when_doc_has_no_4xx():
    """文档只声明 2xx 时，4xx 用例是 prompt 要求产出的探索用例——
    把「文档写得糙」算在用例头上会让评分反向激励。"""
    contract = contract_from_operation(_op(responses={"200": {"description": "ok"}}))
    violations = validate_case(_case(expected_status=400), contract)
    assert violations == []


def test_declared_status_ok():
    contract = contract_from_operation(_op(responses={"200": {"description": "ok"}}))
    assert validate_case(_case(expected_status=200), contract) == []


# ---------- case_type 与 expected_status 自洽 ----------


def test_anonymous_case_expecting_success_is_error():
    """无 token 却期望 2xx：渲染层不会带任何鉴权头，这条用例必然稳定失败。

    收在 error 级是因为它放进去没有任何诊断价值——失败原因与用例本意无关。
    """
    contract = contract_from_operation(_op(responses={"200": {"description": "ok"}}))
    case = _case(case_type="anonymous", expected_status=200)
    violations = validate_case(case, contract)
    assert "auth_case_expects_success" in [v.rule for v in violations]
    assert has_error(violations)


def test_invalid_token_case_expecting_success_is_error():
    # 声明 2xx 才能让本规则单独被观察到（否则 expected_status_undeclared 会同时出现）
    # requires_auth=True：invalid_token 只在需要鉴权的接口上才有意义
    contract = contract_from_operation(
        _op(
            responses={"200": {"description": "ok"}, "201": {"description": "created"}},
            requires_auth=True,
        )
    )
    case = _case(case_type="invalid_token", expected_status=201)
    violations = validate_case(case, contract)
    assert [v.rule for v in violations] == ["auth_case_expects_success"]
    assert violations[0].level == "error"


def test_anonymous_case_expecting_4xx_is_clean():
    """正确的组合必须完全放行——这是修复不可证伪用例的正解。"""
    contract = contract_from_operation(
        _op(responses={"200": {"description": "ok"}}, requires_auth=True)
    )
    assert validate_case(_case(case_type="anonymous", expected_status=401), contract) == []
    assert validate_case(_case(case_type="invalid_token", expected_status=403), contract) == []
    assert validate_case(_case(case_type="anonymous", expected_status=404), contract) == []


def test_positive_case_expecting_401_is_warn_not_error():
    """带有效 token 却期望 401：只降分不拒——它可能是在探鉴权边界，误杀更伤生成率。"""
    contract = contract_from_operation(_op(responses={"200": {"description": "ok"}}))
    for status in (401, 403):
        violations = validate_case(_case(case_type="positive", expected_status=status), contract)
        assert [v.rule for v in violations] == ["auth_case_expects_success"]
        assert violations[0].level == "warn"
        assert not has_error(violations)


def test_positive_case_expecting_success_stays_clean():
    contract = contract_from_operation(_op(responses={"200": {"description": "ok"}}))
    assert validate_case(_case(case_type="positive", expected_status=200), contract) == []


def test_missing_resource_type_not_affected_by_auth_rule():
    """资源不存在不改请求头，鉴权规则不该对它产生任何判定。"""
    contract = contract_from_operation(_op(responses={"200": {"description": "ok"}}))
    assert validate_case(_case(case_type="missing_resource", expected_status=404), contract) == []


def test_auth_rule_tolerates_case_without_case_type_attr():
    """validate_case 的 case 可能是 GeneratedCase，也可能是历史 TestCase（属性为 None）。"""
    contract = contract_from_operation(_op(responses={"200": {"description": "ok"}}))
    case = _case(expected_status=200)
    assert getattr(case, "case_type", None) is not None  # GeneratedCase 有默认值
    case.case_type = None  # 模拟存量对象
    assert validate_case(case, contract) == []  # 收敛为 positive，不误判


# ---------- 契约视图 / 工具函数 ----------


def test_contract_from_operation_extracts_body_shape():
    contract = contract_from_operation(
        _op(
            method="POST",
            request_body={
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {"a": {"type": "string"}, "b": {"type": "integer"}},
                            "required": ["a"],
                        }
                    }
                }
            },
        )
    )
    assert contract.body_properties == {"a", "b"}
    assert contract.body_required == {"a"}
    assert contract.op_method == "POST"


def test_contract_body_properties_empty_for_free_map():
    contract = contract_from_operation(
        _op(
            method="POST",
            request_body={
                "content": {
                    "application/json": {
                        "schema": {"type": "object", "additionalProperties": {"type": "object"}}
                    }
                }
            },
        )
    )
    assert contract.body_properties == set()  # 不可枚举 → 校验方据此降级为 warn


def test_schema_leaves_separates_known_and_opaque():
    leaves, opaque = schema_leaves(
        {
            "type": "object",
            "properties": {"code": {"type": "integer"}, "data": {"type": "object"}},
        }
    )
    assert leaves == {"code"}
    assert opaque == {"data"}


def test_schema_leaves_handles_nested_and_arrays():
    leaves, opaque = schema_leaves(
        {
            "type": "object",
            "properties": {
                "list": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"id": {"type": "integer"}},
                    },
                }
            },
        }
    )
    assert leaves == {"list[].id"}
    assert opaque == set()


def test_schema_leaves_root_array_emits_no_empty_prefix():
    """根就是数组时不能产出 `[]`——它不是合法断言路径（AssertionItem 要求字母开头），
    会误导调用方拼出非法断言。

    但整棵树必须标为「不可判」而不是「字段不存在」：根数组没有可用的起始键，
    任何元素断言（`0.id`）都写不出来，若判 assertion_path_unknown 就是拿文档的
    响应形态惩罚用例（ERP 文档实测 33 个 op 的 200 是根数组）。
    """
    leaves, opaque = schema_leaves(
        {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "integer"}}}}
    )
    assert leaves == set()
    assert opaque == {_ROOT_OPAQUE}


def test_under_opaque_allows_every_assertion_when_root_unjudgeable():
    """根不可判时任何字段断言都放行——否则根数组接口会被系统性降分（每条断言 -10）。"""
    _leaves, opaque = schema_leaves({"type": "array", "items": {"type": "string"}})
    for path in ("0.id", "0.name", "items.0.id", "some.deep.path"):
        assert _under_opaque(_assertion_target(path), opaque)


def test_root_opaque_does_not_leak_into_object_schemas():
    """哨兵不能污染正常对象形态：对象仍要精确区分「已知叶子」与「不可判前缀」，
    根数组的放行不得让编造字段也蒙混过关。"""
    leaves, opaque = schema_leaves(
        {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "object"}}}
    )
    assert leaves == {"code"}
    assert opaque == {"data"}
    assert _ROOT_OPAQUE not in opaque
    # 可达：已知叶子走 leaves 命中，不可判前缀走 opaque 命中——两条路径各判各的
    assert "code" in leaves
    assert _under_opaque("data.records", opaque)
    # 不可达：完全没声明过的字段仍要被判出来
    assert not _under_opaque("nonexistent", opaque)


def test_schema_leaves_non_dict_node_is_opaque():
    """畸形 schema（布尔/字符串等非 dict 值）按不可判处理——宽容解析的产物不应让校验崩溃。"""
    leaves, opaque = schema_leaves(
        {"type": "object", "properties": {"weird": True, "ok": {"type": "string"}}}
    )
    assert leaves == {"ok"}
    assert opaque == {"weird"}


def test_path_matches_direct():
    assert path_matches("/users", "/users")
    assert path_matches("/users/1", "/users/{id}")
    assert not path_matches("/users", "/users/{id}")
    assert not path_matches("/users/1/extra", "/users/{id}")


@pytest.mark.parametrize(
    ("case_path", "op_path"),
    [
        ("/plugin/start/123", "/plugin/start/{id}"),
        ("/plugin/uninstall/9", "/plugin/uninstall/{id}"),
        ("/account/list", "/account/list"),
    ],
)
def test_path_matches_real_erp_shapes(case_path, op_path):
    """真实 ERP 文档里仅有的 4 个带路径参数的 op，规格必须支持。"""
    assert path_matches(case_path, op_path)


# ---------- 规则 8：鉴权前置条件与接口声明自洽 ----------


def test_anonymous_on_public_op_is_warn():
    """接口不需要鉴权却标 anonymous：请求会照常成功，期望的 4xx 拿不到。

    它与「带凭证却期望 401」是同一类错误的两头，故也扣分、也不拒。
    """
    contract = contract_from_operation(_op(responses={"200": {"description": "ok"}}))
    violations = validate_case(_case(case_type="anonymous", expected_status=401), contract)
    rules = [(v.rule, v.level) for v in violations]
    assert ("auth_case_on_public_op", "warn") in rules
    assert not has_error(violations)


def test_anonymous_on_auth_op_is_clean():
    """对照：接口确实需要鉴权时，anonymous 是正解，不得出现该规则。"""
    contract = contract_from_operation(
        _op(responses={"200": {"description": "ok"}}, requires_auth=True)
    )
    rules = [
        v.rule for v in validate_case(_case(case_type="anonymous", expected_status=401), contract)
    ]
    assert "auth_case_on_public_op" not in rules


def test_positive_case_never_triggers_public_op_rule():
    """positive 用例与鉴权声明无关（它总是带有效凭证），不该被这条规则波及。"""
    contract = contract_from_operation(_op(responses={"200": {"description": "ok"}}))
    rules = [
        v.rule for v in validate_case(_case(case_type="positive", expected_status=200), contract)
    ]
    assert "auth_case_on_public_op" not in rules


def test_snapshot_without_requires_auth_skips_rule():
    """旧快照没有 requires_auth 键 → 判不了就不判，不能误伤历史数据。"""
    snapshot = contract_from_snapshot(
        {
            "method": "GET",
            "path": "/users",
            "required": [],
            "signature": {},
            "response_status_codes": ["200"],
            "response_schemas": {},
        }
    )
    assert snapshot is not None and snapshot.requires_auth is None
    rules = [
        v.rule for v in validate_case(_case(case_type="anonymous", expected_status=401), snapshot)
    ]
    assert "auth_case_on_public_op" not in rules
