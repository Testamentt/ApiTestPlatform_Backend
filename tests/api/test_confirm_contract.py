# 本项目编码格式：UTF-8（无 BOM）。
# confirm 路径语义校验：激活是进执行池的唯一入口，形状合法不等于「属于这个接口」。
from __future__ import annotations

import json

from app.models.api_definition import ApiDefinition
from app.models.test_case import TestCase
from app.utils.openapi_parser import parse_openapi

DOC = {
    "openapi": "3.0.3",
    "info": {"title": "t", "version": "1"},
    "paths": {
        "/users/{id}": {
            "get": {
                "operationId": "getUser",
                "parameters": [
                    {"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}
                ],
                "responses": {"200": {"description": "ok"}, "404": {"description": "nf"}},
            },
            "delete": {
                "operationId": "deleteUser",
                "parameters": [
                    {"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}
                ],
                "responses": {"204": {"description": "done"}},
            },
        }
    },
}


def _seed_snapshot(session_factory, document=None, version="v1"):
    """把文档解析结果落成 api_definitions 快照（confirm 侧唯一数据源）。"""
    parsed = parse_openapi(document or DOC)
    with session_factory() as s:
        s.add(
            ApiDefinition(
                version=version,
                hash_version=2,
                operation_ids=parsed.operation_ids,
                operation_hashes=parsed.operation_hashes,
                operation_contracts=parsed.operation_contracts,
            )
        )
        s.commit()


def _seed_case(session_factory, **over):
    payload = {
        "name": "用例",
        "operation_id": "getUser",
        "method": "GET",
        "path": "/users/1",
        "expected_status": 200,
    }
    payload.update(over)
    with session_factory() as s:
        case = TestCase(**payload)
        s.add(case)
        s.commit()
        return case.id


def _confirm(client, case_id, reviewer="demo"):
    return client.post(f"/api/v1/cases/{case_id}/confirm", json={"reviewer": reviewer})


def test_confirm_rejects_wrong_method(client, session_factory):
    """核心场景：DELETE 打到 GET 接口。形状校验全程放行，只有语义校验能拦。"""
    _seed_snapshot(session_factory)
    cid = _seed_case(session_factory, method="DELETE", path="/users/1", operation_id="getUser")
    r = _confirm(client, cid)
    assert r.status_code == 422
    assert r.json()["code"] == "CASE_CONTRACT_MISMATCH"
    assert "method" in r.json()["detail"]


def test_confirm_rejects_wrong_path(client, session_factory):
    _seed_snapshot(session_factory)
    cid = _seed_case(session_factory, path="/orders/1", operation_id="getUser")
    r = _confirm(client, cid)
    assert r.status_code == 422
    assert r.json()["code"] == "CASE_CONTRACT_MISMATCH"


def test_confirm_accepts_matching_case(client, session_factory):
    _seed_snapshot(session_factory)
    cid = _seed_case(session_factory)  # GET /users/1 符合 getUser 契约
    r = _confirm(client, cid)
    assert r.status_code == 200
    assert r.json()["data"]["status"] == "active"


def test_confirm_accepts_path_param_instantiation(client, session_factory):
    """文档 /users/{id} 允许 /users/42 —— 参数实例化不是不匹配。"""
    _seed_snapshot(session_factory)
    cid = _seed_case(session_factory, path="/users/42")
    assert _confirm(client, cid).status_code == 200


def test_confirm_rejects_unknown_params(client, session_factory):
    _seed_snapshot(session_factory)
    cid = _seed_case(session_factory, params={"page": 1})
    r = _confirm(client, cid)
    assert r.status_code == 422
    assert "params" in r.json()["detail"]


def test_confirm_does_not_block_on_warn_level(client, session_factory):
    """warn 级（期望码未在文档声明）只影响评分，不应阻断激活——
    否则手工识别出的探索性用例永远进不了执行池。"""
    _seed_snapshot(session_factory)
    cid = _seed_case(session_factory, expected_status=500)
    assert _confirm(client, cid).status_code == 200


def test_confirm_without_snapshot_degrades_to_shape_only(client):
    """库里没有快照时无从判定，必须放行（否则全新环境手工用例全部无法激活）。"""
    cid = _seed_case_simple(client)
    assert _confirm(client, cid).status_code == 200


def test_confirm_with_stale_snapshot_missing_method_degrades(client, session_factory):
    """旧版本落库的快照没有 method/path —— 降级为不阻断，不能让历史数据永久锁死。"""
    with session_factory() as s:
        s.add(
            ApiDefinition(
                version="v-old",
                hash_version=1,
                operation_ids=["getUser"],
                operation_hashes={"getUser": {"request": "x", "response": "y"}},
                operation_contracts={
                    "getUser": {
                        "required": [],
                        "signature": {},
                        "response_status_codes": ["200"],
                    }
                },
            )
        )
        s.commit()
    cid = _seed_case(session_factory, method="DELETE")  # 若按新规则应被拒
    assert _confirm(client, cid).status_code == 200  # 但旧快照判定不了 → 放行


def test_confirm_unknown_operation_id_degrades(client, session_factory):
    """operation_id 不在最新快照里（文档已移除该接口）→ 无从判定，不阻断。"""
    _seed_snapshot(session_factory)
    cid = _seed_case(session_factory, operation_id="ghostOp", path="/ghost")
    assert _confirm(client, cid).status_code == 200


def test_contract_snapshot_includes_method_and_path():
    """快照必须带 method/path —— 否则 confirm 侧核心校验无从下手。"""
    parsed = parse_openapi(DOC)
    contract = parsed.operation_contracts["getUser"]
    assert contract["method"] == "GET"
    assert contract["path"] == "/users/{id}"
    assert "200" in contract["response_schemas"]
    # 加键不得影响 hash（_hash_op 不读 contract）
    assert set(parsed.operation_hashes["getUser"]) == {"request", "response"}


def test_snapshot_contract_roundtrip():
    """解析产物 → 快照 dict → 适配器还原，校验结果必须与原契约一致。"""
    from app.schemas.generate import GeneratedCase
    from app.services.generation_validators import (
        contract_from_operation,
        contract_from_snapshot,
        validate_case,
    )

    op = next(o for o in parse_openapi(DOC).operations if o.operation_id == "getUser")
    direct = contract_from_operation(op)
    snapshot = contract_from_snapshot(json.loads(json.dumps(op.contract)))
    assert snapshot is not None

    case = GeneratedCase.model_validate(
        {
            "name": "x",
            "method": "GET",
            "path": "/users/1",
            "expected_status": 200,
            "params": {"id": 1},
        }
    )
    assert [v.rule for v in validate_case(case, direct)] == [
        v.rule for v in validate_case(case, snapshot)
    ]


def _seed_case_simple(client):
    r = client.post(
        "/api/v1/cases",
        json={"name": "c", "operation_id": "op", "method": "GET", "path": "/x"},
    )
    return r.json()["data"]["id"]


# ---------- 必填 path 参数 + 有 body 的组合（曾经的 100% 误拒） ----------

# why 单独一份文档：这是 REST 里最常见的形态（PUT /orders/{id} 带 body），
# 也是 confirm 链路唯一漏掉的组合——此前的用例全部是「有 path 参数但无 body」，
# 恰好绕开了「path 必填参数被误当成 body 必填字段」的缺陷。
DOC_WITH_BODY = {
    "openapi": "3.0.3",
    "info": {"title": "t", "version": "1"},
    "paths": {
        "/orders/{orderId}": {
            "put": {
                "operationId": "updateOrder",
                "parameters": [
                    {
                        "name": "orderId",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"},
                    }
                ],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {"amount": {"type": "number"}},
                                "required": ["amount"],
                            }
                        }
                    },
                },
                "responses": {"200": {"description": "ok"}},
            }
        }
    },
}


