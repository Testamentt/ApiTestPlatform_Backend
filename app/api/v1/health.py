# 本项目编码格式：UTF-8（无 BOM）。
# 健康检查。why：不做鉴权（部署探针用）；db/redis/worker 状态供运维判断。
from __future__ import annotations

import logging
import time

import redis
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.v1.deps import get_db
from app.core.config import get_settings

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])

# Worker 探活缓存。why 必须缓存：`celery_app.control.ping()` 会向 broker 广播并等待 worker 回复，
# 耗时可达 ping 超时（秒级）。健康探针往往每 10s 被调一次且可能有多个实例，
# 每次都真发广播会在 Worker 缺席时把探针拖成超时，反而让「探活」变成新的故障源。
# 缓存 TTL 远小于探针间隔即可：既能持续发现 Worker 掉线，又不放大 broker 压力。
_WORKER_CACHE_TTL_SECONDS = 20.0
_worker_cache: dict[str, object] = {"at": 0.0, "ok": False, "detail": "未探测"}


class HealthRead(BaseModel):
    status: str
    db: str
    redis: str
    # why 新增 worker：这是本系统最典型的故障态——Worker 挂了任务永远 pending，
    # 而 db/redis 都正常，探针一直报 ok，只能靠用户发现「任务卡住了」。
    worker: str = "unknown"
    # 队列积压（待执行消息数）。积压持续上升且 worker=down，即为派发侧故障的确定信号。
    queue_depth: int | None = None


def _probe_worker(now: float) -> tuple[str, str]:
    """探测是否有可用的 Celery Worker。返回 (状态, 说明)。

    why 不抛异常：探针自身绝不能把健康检查打挂——这里任何失败都归到 worker=down/error，
    主服务的 /health 仍然可读。
    """
    cached_at = float(_worker_cache.get("at") or 0.0)
    if now - cached_at < _WORKER_CACHE_TTL_SECONDS:
        return ("up" if _worker_cache.get("ok") else "down"), str(_worker_cache.get("detail"))

    ok = False
    detail = ""
    try:
        from app.celery_app import celery_app  # noqa: PLC0415  # 延迟导入：避开启动期循环

        if celery_app.conf.task_always_eager:
            # why 跳过 eager 模式：测试与某些单进程部署把任务同步执行、不连 broker，
            # 此时 control.ping() 没有意义（也没有 Worker 可问），
            # 强行调用只会得到一个与人无关的异常，把 /health 判成 degraded。
            # 这类环境本来就没有「Worker 缺席」这个故障态。
            return "skipped", "eager 模式（任务同步执行，无独立 Worker）"
        # timeout=1：探针不能等太久。返回形如 [{'celery@host': {'ok': 'pong'}}, ...]
        replies = celery_app.control.ping(timeout=1.0)
        ok = bool(replies)
        detail = f"{len(replies)} 个 worker 响应" if ok else "无 worker 响应"
    except Exception as exc:  # noqa: BLE001  # broker 不可用也要给结论，不能抛
        detail = f"探测失败: {exc}"
        logger.warning("health: worker 探测失败: %s", exc)

    _worker_cache.update({"at": now, "ok": ok, "detail": detail})
    return ("up" if ok else "down"), detail


def _probe_queue_depth(client: redis.Redis) -> int | None:
    """默认队列的待执行消息数（llen）。取不到返回 None，不参与健康判定。

    why 用默认队列名而非所有队列：本仓只用一个队列（celery.queue），
    列全部队列需要 scan，在探针里代价过高。
    """
    try:
        return int(client.llen(get_settings().celery.queue))
    except Exception:  # noqa: BLE001  # 旧版 Redis 或权限问题不应影响探活
        return None


@router.get("/health", response_model=HealthRead)
def health(db: Session = Depends(get_db)) -> HealthRead:
    db_status = "up"
    try:
        db.execute(text("SELECT 1"))
    except Exception:
        # why：健康检查探测失败属预期场景，warning 级记录（不刷堆栈），状态置 down 供探针降级
        logger.warning("health: db 探测失败", exc_info=True)
        db_status = "down"

    redis_status = "up"
    queue_depth: int | None = None
    try:
        settings = get_settings()
        r = redis.Redis(
            host=settings.redis.host,
            port=settings.redis.port,
            password=settings.redis.password or None,
            db=settings.redis.db,
            socket_timeout=settings.redis.socket_timeout,
        )
        try:
            r.ping()
            queue_depth = _probe_queue_depth(r)
        finally:
            # why：显式关闭连接——健康探针高频调用不应泄漏 Redis 连接
            r.close()
    except Exception:
        logger.warning("health: redis 探测失败", exc_info=True)
        redis_status = "down"

    # why worker 探测放在 redis 之后：broker 挂掉时 control.ping 也会失败，
    # 先判 redis 能让「broker 不可用」与「worker 缺席」在日志里区分开。
    worker_status, worker_detail = _probe_worker(time.monotonic())
    if worker_status == "down":
        logger.warning("health: worker 不可用 —— %s", worker_detail)

    # why worker down 只算 degraded 而不是 down：Web API 本身仍可正常读写用例、
    # 查询历史任务；只有「提交新任务」受影响。把它判成整体不可用会让负载均衡摘掉
    # 一个其实能服务的实例。是否告警由消费方按 status=degraded 自行决定。
    # why skipped 视为正常：eager/单进程形态本就没有独立 Worker 可探，不该报 degraded。
    worker_ok = worker_status in ("up", "skipped")
    healthy = db_status == "up" and redis_status == "up" and worker_ok
    return HealthRead(
        status="ok" if healthy else "degraded",
        db=db_status,
        redis=redis_status,
        worker=worker_status,
        queue_depth=queue_depth,
    )
