# 本项目编码格式：UTF-8（无 BOM）。
# 本地 mock 目标服务（票多星 bookingAPI 兼容子集）。why：roadmap「演示稳定性」——被测系统真实后端
# （bookingAPI，http://127.0.0.1:8088/api）不可用或不想连库时，把 base_url 指向本服务即可全离线复现
# 执行链路；响应封套/字段形状与真实 bookingAPI 对齐（code/message/data/timestamp/requestId/success），
# 演示讲解无需两套话术。
# 只覆盖执行演示常用端点（票务/分类/登录/订单/健康检查 + 状态码与延迟两个控制端点）；
# 独立脚本不入 app/（非业务代码，不进镜像 COPY）。
from __future__ import annotations

import asyncio
import os
import time
import uuid
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

app = FastAPI(title="mock-target-bookingapi", docs_url=None, redoc_url=None)

# why：演示用的最小票务数据集，字段与真实 GET /api/tickets 列表项一致
_TICKETS: list[dict[str, Any]] = [
    {
        "id": 1,
        "title": "周杰伦2026世界巡回演唱会",
        "price": 380.0,
        "venue": "梅赛德斯奔驰文化中心",
        "date": "2026-05-01",
        "category": "演唱会",
        "imageUrl": "https://cdn.example.com/ticket/1.jpg",
        "status": 2,
        "statusName": "售票中",
    },
    {
        "id": 2,
        "title": "2026维也纳新年音乐会",
        "price": 280.0,
        "venue": "国家大剧院",
        "date": "2026-01-01",
        "category": "音乐会",
        "imageUrl": "https://cdn.example.com/ticket/2.jpg",
        "status": 2,
        "statusName": "售票中",
    },
    {
        "id": 3,
        "title": "经典芭蕾舞《天鹅湖》",
        "price": 180.0,
        "venue": "梅赛德斯奔驰文化中心",
        "date": "2026-06-15",
        "category": "舞蹈/芭蕾",
        "imageUrl": "https://cdn.example.com/ticket/3.jpg",
        "status": 2,
        "statusName": "售票中",
    },
]

_CATEGORIES = [
    {"id": 1, "name": "演唱会", "icon": None, "count": 1},
    {"id": 2, "name": "音乐会", "icon": None, "count": 1},
    {"id": 3, "name": "戏剧/舞台剧", "icon": None, "count": 0},
    {"id": 4, "name": "舞蹈/芭蕾", "icon": None, "count": 1},
    {"id": 5, "name": "体育赛事", "icon": None, "count": 0},
    {"id": 6, "name": "儿童亲子", "icon": None, "count": 0},
    {"id": 7, "name": "展览/博览会", "icon": None, "count": 0},
    {"id": 8, "name": "其他", "icon": None, "count": 0},
]


def _envelope(data: Any, message: str = "success", code: int = 0) -> dict:
    """票多星统一响应封套。why：真实后端同时返回 timestamp/requestId/success，
    字段形状一致才能让平台的字段级断言（如 code eq 0、data.total exists）离线可验。"""
    return {
        "code": code,
        "message": message,
        "data": data,
        "timestamp": int(time.time() * 1000),
        "requestId": None,
        "success": code == 0,
    }


def _unauthorized(message: str = "未登录或Token已过期") -> JSONResponse:
    # why：真实 interceptor 对缺失/非法 Bearer 直接回 HTTP 401 + 业务封套
    return JSONResponse(status_code=401, content={"code": 401, "message": message})


def _bearer_token(request: Request) -> str | None:
    raw = request.headers.get("authorization") or ""
    prefix = "Bearer "
    if raw.startswith(prefix) and len(raw) > len(prefix):
        return raw[len(prefix) :]
    return None


def _require_token(request: Request) -> JSONResponse | None:
    if _bearer_token(request):
        return None
    return _unauthorized()


def _login(payload: dict) -> dict:
    username = str(payload.get("username") or "")
    password = str(payload.get("password") or "")
    if not username or not password:
        return _envelope(None, "参数不能为空", code=100600)
    # why：离线演示默认接受任意凭证；/.env 里显式给了 BOOKING_TEST_* 时按同一口径校验，
    # 这样「登录取 token」与「错误密码」两类用例在离线 mock 上也都能演示
    expected_user = os.environ.get("BOOKING_TEST_USERNAME", "")
    expected_pwd = os.environ.get("BOOKING_TEST_PASSWORD", "")
    if expected_user and expected_pwd and (username != expected_user or password != expected_pwd):
        return _envelope(None, "用户名或密码错误", code=100103)
    return _envelope(
        {
            "userId": 1,
            "username": username,
            "nickname": username,
            "phone": "13800138000",
            "email": "mock@example.com",
            "userType": 1,
            "userLevel": 10 if username == "admin" else 1,
            "avatar": None,
            "token": f"mock-token-{uuid.uuid5(uuid.NAMESPACE_DNS, username).hex}",
            "expiresIn": 86400,
        }
    )


@app.get("/health")
def health() -> dict:
    # why：compose/本地就绪探测用（与 /api/actuator/health 分离，便于探活脚本复用）
    return {"status": "ok", "service": "mock-target-bookingapi"}


