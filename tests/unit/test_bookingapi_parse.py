# 本项目编码格式：UTF-8（无 BOM）。
# 票多星 bookingAPI OpenAPI 产物解析冒烟（unit）。why：docs/examples/bookingapi-openapi3.json
# 由运行中的被测系统（http://127.0.0.1:8088/api/v3/api-docs，springdoc）抓取，是 parse / impact / generate
# 三个接口的默认示例入参；此处验证真实产物可被 parser 闭环解析，防「换示例文档后影响分析静默失效」。
from __future__ import annotations

import json
from pathlib import Path

from app.utils.openapi_parser import parse_openapi

_PRODUCT = Path(__file__).resolve().parents[2] / "docs" / "examples" / "bookingapi-openapi3.json"


def _load() -> dict:
    with _PRODUCT.open(encoding="utf-8") as f:
        return json.load(f)


def test_product_is_openapi3_and_parses_without_warnings():
    parsed = parse_openapi(_load())
    assert parsed.warnings == []
    # 真实产物规模：80 paths / 96 operations（springdoc 生成，换版本时数量会变，这里锁上下界）
    assert len(parsed.operation_ids) >= 90
    assert len(parsed.operation_ids) == len(set(parsed.operation_ids))


def test_core_booking_operations_present():
    parsed = parse_openapi(_load())
    ids = set(parsed.operation_ids)
    # 票务/分类/订单/登录是平台演示链路的主干接口
    for expected in ("list", "detail", "getOrderList", "createOrder", "login", "login_1"):
        assert expected in ids, f"缺少核心 operation: {expected}"
    get_tickets = next(op for op in parsed.operations if op.operation_id == "detail")
    assert get_tickets.method == "GET"
    assert get_tickets.path == "/tickets/{id}"


def test_request_body_and_query_params_extracted():
    parsed = parse_openapi(_load())
    create_order = next(op for op in parsed.operations if op.operation_id == "createOrder")
    assert create_order.method == "POST"
    assert create_order.request_body is not None
    assert create_order.request_body["schema"]
    list_orders = next(op for op in parsed.operations if op.operation_id == "getOrderList")
    assert {(p["name"], p["in"]) for p in list_orders.parameters} >= {
        ("page", "query"),
        ("pageSize", "query"),
    }


def test_hash_deterministic_and_servers_rewritten_to_local_backend():
    h1 = parse_openapi(_load()).operation_hashes
    h2 = parse_openapi(_load()).operation_hashes
    assert h1 == h2
    doc = _load()
    # why：示例文档的 servers 必须指向文档约定的本地被测系统，不能被抓取时的临时端口带偏
    assert doc["servers"][0]["url"] == "http://127.0.0.1:8088/api"
    assert doc["info"]["title"] == "票务App后端API文档"


# ---------- 鉴权声明提取 ----------


def test_document_level_security_marks_operations_as_requiring_auth():
    """bookingapi 的鉴权写在文档级 `security: [{Bearer: []}]`，96 个 op 无 per-op 声明。

    解析器必须把它套用到普通业务接口上——否则生成侧拿不到信号，只能全部按
    「需要鉴权」猜，case_type 就永远是 positive。
    """
    parsed = parse_openapi(_load())
    detail = next(op for op in parsed.operations if op.operation_id == "detail")
    assert detail.requires_auth is True
    assert detail.auth_schemes == ["Bearer"]
    # 快照也要带上，否则 confirm 链路做不了同一条自洽检查
    assert detail.contract["requires_auth"] is True


def test_login_endpoints_are_public_despite_document_level_security():
    """登录/注册类端点必须在**无凭证**时可调用，但文档没写 per-op `security: []`。

    按 OpenAPI 语义它们会继承文档级声明，被误判成「需要鉴权」；解析器用路径启发式兜底。
    这是对「文档没写全」的兜底，不是标准实现——所以要有测试钉住它的具体范围。
    """
    parsed = parse_openapi(_load())
    public = {op.path for op in parsed.operations if not op.requires_auth}
    assert "/admin/login" in public
    assert "/user/login" in public
    assert "/user/register" in public
    # 兜底不应扩大到普通业务接口
    assert "/tickets" not in public
    # 登出必须带凭证才能识别会话，不能被路径词形联想判成公开
    assert "/user/logout" not in public
    login = next(op for op in parsed.operations if op.path == "/admin/login")
    # scheme 名仍保留：说明「文档确实声明了 Bearer」，只是这条路径不要求携带
    assert login.auth_schemes == ["Bearer"]


def test_no_security_declaration_means_no_auth_required():
    """jshERP 这类完全不声明 security 的文档 → 全部 op 判为不需要鉴权（不是「未知」）。"""
    product = Path(__file__).resolve().parents[2] / "docs" / "examples" / "jsherp-openapi3.json"
    with product.open(encoding="utf-8") as f:
        parsed = parse_openapi(json.load(f))
    assert all(not op.requires_auth for op in parsed.operations)
    assert all(op.auth_schemes == [] for op in parsed.operations)


def test_explicit_per_operation_security_overrides_document_level():
    """per-op 显式声明优先于文档级：`security: []` 是「该接口不需要鉴权」的最强声明。"""
    doc = {
        "openapi": "3.0.3",
        "info": {"title": "t", "version": "1"},
        "security": [{"Bearer": []}],
        "components": {"securitySchemes": {"Bearer": {"type": "http", "scheme": "bearer"}}},
        "paths": {
            "/a": {"get": {"operationId": "a", "security": [], "responses": {"200": {}}}},
            # 路径含 login 但显式声明了 security → 以文档为准，仍判需要鉴权
            "/b/login": {
                "get": {"operationId": "b", "security": [{"Bearer": []}], "responses": {"200": {}}}
            },
            "/c": {"get": {"operationId": "c", "responses": {"200": {}}}},
        },
    }
    ops = {op.operation_id: op for op in parse_openapi(doc).operations}
    assert ops["a"].requires_auth is False
    assert ops["b"].requires_auth is True
    assert ops["c"].requires_auth is True
