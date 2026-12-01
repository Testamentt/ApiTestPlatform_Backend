# 本项目编码格式：UTF-8（无 BOM）。
# 超时劫持。why：权威兜底——从 DB 读 mark_running 写入的 tasks.pid 杀整棵树；
# 僵尸任务迁移 failed（error_stage=timeout），禁止自动重试（重试仅人工）。
# 执行任务与生成任务都扫：Worker 强杀后 generation_tasks 卡 RUNNING 会污染 run_id；
# PENDING 孤儿同样回收——消息入队却无人领取会永久占用 run_id。
# 触发：Beat 周期调度（celery.beat_schedule）+ Worker 启动时各扫一次——只在启动扫意味着
# 「Worker 一直不重启」时僵尸任务永远不被回收，任务卡到下一次人工重启才恢复。
from __future__ import annotations

import logging
import os
from collections.abc import Iterable
from datetime import UTC, datetime

from sqlalchemy import update

from app.celery_app import celery_app
from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models.enums import GenerationStatus, TaskStatus
from app.models.generation_task import GenerationTask
from app.models.task import Task
from app.services.dispatcher import revoke_task
from app.utils.subprocess_util import kill_process_tree

# why 可选依赖：psutil 不在依赖清单里（不为一个存活校验新增运行时依赖），
# 装了就用它精确判进程创建时间，没装则 Linux 走 /proc、其它平台降级为「不可判定」。
try:  # pragma: no cover - 取决于环境是否安装
    import psutil as _psutil
except ImportError:  # pragma: no cover
    _psutil = None

# Linux 的时间戳精度：/proc/<pid>/stat 的 starttime 以 clock tick 计。
# why 用 os.sysconf 而不是硬编码 100：不同架构（含部分 ARM）每 tick 的取值不同。
try:
    _CLK_TCK = os.sysconf("SC_CLK_TCK")
except (AttributeError, ValueError, OSError):  # pragma: no cover - 非 POSIX 平台
    _CLK_TCK = 100

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def queue_order_key(task: Task) -> tuple[datetime, int]:
    """队列顺序键。why：SQLite 的 created_at 由 CURRENT_TIMESTAMP 生成，同秒创建的并行任务会撞值，
    单看 created_at 排不出稳定顺序；(created_at, id) 才是与自增主键一致的 FIFO 口径。"""
    return (task.created_at or datetime.min, task.id)


def pending_allowance_seconds(
    *,
    base_timeout: int,
    ahead_timeouts: Iterable[int],
) -> float:
    """某个 PENDING 任务允许排队的秒数（队列感知）。

    why：`pending_timeout` 是「没人领取」的判定，而不是「排队太久」的判定——solo 单 Worker 串行执行时
    排在第三位的 300s 任务正常也要等 600s 以上；用全局固定值会把它当成孤儿误杀成 failed(pending_timeout)，
    而这种 failed 需要人工重试，等于把正常的排队变成故障。

    口径：前面每个任务最坏占满它自己的 `timeout_seconds`，叠加在基础宽限之上——
    `base_timeout + Σ(前序任务超时)`。前面没任务时退化为全局值（孤儿判定语义不变）。
    """
    return float(base_timeout + sum(max(0, int(t or 0)) for t in ahead_timeouts))


