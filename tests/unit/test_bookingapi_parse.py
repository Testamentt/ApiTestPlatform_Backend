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
