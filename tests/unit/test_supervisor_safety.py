# 本项目编码格式：UTF-8（无 BOM）。
"""僵尸回收的两个安全/正确性回归：条件更新与 pid 复用校验。

why 单独成文件：`test_supervisor.py` 覆盖的是「超时会被回收」这条主路径，
而下面两条守的是**回收动作本身不能造成新故障**——
① 无条件写回会把扫描期间刚成功的任务覆盖成 failed（报告全绿、列表却是红）；
② 只凭库里的 pid 杀树，可能误杀 pid 被 OS 复用后占号位的无关进程。
两者都属「平时看不出、出事时才暴露」的类型，必须由测试钉住。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.models.enums import TaskStatus
from app.models.task import Task
from app.tasks.supervisor import (
    _kill_pid_if_alive,
    _process_create_time,
    scan_stale_tasks,
)

# ---------- 条件更新：不覆盖扫描期间已成功的任务 ----------


def test_scan_does_not_overwrite_task_finished_during_scan(session_factory, monkeypatch):
    """扫描判定超时后、写回终态前，Worker 把任务写成 success —— 必须保留 success。

    why 用 session 事件注入竞态：真实的时间窗是「查完 running 列表 → 杀进程树 → 写回终态」，
    期间 Worker 可能提交成功。这里在 UPDATE 语句执行前插入一次成功的提交，
    精确复现那个窗口——若回收是无条件赋值，成功就会被覆盖成 failed。
    """
    with session_factory() as s:
        task = Task(
            run_id="run_race",
            case_ids=[1],
            status=TaskStatus.RUNNING.value,
            started_at=datetime(2020, 1, 1),
            pid=None,
        )
        s.add(task)
        s.commit()
        task_id = task.id

    # 快照出待回收对象（模拟扫描器在事务外持有脱离 Session 的实例）
    with session_factory() as s:
        stale_task = s.get(Task, task_id)
        s.expunge(stale_task)

    # 竞态：在回收写回之前，让 Worker 把它写成 success
    with session_factory() as s:
        s.execute(
            __import__("sqlalchemy")
            .update(Task)
            .where(Task.id == task_id)
            .values(status=TaskStatus.SUCCESS.value, error_stage=None)
        )
        s.commit()

    from app.tasks.supervisor import _reclaim_stale

    now = datetime.now(UTC).replace(tzinfo=None)
    with session_factory() as s:
        _reclaim_stale(s, [stale_task], [], [], now)
        s.commit()

    with session_factory() as s:
        task = s.get(Task, task_id)
        # 关键断言：状态仍是 Worker 写的 success，未被扫描器覆盖成 failed
        assert task.status == TaskStatus.SUCCESS.value
        assert task.error_stage is None


def test_scan_reclaims_when_still_running(session_factory, monkeypatch):
    """反向守卫：任务确实还在 running 时必须被回收（别把条件更新修成永不生效）。"""
    from app.tasks.supervisor import _reclaim_stale

    with session_factory() as s:
        task = Task(
            run_id="run_plain",
            case_ids=[1],
            status=TaskStatus.RUNNING.value,
            started_at=datetime(2020, 1, 1),
            pid=None,
        )
        s.add(task)
        s.commit()
        task_id = task.id

    now = datetime.now(UTC).replace(tzinfo=None)
    with session_factory() as s:
        task = s.get(Task, task_id)
        _reclaim_stale(s, [task], [], [], now)
        s.commit()

    with session_factory() as s:
        task = s.get(Task, task_id)
        assert task.status == TaskStatus.FAILED.value
        assert task.error_stage == "timeout"


def test_stale_scan_end_to_end_still_works(session_factory, monkeypatch):
    """整条 scan_stale_tasks 仍能把真超时任务收掉（改动未破坏主路径）。"""
    with session_factory() as s:
        task = Task(
            run_id="run_e2e",
            case_ids=[1],
            status=TaskStatus.RUNNING.value,
            started_at=datetime(2020, 1, 1),
            pid=None,
        )
        s.add(task)
        s.commit()

    monkeypatch.setattr("app.tasks.supervisor.SessionLocal", session_factory)
    count = scan_stale_tasks.delay().get()
    assert count == 1


# ---------- pid 复用校验：不误杀无关进程 ----------


def test_kill_pid_if_alive_skips_reused_pid(monkeypatch):
    """进程启动时间早于任务开始时间 → 判定为 pid 复用，不杀。"""
    killed: list[int] = []
    monkeypatch.setattr("app.tasks.supervisor.kill_process_tree", lambda pid: killed.append(pid))
    # 进程启动于 2019 年，任务 2020 年才开始 → 同号但显然不是同一次执行
    monkeypatch.setattr(
        "app.tasks.supervisor._process_create_time",
        lambda pid: datetime(2019, 1, 1),
    )
    _kill_pid_if_alive(4321, datetime(2020, 1, 1), task_id=1)
    assert killed == []  # 未误杀


def test_kill_pid_if_alive_kills_when_start_is_after_task(session_factory, monkeypatch):
    """进程启动时间晚于任务开始时间 → 是我们起的子进程，正常杀。"""
    started = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=5)
    killed: list[int] = []
    monkeypatch.setattr("app.tasks.supervisor.kill_process_tree", lambda pid: killed.append(pid))
    monkeypatch.setattr(
        "app.tasks.supervisor._process_create_time",
        lambda pid: started + timedelta(seconds=1),
    )
    _kill_pid_if_alive(4321, started, task_id=1)
    assert killed == [4321]


def test_kill_pid_if_alive_allows_when_create_time_unknown(monkeypatch):
    """拿不到进程启动时间时保守放行（宁可漏杀交给状态扭转兜底，不误杀）。"""
    killed: list[int] = []
    monkeypatch.setattr("app.tasks.supervisor.kill_process_tree", lambda pid: killed.append(pid))
    monkeypatch.setattr("app.tasks.supervisor._process_create_time", lambda pid: None)
    _kill_pid_if_alive(4321, datetime(2020, 1, 1), task_id=1)
    assert killed == [4321]


def test_kill_pid_if_alive_ignores_missing_pid(monkeypatch):
    """无 pid（如 Jenkins 执行器不落本地 pid）时跳过，不做任何事。"""
    killed: list[int] = []
    monkeypatch.setattr("app.tasks.supervisor.kill_process_tree", lambda pid: killed.append(pid))
    _kill_pid_if_alive(None, datetime(2020, 1, 1), task_id=1)
    _kill_pid_if_alive(0, datetime(2020, 1, 1), task_id=1)
    assert killed == []


def test_process_create_time_returns_none_for_missing_pid():
    """不存在的 pid 必须返回 None 而不是抛异常（扫描器不能被单个坏 pid 打挂）。"""
    assert _process_create_time(999_999_999) is None
