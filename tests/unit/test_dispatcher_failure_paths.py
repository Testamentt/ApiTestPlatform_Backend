# 本项目编码格式：UTF-8（无 BOM）。
"""派发器失败路径测试：revoke 与 dispatch_or_fail 的兜底分支。

why 单独一个文件：dispatcher 此前只覆盖了「成功入队」路径，`revoke_task` 全部分支与
两处 commit 失败回滚都未被执行（实测 72%）。而这些恰恰是故障态才走的代码——
Celery/Redis 不可用时它们决定「任务是留 PENDING 孤儿还是落 FAILED 可重试」，
属于坏了没人立刻发现、出事时又必须在的地方。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from app.core.exceptions import AppError
from app.services.dispatcher import dispatch_or_fail, revoke_task

# ---------- revoke_task ----------


def test_revoke_task_without_id_is_noop():
    """没有 celery_task_id 时直接 False，不该去碰 broker（入队就失败的任务本就无消息可撤）。"""
    assert revoke_task(None) is False
    assert revoke_task("") is False


def test_revoke_task_success(monkeypatch):
    """正常撤销返回 True。"""
    import app.celery_app as celery_module

    called: dict = {}

    def fake_revoke(task_id):
        called["id"] = task_id

    monkeypatch.setattr(celery_module.celery_app.control, "revoke", fake_revoke)
    assert revoke_task("celery-abc") is True
    assert called["id"] == "celery-abc"


def test_revoke_task_swallows_broker_error_but_logs(monkeypatch, caplog):
    """broker 不可用时撤销失败不能反向拖垮「取消任务」这条业务链路，但必须留日志。

    why 必须留日志：这条路是 best-effort，静默吞掉会让「取消后消息仍被 Worker 领取」
    变成完全无迹可查的现象。
    """
    import logging

    import app.celery_app as celery_module

    def boom(task_id):
        raise ConnectionError("redis down")

    monkeypatch.setattr(celery_module.celery_app.control, "revoke", boom)
    with caplog.at_level(logging.WARNING):
        assert revoke_task("celery-abc") is False
    assert any(
        "revoke" in r.message.lower() or "revoke" in r.getMessage().lower() for r in caplog.records
    )


# ---------- dispatch_or_fail ----------


def _fake_task():
    return SimpleNamespace(
        id=7, status="pending", celery_task_id=None, error_stage=None, error_msg=None
    )


class _Status:
    FAILED = SimpleNamespace(value="failed")


class _FakeSession:
    """最小 Session 替身：只记录 commit/rollback 次数，并可注入 commit 失败。"""

    def __init__(self, fail_commit: bool = False) -> None:
        self.commits = 0
        self.rollbacks = 0
        self._fail_commit = fail_commit

    def commit(self):
        if self._fail_commit:
            raise RuntimeError("db gone")
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def test_dispatch_or_fail_marks_failed_when_enqueue_raises():
    """入队抛异常 → 落 FAILED(dispatch) 并抛 503，不留 PENDING 孤儿。"""
    task = _fake_task()
    session = _FakeSession()

    def boom(*args, **kwargs):
        raise ConnectionError("redis down")

    with pytest.raises(AppError) as exc:
        dispatch_or_fail(task, _Status, boom, session=session, label="执行", dispatch_kwargs=None)
    assert exc.value.code == "DISPATCH_FAILED"
    assert exc.value.status_code == 503
    assert task.status == "failed"
    assert task.error_stage == "dispatch"
    assert "执行任务入队失败" in task.error_msg
    assert session.commits == 1


def test_dispatch_or_fail_reraises_when_commit_of_failure_record_fails():
    """连「写 FAILED」都提交不了时必须把原始异常继续抛出（不能假装处理成功）。"""
    task = _fake_task()
    session = _FakeSession(fail_commit=True)

    def boom(*args, **kwargs):
        raise ConnectionError("redis down")

    with pytest.raises(RuntimeError):
        dispatch_or_fail(task, _Status, boom, session=session)
    assert session.rollbacks == 1


def test_dispatch_or_fail_records_celery_id_on_success():
    """入队成功时把 celery_task_id 落库——取消与僵尸回收都靠它做 revoke。"""
    task = _fake_task()
    session = _FakeSession()

    def ok(*args, **kwargs):
        return "celery-xyz"

    dispatch_or_fail(task, _Status, ok, session=session)
    assert task.celery_task_id == "celery-xyz"
    assert session.commits == 1


def test_dispatch_or_fail_skips_commit_when_no_task_id_returned():
    """入队返回 None（celery 未分配 id）时不写库——省一次无意义的 commit。"""
    task = _fake_task()
    session = _FakeSession()

    def returns_none(*args, **kwargs):
        return None

    dispatch_or_fail(task, _Status, returns_none, session=session)
    assert task.celery_task_id is None
    assert session.commits == 0


def test_dispatch_or_fail_reraises_when_commit_of_task_id_fails():
    """消息已入队但 id 落库失败：必须抛出让上层感知（预留补偿点），不能静默。"""
    task = _fake_task()
    session = _FakeSession(fail_commit=True)

    def ok(*args, **kwargs):
        return "celery-xyz"

    with pytest.raises(RuntimeError):
        dispatch_or_fail(task, _Status, ok, session=session)
    assert session.rollbacks == 1
