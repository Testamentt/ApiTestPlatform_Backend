# 本项目编码格式：UTF-8（无 BOM）。
# 健康检查接口测试：db/redis 探测 up/down 组合，mock 真实 Redis 连接（不依赖本机 Redis）。
from __future__ import annotations

from app.api.v1.deps import get_db
from app.main import app
from fastapi.testclient import TestClient


class _FakeRedis:
    """ping 成功/失败的假 Redis（带 close 追踪，资源释放回归）。"""

    def __init__(self, *, ok=True, **kw):
        self._ok = ok
        self.closed = False

    def ping(self):
        if not self._ok:
            raise ConnectionError("redis down")
        return True

    def close(self):
        self.closed = True


def test_health_ok(client, monkeypatch):
    instances: list[_FakeRedis] = []

    def _factory(**kw):
        inst = _FakeRedis(**kw)
        instances.append(inst)
        return inst

    monkeypatch.setattr("app.api.v1.health.redis.Redis", _factory)
    r = client.get("/api/v1/health")
    assert r.status_code == 200
    data = r.json()
    assert data["status"] == "ok"
    assert data["db"] == "up"
    assert data["redis"] == "up"
    assert instances and instances[0].closed  # 探测后连接已关闭


def test_health_redis_down_degraded(client, monkeypatch):
    monkeypatch.setattr("app.api.v1.health.redis.Redis", lambda **kw: _FakeRedis(ok=False))
    r = client.get("/api/v1/health")
    data = r.json()
    assert data["redis"] == "down"
    assert data["status"] == "degraded"
    assert data["db"] == "up"


def test_health_db_down_degraded(monkeypatch):
    class _BoomSession:
        def execute(self, *a, **k):
            raise Exception("db down")

        def close(self):
            pass

    def _override_get_db():
        yield _BoomSession()

    monkeypatch.setattr("app.api.v1.health.redis.Redis", _FakeRedis)
    app.dependency_overrides[get_db] = _override_get_db
    try:
        r = TestClient(app).get("/api/v1/health")
    finally:
        app.dependency_overrides.clear()
    data = r.json()
    assert data["db"] == "down"
    assert data["status"] == "degraded"


# ---------- Worker 探活与队列积压 ----------


def test_health_reports_worker_up(client, monkeypatch):
    """有 Worker 响应时 worker=up 且整体 ok。"""
    from app.api.v1 import health as health_mod

    class _FakeRedisLLen(_FakeRedis):
        def llen(self, name):
            return 3

    monkeypatch.setattr("app.api.v1.health.redis.Redis", lambda **kw: _FakeRedisLLen())
    health_mod._worker_cache.update({"at": 0.0, "ok": True, "detail": "1 个 worker 响应"})
    monkeypatch.setattr(health_mod, "_probe_worker", lambda now: ("up", "1 个 worker 响应"))

    data = client.get("/api/v1/health").json()
    assert data["worker"] == "up"
    assert data["status"] == "ok"
    assert data["queue_depth"] == 3


def test_health_worker_down_is_degraded(client, monkeypatch):
    """Worker 缺席必须体现为 degraded——这正是「任务永远 pending 但探针全绿」的盲区。

    why 是关键回归：此前 /health 只探 db 与 redis，两者都正常时报 ok，
    而 Worker 已挂、任务永远排队，没有任何探针会报警。
    """
    from app.api.v1 import health as health_mod

    monkeypatch.setattr("app.api.v1.health.redis.Redis", lambda **kw: _FakeRedis())
    monkeypatch.setattr(health_mod, "_probe_worker", lambda now: ("down", "无 worker 响应"))

    data = client.get("/api/v1/health").json()
    assert data["worker"] == "down"
    assert data["status"] == "degraded"
    # why 只降级不判 down：Web API 仍能读写用例与查询历史任务，
    # 判成整体不可用会让负载均衡摘掉一个其实能服务的实例
    assert data["db"] == "up"


def test_health_worker_skipped_in_eager_mode(client, monkeypatch):
    """eager/单进程形态没有独立 Worker，必须 skipped 且不影响整体状态。"""
    from app.api.v1 import health as health_mod

    monkeypatch.setattr("app.api.v1.health.redis.Redis", lambda **kw: _FakeRedis())
    monkeypatch.setattr(health_mod, "_probe_worker", lambda now: ("skipped", "eager 模式"))

    data = client.get("/api/v1/health").json()
    assert data["worker"] == "skipped"
    assert data["status"] == "ok"  # skipped 不算故障


def test_health_probe_is_cached(monkeypatch):
    """同一 TTL 内只真探一次——否则每个探针都广播 ping，Worker 缺席时把探活拖成超时。

    why 测真实 _probe_worker（不整体 mock）：缓存逻辑就在它内部，
    mock 掉它等于把要验证的行为一起替身了。
    """
    from app.api.v1 import health as health_mod
    from app.celery_app import celery_app

    calls: list[float] = []

    def _fake_ping(timeout=None):
        calls.append(timeout)
        return [{"celery@host": {"ok": "pong"}}]

    monkeypatch.setattr(celery_app.control, "ping", _fake_ping)
    monkeypatch.setattr(celery_app.conf, "task_always_eager", False)

    # 清空缓存，首次真探
    health_mod._worker_cache.update({"at": 0.0, "ok": False, "detail": "init"})
    status1, _ = health_mod._probe_worker(100.0)
    assert status1 == "up"
    assert len(calls) == 1  # 真探了一次

    # TTL 内：命中缓存，不再真探
    status2, _ = health_mod._probe_worker(100.0 + health_mod._WORKER_CACHE_TTL_SECONDS / 2)
    assert status2 == "up"
    assert len(calls) == 1  # 没再探

    # 超过 TTL：重新真探
    health_mod._probe_worker(100.0 + health_mod._WORKER_CACHE_TTL_SECONDS + 1)
    assert len(calls) == 2


def test_probe_worker_returns_down_on_broker_error(monkeypatch):
    """broker 不可用时返回 down 而不是抛异常（探针绝不能把 /health 打挂）。"""
    from app.api.v1 import health as health_mod
    from app.celery_app import celery_app

    health_mod._worker_cache.update({"at": 0.0, "ok": False, "detail": "init"})

    class _Boom:
        def ping(self, timeout=None):
            raise ConnectionError("broker down")

    monkeypatch.setattr(celery_app.control, "ping", _Boom().ping)
    monkeypatch.setattr(celery_app.conf, "task_always_eager", False)
    status, detail = health_mod._probe_worker(1e9)
    assert status == "down"
    assert "探测失败" in detail


def test_probe_worker_skips_when_eager(monkeypatch):
    """eager 模式直接 skipped，不去碰 broker。"""
    from app.api.v1 import health as health_mod
    from app.celery_app import celery_app

    health_mod._worker_cache.update({"at": 0.0, "ok": False, "detail": "init"})
    monkeypatch.setattr(celery_app.conf, "task_always_eager", True)
    status, detail = health_mod._probe_worker(1e9)
    assert status == "skipped"
    assert "eager" in detail