def _kill_pid_if_alive(pid: int | None, started_at: datetime | None, task_id: int) -> None:
    """杀进程树前做「这个 pid 还属于我们那次执行吗」的存活校验。

    why 不能只凭库里的 pid 直接杀：pid 是 Worker 崩溃前写进库的，而 OS 会回收并复用 pid。
    到了扫描时刻，同一个数字可能已经属于任意无关进程——直接 kill_process_tree 会把
    那个进程连同整个进程组一起做掉（POSIX 的 killpg 尤其危险）。
    判据用「进程启动时间不早于任务开始时间」：真实子进程必然在 task.started_at 之后才起，
    被复用的 pid 通常属于更早的进程；拿不到启动时间（权限/平台差异）时保守放行——
    宁可漏杀交给状态扭转兜底，也不能误杀无关进程。
    """
    if not pid:
        return
    if started_at is not None:
        proc_start = _process_create_time(pid)
        if proc_start is not None and proc_start < started_at:
            logger.warning(
                "跳过杀树：pid %s 的进程启动于 %s，早于任务 %s 的开始时间 %s，"
                "判定为 pid 复用（无关进程，不杀）",
                pid,
                proc_start,
                task_id,
                started_at,
            )
            return
    kill_process_tree(pid)


def _process_create_time(pid: int) -> datetime | None:
    """取进程创建时间（UTC naive）；取不到返回 None。跨平台尽力而为。"""
    try:
        if _psutil is not None:
            return datetime.fromtimestamp(_psutil.Process(pid).create_time(), UTC).replace(
                tzinfo=None
            )
    except Exception:  # noqa: BLE001  # 进程已退出 / 无权限 → 交给下面的平台分支或放行
        return None
    # 无 psutil 时的 Linux 兜底：/proc/<pid>/stat 第 22 字段是开机后的启动时钟滴答
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
            fields = fh.read().rsplit(")", 1)[1].split()
        start_ticks = int(fields[19])  # 第 22 字段（前面已切掉 pid 与 comm）
        with open("/proc/stat", encoding="utf-8") as fh:
            btime = next(int(ln.split()[1]) for ln in fh if ln.startswith("btime"))
        return datetime.fromtimestamp(btime + start_ticks / _CLK_TCK, UTC).replace(tzinfo=None)
    except Exception:  # noqa: BLE001  # 非 Linux / 权限不足 → 视为不可判定
        return None