def test_snapshot_body_required_excludes_path_params():
    """快照的 body_required 只能含请求体字段，不得混入必填 path/query 参数。

    why 单独断言键的语义：`required` 是 breaking 判定口径（请求侧全部必需项），
    `body_required` 才是校验口径。两者混用会让 confirm 要求 body 里出现 orderId。
    """
    contract = parse_openapi(DOC_WITH_BODY).operation_contracts["updateOrder"]
    assert contract["required"] == ["amount", "orderId"]  # breaking 口径：两者都算必需
    assert contract["body_required"] == ["amount"]  # 校验口径：只有请求体字段


def test_confirm_accepts_path_param_case_with_body(client, session_factory):
    """必填 path 参数 + 必填 body 字段的接口：合法用例必须能激活（回归 P0）。

    why 是回归用例：修复前 snapshot 的 body_required 混入 orderId，
    这条 body 只含 amount 的用例会被判 body_missing_required 而永远无法激活——
    且 prompt 明确要求 body 只含 schema 字段，模型不可能自己修好，属确定性失败。
    """
    _seed_snapshot(session_factory, DOC_WITH_BODY)
    cid = _seed_case(
        session_factory,
        operation_id="updateOrder",
        method="PUT",
        path="/orders/1",
        expected_status=200,
        body={"amount": 10},
    )
    r = _confirm(client, cid)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "active"


def test_confirm_still_rejects_genuinely_missing_body_field(client, session_factory):
    """反向守卫：真的缺请求体必填字段时必须仍然拒绝（别把 P0 修成「永不校验」）。"""
    _seed_snapshot(session_factory, DOC_WITH_BODY)
    cid = _seed_case(
        session_factory,
        operation_id="updateOrder",
        method="PUT",
        path="/orders/1",
        expected_status=200,
        body={"note": "只有非法字段"},  # 缺 amount
    )
    r = _confirm(client, cid)
    assert r.status_code == 422
    assert r.json()["code"] == "CASE_CONTRACT_MISMATCH"


def test_snapshot_without_body_required_key_falls_back_to_required_minus_params():
    """旧快照（本次修复前落库）没有 body_required：按 required − param_names 还原。

    why 要还原而不是直接跳过校验：两个集合都在同一份快照里，差集正好是
    「请求体顶层必填字段」，无需重建旧快照即可修正历史数据的判定口径。
    """
    from app.services.generation_validators import contract_from_snapshot

    legacy = {
        "method": "PUT",
        "path": "/orders/{orderId}",
        "required": ["amount", "orderId"],
        "signature": {
            "param:path:orderId": {"type": "string", "enum": []},
            "body.amount": {"type": "number", "enum": []},
        },
        "response_status_codes": ["200"],
        "response_schemas": {"200": {"type": "object"}},
    }
    restored = contract_from_snapshot(legacy)
    assert restored is not None
    assert restored.body_required == {"amount"}  # orderId 是 path 参数，已被差集剔除