@app.get("/api/actuator/health")
def actuator_health() -> dict:
    return {"status": "UP", "components": {"db": {"status": "UP"}, "diskSpace": {"status": "UP"}}}


@app.get("/api/tickets")
def list_tickets(page: int = 1, pageSize: int = 10) -> dict:
    page_size = max(1, min(pageSize, 100))
    start = max(0, (page - 1) * page_size)
    items = _TICKETS[start : start + page_size]
    total = len(_TICKETS)
    return _envelope(
        {
            "list": items,
            "pageNum": page,
            "pageSize": page_size,
            "total": total,
            "pages": (total + page_size - 1) // page_size,
            "hasPrevious": page > 1,
            "hasNext": start + page_size < total,
        }
    )


@app.get("/api/tickets/hot")
def hot_tickets() -> dict:
    return _envelope(_TICKETS[:2])


@app.get("/api/tickets/{ticket_id}")
def ticket_detail(ticket_id: int) -> dict:
    for item in _TICKETS:
        if item["id"] == ticket_id:
            detail = {
                **item,
                "venueId": 1,
                "name": item["title"],
                "poster": item["imageUrl"],
                "description": "mock 票务详情",
                "venueName": item["venue"],
                "showDate": item["date"],
                "showTime": "19:30",
                "minimumPrice": item["price"],
                "maximumPrice": item["price"] * 3,
                "totalStock": 2000,
                "availableStock": 1800,
                "priceLevels": [{"id": 1, "name": "普通票", "price": item["price"]}],
                "sessions": [
                    {"id": 1, "sessionName": "默认场", "showDate": item["date"], "status": 1}
                ],
            }
            return _envelope(detail)
    # why：真实后端对不存在票务回 HTTP 200 + code=404（业务错误），不是 HTTP 404——
    # 平台由此可演示「HTTP 契约基线 200 + 业务码断言 code != 0」两层断言
    return _envelope(None, "票务不存在", code=404)


@app.get("/api/categories")
def categories() -> dict:
    return _envelope(_CATEGORIES)


@app.get("/api/banners")
def banners() -> dict:
    return _envelope([])


@app.post("/api/admin/login")
async def admin_login(request: Request) -> dict:
    return _login(await _json_body(request))


@app.post("/api/user/login")
async def user_login(request: Request) -> dict:
    return _login(await _json_body(request))


@app.post("/api/user/register")
async def user_register(request: Request) -> dict:
    payload = await _json_body(request)
    if not payload.get("username") or not payload.get("password") or not payload.get("phone"):
        return _envelope(None, "参数不能为空", code=100600)
    return _envelope(100001)


@app.get("/api/orders")
def list_orders(request: Request):
    # why 不标 JSONResponse|dict 返回注解：FastAPI 会把 Union 当 Pydantic 响应模型解析而报错
    if (err := _require_token(request)) is not None:
        return err
    return _envelope({"list": [], "pageNum": 1, "pageSize": 10, "total": 0, "pages": 0})


@app.post("/api/orders")
async def create_order(request: Request):
    if (err := _require_token(request)) is not None:
        return err
    await _json_body(request)
    return _envelope(
        {
            "orderId": 100001,
            "orderNo": "T20261117000001",
            "totalAmount": 280.0,
            "discountAmount": 0.0,
            "payAmount": 280.0,
        }
    )


async def _json_body(request: Request) -> dict:
    # why：坏 body 演示场景降级为空 dict——mock 不因解析失败 500，错误分支由业务校验给出业务码
    try:
        payload = await request.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


# ---- 演示控制端点（非票多星业务接口，供状态码/超时两类场景使用）----


@app.api_route(
    "/status/{code}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
)
def status_by_code(code: int, response: Response) -> dict:
    # why：4xx/5xx 场景直接驱动 expected_status 断言（如 401/403/404/500），无需真实业务逻辑；
    # 夹逼 100-599——0/600 等非法值会让 httpx 报协议错误而非拿到预期状态码
    response.status_code = max(100, min(code, 599))
    return {"code": code}


@app.api_route("/delay/{seconds}", methods=["GET", "POST"])
async def delay(seconds: float, request: Request) -> dict:
    # why：演示「任务超时劫持」——tasks.timeout_seconds 调小 + 本端点长延迟即触发 SUBPROCESS_TIMEOUT；
    # 上限 10s 防 mock 自身被长请求拖死。await asyncio.sleep（而非 time.sleep）：不阻塞事件循环，
    # 延迟期间其他演示请求照常服务（async def 内禁阻塞调用）
    await asyncio.sleep(min(seconds, 10))
    return _envelope({"url": str(request.url)})


if __name__ == "__main__":
    import uvicorn

    # why：host 经 env 注入——compose 内网需 0.0.0.0，本地默认仅回环（不对外暴露）
    uvicorn.run(
        app,
        host=os.environ.get("MOCK_TARGET_HOST", "127.0.0.1"),
        port=int(os.environ.get("MOCK_TARGET_PORT", "9999")),
    )