def _reclaim_stale(session, stale, pending, stale_gen, now: datetime) -> None:
    """把超时任务迁到 failed 终态——全部用条件更新，不用无条件赋值。

    why 条件更新：扫描器在「判定超时」与「写回终态」之间有一段时间窗（还要先杀进程树），
    期间 Worker 可能刚好把同一个任务写成 SUCCESS 并提交。无条件 `t.status = FAILED`
    会把那次成功覆盖掉——表现为「报告里全绿、任务列表却是红色 failed」，而且
    result_summary 仍是成功结果、status 却是 failed，后续 retry 会重跑一次。
    这与执行层 `_fail` / `_finish_success` 用的是同一套口径：
    影响行数 0 表示状态已被别人改过，跳过并留日志。
    """
    for task in stale:
        result = session.execute(
            update(Task)
            .where(Task.id == task.id, Task.status == TaskStatus.RUNNING.value)
            .values(
                status=TaskStatus.FAILED.value,
                error_stage="timeout",
                error_msg=f"running 超时，强杀于 {now}",
                finished_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount == 0:
            logger.info(
                "task %s 扫描期间已不是 running（可能刚成功/被取消），跳过超时回收", task.id
            )
    for task, allowance in pending:
        result = session.execute(
            update(Task)
            .where(Task.id == task.id, Task.status == TaskStatus.PENDING.value)
            .values(
                status=TaskStatus.FAILED.value,
                error_stage="pending_timeout",
                error_msg=(
                    f"排队超过 {allowance:.0f}s（含前序任务超时预算）未被 Worker 领取，"
                    f"回收于 {now}（可人工重试）"
                ),
                finished_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount == 0:
            logger.info("task %s 扫描期间已被领取（非 pending），跳过排队孤儿回收", task.id)
            continue
        # 消息仍在 broker：撤销避免 Worker 领取后空跑（best-effort，失败只告警）
        revoke_task(task.celery_task_id)
    for task in stale_gen:
        result = session.execute(
            update(GenerationTask)
            .where(
                GenerationTask.id == task.id,
                GenerationTask.status == GenerationStatus.RUNNING.value,
            )
            .values(
                status=GenerationStatus.FAILED.value,
                error_stage="timeout",
                error_msg=f"running 超时，强杀于 {now}",
                finished_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount == 0:
            logger.info("生成任务 %s 扫描期间已离开 running，跳过超时回收", task.id)


@celery_app.task(name="scan_stale_tasks")
def scan_stale_tasks() -> int:
    now = _utcnow()
    settings = get_settings()
    exec_threshold = settings.execution.pytest_timeout
    gen_threshold = settings.llm.task_timeout_seconds
    pending_threshold = settings.celery.pending_timeout
    stale: list[Task] = []
    stale_gen: list[GenerationTask] = []
    pending: list[tuple[Task, float]] = []
    with SessionLocal() as session:
        running = session.query(Task).filter(Task.status == TaskStatus.RUNNING.value).all()
        for task in running:
            if task.started_at is None:
                continue
            # why：任务级超时优先，缺省回退全局 pytest_timeout
            threshold = getattr(task, "timeout_seconds", None) or exec_threshold
            if (now - task.started_at).total_seconds() <= threshold:
                continue
            stale.append(task)
        # why：PENDING 孤儿回收——消息入队后无人领取（broker 丢消息/Worker 长期缺席/
        # 队列被清）会永久停在 pending，且 Lookup-Create 会把同输入永久复用成这个死任务。
        # 计时用 updated_at 而非 created_at：重试会把老行重置为 pending，用创建时间会立刻误杀。
        # 阈值按队列位置放宽（见 pending_allowance_seconds）：solo 串行下排队本身就是正常等待。
        pending_rows = session.query(Task).filter(Task.status == TaskStatus.PENDING.value).all()
        # 前面所有任务「最坏占满自身超时」的累计预算，按 FIFO 顺序逐个体累加
        ahead_budget = [getattr(t, "timeout_seconds", None) or exec_threshold for t in running]
        for task in sorted(pending_rows, key=queue_order_key):
            if task.updated_at is None:
                continue
            allowance = pending_allowance_seconds(
                base_timeout=pending_threshold, ahead_timeouts=ahead_budget
            )
            ahead_budget.append(getattr(task, "timeout_seconds", None) or exec_threshold)
            if (now - task.updated_at).total_seconds() <= allowance:
                continue
            pending.append((task, allowance))
        gen_running = (
            session.query(GenerationTask)
            .filter(GenerationTask.status == GenerationStatus.RUNNING.value)
            .all()
        )
        for task in gen_running:
            if task.started_at is None:
                continue
            if (now - task.started_at).total_seconds() <= gen_threshold:
                continue
            stale_gen.append(task)
        if stale or stale_gen or pending:
            session.expunge_all()  # 脱离 Session，供事务关闭后引用其已加载字段
    # 短事务分界：先关事务再杀进程树——禁止持 DB Session 期间调 subprocess
    for task in stale:
        # why 传 started_at 做存活校验：pid 是 Worker 崩溃前写进库的，而 pid 会被 OS 回收给
        # 任意进程。只凭库里的数字杀树，可能把「恰好同号的无关进程」连同整个进程组一起杀掉
        # （POSIX 的 killpg 尤其危险）。校验不通过时只告警不杀，交给后面的条件更新落终态。
        _kill_pid_if_alive(task.pid, task.started_at, task.id)
    if stale or stale_gen or pending:
        with SessionLocal() as session:
            _reclaim_stale(session, stale, pending, stale_gen, now)
            try:
                session.commit()
            except Exception:
                session.rollback()
                raise
    total = len(stale) + len(pending) + len(stale_gen)
    if total:
        logger.info(
            "scan_stale_tasks: 迁移 %s 个执行任务(running) + %s 个排队孤儿(pending) + %s 个生成任务为 failed",
            len(stale),
            len(pending),
            len(stale_gen),
        )
    return total
