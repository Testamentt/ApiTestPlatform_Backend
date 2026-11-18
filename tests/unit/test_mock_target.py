# 本项目编码格式：UTF-8（无 BOM）。
# mock 目标服务测试（demo 脚本但属执行链路演示依赖）：
# 票多星 bookingAPI 兼容子集——票务/分类/登录/鉴权/业务码形状，
# 以及 /delay 不得阻塞事件循环（time.sleep 会卡死并发请求）。
from __future__ import annotations

import asyncio
import importlib.util
import time
from pathlib import Path

import httpx
import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "mock_target.py"
_spec = importlib.util.spec_from_file_location("mock_target", _SCRIPT)
mock_target = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mock_target)


@pytest.fixture()
def client():
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mock_target.app), base_url="http://mock"
    )


@pytest.fixture(autouse=True)
def _no_mock_creds(monkeypatch):
    # why：默认不注入凭证 → mock 接受任意登录（离线演示开箱即用）；
    # 需要验证「错误密码」分支的用例自行 setenv
    monkeypatch.delenv("BOOKING_TEST_USERNAME", raising=False)
    monkeypatch.delenv("BOOKING_TEST_PASSWORD", raising=False)


def _run(scenario):
    return asyncio.run(scenario())


def test_delay_does_not_block_event_loop(client):
    # why：/delay 曾用 time.sleep 阻塞事件循环——延迟期间并发请求全部卡死。
    # 计时从「发起 /delay/1 之前」开始：阻塞实现下 /api/tickets 被拖到延迟结束（elapsed≈1s+），
    # async 实现下 /api/tickets 在 0.1s 后即返回（<0.5s）
    async def scenario():
        async with client as c:
            start = time.monotonic()
            delay_task = asyncio.create_task(c.get("/delay/1"))
            await asyncio.sleep(0.1)  # 让 /delay 先进入 sleep
            r_tickets = await c.get("/api/tickets")
            elapsed = time.monotonic() - start
            r_delay = await delay_task
            return r_tickets, r_delay, elapsed

    r_tickets, r_delay, elapsed = _run(scenario)
    assert r_tickets.status_code == 200
    assert r_delay.status_code == 200
    assert elapsed < 0.5, f"/api/tickets 被 /delay 阻塞了 {elapsed:.2f}s（事件循环被 sleep 卡住）"


def test_status_by_code_drives_expected_status(client):
    # why：4xx/5xx 场景靠 /status/{code} 直接驱动 expected_status 断言
    async def scenario():
        async with client as c:
            return (await c.get("/status/404")).status_code, (
                await c.post("/status/500")
            ).status_code

    assert _run(scenario) == (404, 500)


def test_tickets_list_envelope_matches_bookingapi(client):
    async def scenario():
        async with client as c:
            return await c.get("/api/tickets", params={"page": 1, "pageSize": 2})

    r = _run(scenario)
    body = r.json()
    assert r.status_code == 200
    assert body["code"] == 0 and body["message"] == "success" and body["success"] is True
    data = body["data"]
    assert data["pageNum"] == 1 and data["pageSize"] == 2 and data["total"] == 3
    assert len(data["list"]) == 2 and data["list"][0]["id"] == 1


def test_categories_envelope(client):
    async def scenario():
        async with client as c:
            return await c.get("/api/categories")

    body = _run(scenario).json()
    assert body["code"] == 0
    assert len(body["data"]) == 8


def test_ticket_detail_and_business_404(client):
    # why：真实后端对不存在票务回 HTTP 200 + code=404（业务错误）——两层断言（HTTP 基线 + 业务码）
    async def scenario():
        async with client as c:
            return await c.get("/api/tickets/2"), await c.get("/api/tickets/999999")

    ok, missing = _run(scenario)
    assert ok.status_code == 200 and ok.json()["data"]["id"] == 2
    assert missing.status_code == 200
    assert missing.json()["code"] == 404 and missing.json()["data"] is None


def test_protected_endpoint_requires_bearer(client):
    # why：鉴权异常用例场景——无/非 Bearer 凭证 401，有效 Bearer 放行
    async def scenario():
        async with client as c:
            no_token = await c.get("/api/orders")
            bad_scheme = await c.get("/api/orders", headers={"Authorization": "Token x"})
            ok = await c.get("/api/orders", headers={"Authorization": "Bearer mock-token"})
            return no_token.status_code, bad_scheme.status_code, ok.status_code

    assert _run(scenario) == (401, 401, 200)


def test_login_returns_booking_token_shape(client):
    async def scenario():
        async with client as c:
            return await c.post(
                "/api/admin/login", json={"username": "admin", "password": "whatever"}
            )

    body = _run(scenario).json()
    assert body["code"] == 0
    assert body["data"]["token"] == body["data"]["token"]
    assert body["data"]["token"].startswith("mock-token-")
    assert body["data"]["expiresIn"] == 86400


def test_login_rejects_wrong_password_when_creds_configured(client, monkeypatch):
    # why：.env 显式给了 BOOKING_TEST_* 时按同口径校验——「错误密码」用例离线可演示
    monkeypatch.setenv("BOOKING_TEST_USERNAME", "admin")
    monkeypatch.setenv("BOOKING_TEST_PASSWORD", "RightPass123")

    async def scenario():
        async with client as c:
            good = await c.post(
                "/api/admin/login", json={"username": "admin", "password": "RightPass123"}
            )
            bad = await c.post("/api/admin/login", json={"username": "admin", "password": "wrong"})
            empty = await c.post("/api/user/login", json={"username": "admin"})
            return good, bad, empty

    good, bad, empty = _run(scenario)
    assert good.json()["code"] == 0
    assert bad.json()["code"] == 100103 and bad.json()["success"] is False
    assert empty.json()["code"] == 100600


def test_health_endpoints(client):
    async def scenario():
        async with client as c:
            return await c.get("/health"), await c.get("/api/actuator/health")

    health, actuator = _run(scenario)
    assert health.json()["status"] == "ok"
    assert actuator.json()["status"] == "UP"
