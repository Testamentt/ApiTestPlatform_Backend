# 本项目编码格式：UTF-8（无 BOM）。
# 采纳率埋点测试：三列是否被正确写入，以及统计口径能不能真的分辨「采纳后改过」。
#
# why 这条链路必须成套测：`generated_fingerprint` 在生成侧写、在统计侧重算，两处如果各写一份
# 指纹算法，`edit_rate` 会恒等于 100%——不报错、不抛异常、测试也没红，只是数字难看。
# 唯一能抓出这种漂移的断言是「生成后立刻 confirm、一个字段都没改 → edit_rate == 0」。
from __future__ import annotations

from app.models.enums import CaseSource, CaseStatus
from app.models.generation_task import GenerationTask
from app.models.test_case import TestCase
from app.services.case_service import CaseService
from app.services.generation_service import run_generation
from scripts.gen_stats import collect
from sqlalchemy import select

from tests.fakes import FakeLlmClient

# 三个 operation，FakeLlmClient 每个各回 1 条 → 一次生成产出 3 条 draft
DOC = {
    "openapi": "3.0.3",
    "info": {"title": "t", "version": "1"},
    "paths": {
        "/users": {
            "get": {"operationId": "listUsers", "responses": {"200": {"description": "ok"}}},
            "post": {"operationId": "createUser", "responses": {"200": {"description": "ok"}}},
        },
        "/users/{id}": {
            "delete": {"operationId": "deleteUser", "responses": {"200": {"description": "ok"}}},
        },
    },
}


def _seed_task(session_factory, *, run_id: str = "run_stats", document=None) -> int:
    """建一条待执行的生成任务，返回 id。why 走真实 run_generation 而不是手搓 TestCase：
    要验的正是「生成链路有没有把三列写对」，手搓会把这一环绕过去。"""
    with session_factory() as s:
        task = GenerationTask(run_id=run_id, document=document or DOC, status="pending")
        s.add(task)
        s.commit()
        s.refresh(task)
        return task.id


def _generate(session_factory, **kwargs) -> int:
    """跑一次真实生成链路，返回 task_id。"""
    task_id = _seed_task(session_factory, **kwargs)
    run_generation(session_factory, task_id, llm=FakeLlmClient())
    return task_id


def _case_ids(session_factory) -> list[int]:
    with session_factory() as s:
        return [c.id for c in s.scalars(select(TestCase).where(TestCase.source == "ai"))]


def _confirm(session_factory, case_id: int, reviewer: str = "alice") -> None:
    with session_factory() as s:
        CaseService(s).confirm_case(case_id, reviewer)


def _add_manual_case(session_factory) -> int:
    with session_factory() as s:
        case = TestCase(
            name="手工",
            method="GET",
            path="/manual",
            operation_id="manualOp",
            source=CaseSource.MANUAL,
            status=CaseStatus.ACTIVE.value,
        )
        s.add(case)
        s.commit()
        s.refresh(case)
        return case.id


# ---------------------------------------------------------------- 三列写入


def test_generation_records_task_and_fingerprint(session_factory):
    """why：溯源与快照必须在生成那一刻落库——事后无法反推（用例内容会被人改掉）。"""
    task_id = _generate(session_factory)

    with session_factory() as s:
        cases = list(s.scalars(select(TestCase).where(TestCase.source == "ai")))
        assert len(cases) == 3
        assert all(c.generated_task_id == task_id for c in cases)
        # 指纹是 sha256 hex；三条用例内容不同 → 指纹必须各不相同（否则是常量或算错了字段）
        assert all(c.generated_fingerprint and len(c.generated_fingerprint) == 64 for c in cases)
        assert len({c.generated_fingerprint for c in cases}) == 3
        # 生成阶段不写确认时间
        assert all(c.confirmed_at is None for c in cases)


def test_confirm_records_utc_naive_timestamp(session_factory):
    """why：项目全部时间戳是 UTC naive（前端补 Z）。混进本地时区会让「生成到采纳耗时」差 8 小时，
    且这种错在界面上完全看不出来。"""
    _generate(session_factory)
    case_id = _case_ids(session_factory)[0]
    _confirm(session_factory, case_id)

    with session_factory() as s:
        case = s.get(TestCase, case_id)
        assert case.confirmed_at is not None
        assert case.confirmed_at.tzinfo is None  # naive
        # UTC 与本地时（东八区）差 8 小时，用「接近 now(UTC)」把本地时实现排除掉
        from datetime import UTC, datetime

        delta = abs((datetime.now(UTC).replace(tzinfo=None) - case.confirmed_at).total_seconds())
        assert delta < 60


# ---------------------------------------------------------------- edit_rate 口径


def test_immediate_confirm_without_edits_has_zero_edit_rate(session_factory):
    """核心回归：生成后立刻 confirm、一个字段都没改 → edit_rate 必须是 0。

    why 这是唯一能证明「生成侧与统计侧用的是同一份指纹算法」的断言。两份算法一旦漂移，
    哪怕差一个字段（比如一边含 assertions 一边不含），这条会立刻变成 100%。
    """
    _generate(session_factory)
    for case_id in _case_ids(session_factory):
        _confirm(session_factory, case_id)

    with session_factory() as s:
        stats = collect(s)

    assert stats.draft_total == 3
    assert stats.adopted == 3
    assert stats.adoption_rate == 1.0
    assert stats.edit_rate == 0.0  # ← 未改任何字段
    assert stats.fingerprint_missing == 0


def test_edited_before_confirm_has_full_edit_rate(session_factory):
    """采纳前改了 body → 这条算「编辑后采纳」。"""
    _generate(session_factory)
    case_id = _case_ids(session_factory)[0]

    with session_factory() as s:
        s.get(TestCase, case_id).body = {"changed": True}
        s.commit()
    _confirm(session_factory, case_id)

    with session_factory() as s:
        stats = collect(s)

    assert stats.adopted == 1
    assert stats.edit_rate == 1.0


def test_edit_rate_counts_mixed_cohort(session_factory):
    """一改一不改 → 1/2，验证分母不是「全部用例」也不是「被改过的用例」。"""
    _generate(session_factory)
    ids = _case_ids(session_factory)
    with session_factory() as s:
        s.get(TestCase, ids[0]).body = {"changed": True}
        s.commit()
    _confirm(session_factory, ids[0])
    _confirm(session_factory, ids[1])

    with session_factory() as s:
        stats = collect(s)

    assert stats.adopted == 2
    assert stats.edit_rate == 0.5


# ---------------------------------------------------------------- 口径边界


def test_manual_cases_are_excluded(session_factory):
    """why：手工用例没有生成快照，混进来会把 edit_rate 稀释成假象、把采纳率分母撑大。"""
    _generate(session_factory)
    _confirm(session_factory, _case_ids(session_factory)[0])
    _add_manual_case(session_factory)

    with session_factory() as s:
        stats = collect(s)

    assert stats.draft_total == 3  # 手工那 1 条不算
    assert stats.adopted == 1


def test_task_scope_filters_cases(session_factory):
    """--task 只看那次任务产出的用例。

    why 第二次生成必须换一份文档：同一份文档再生成一次会命中跨次去重（同接口同请求同期望），
    产出 0 条新草稿——那样测的就不是「按任务筛」而是「去重有没有生效」。
    """
    other_doc = {
        "openapi": "3.0.3",
        "info": {"title": "t", "version": "2"},
        "paths": {
            "/orders": {
                "get": {"operationId": "listOrders", "responses": {"200": {"description": "ok"}}},
            },
        },
    }
    first = _generate(session_factory, run_id="run-a")
    _generate(session_factory, run_id="run-b", document=other_doc)

    with session_factory() as s:
        scoped = collect(s, task_id=first)
        full = collect(s)

    assert scoped.draft_total == 3
    assert full.draft_total == 4  # 3 + 1（另一份文档的 1 个 operation）


def test_adopted_without_fingerprint_is_reported_not_counted(session_factory):
    """历史行没有生成快照 → 无法判定改没改。

    why 单独上报而不是当「没改」：默认算未编辑会系统性压低 edit_rate，且压低幅度随历史数据量
    变化——同一套 prompt 在两份库上跑出不同数字，比数字高低本身更难解释。
    """
    _generate(session_factory)
    case_id = _case_ids(session_factory)[0]
    _confirm(session_factory, case_id)
    with session_factory() as s:
        s.get(TestCase, case_id).generated_fingerprint = None
        s.commit()

    with session_factory() as s:
        stats = collect(s)

    assert stats.adopted == 1
    assert stats.fingerprint_missing == 1
    assert stats.edit_rate == 0.0  # 无样本 → 0，而不是 100


def test_trivial_trust_score_average(session_factory):
    """avg_trust_score 是全范围均值。why 它不随采纳行为变化——它是生成质量信号。"""
    _generate(session_factory)
    with session_factory() as s:
        stats = collect(s)
    assert 0 < stats.avg_trust_score <= 100


def test_empty_scope_does_not_divide_by_zero(session_factory):
    """空库/该任务零产出时必须返回 0 而不是抛 ZeroDivisionError（脚本要能随时跑）。"""
    with session_factory() as s:
        stats = collect(s)
    assert (stats.draft_total, stats.adopted) == (0, 0)
    assert stats.adoption_rate == 0.0
    assert stats.edit_rate == 0.0
    assert stats.avg_trust_score == 0.0


def test_empty_scope_renders_not_applicable(session_factory):
    """why 分母为 0 必须印 N/A 而不是 0%：`0%` 读起来是「一条都没采纳」（有草稿没人要），
    而「库里还没有 AI 用例」是另一件事——印成同一个数字会让「埋点没生效」伪装成「效果极差」。
    """
    with session_factory() as s:
        text = collect(s).render()
    assert "adoption_rate: N/A" in text
    assert "edit_rate: N/A" in text
    # avg_trust_score 同理：0.0 会被读成「质量极差」，实际是「没有样本」
    assert "avg_trust_score: N/A" in text
    assert "0.00%" not in text


# ---------------------------------------------------------------- reject_top


def _seed_rejects(session_factory, reasons: list[str], run_id: str = "run-rej") -> int:
    with session_factory() as s:
        task = GenerationTask(
            run_id=run_id,
            document=DOC,
            status="success",
            result_summary={
                "rejected": len(reasons),
                "rejected_detail": [{"operation_id": "op", "reason": r} for r in reasons],
            },
        )
        s.add(task)
        s.commit()
        s.refresh(task)
        return task.id


def test_reject_top_groups_by_reason_category(session_factory):
    """why 按冒号前的类别聚合：原始 reason 尾部带具体字段与接口名，直接分组只会得到一堆单例。"""
    _seed_rejects(
        session_factory,
        [
            "校验失败: cases 字段缺失",
            "校验失败: name 超长",
            "语义校验未通过: method 不匹配",
            "LLM 失败: timeout",
        ],
    )
    with session_factory() as s:
        stats = collect(s)

    assert stats.reject_top[0] == ("校验失败", 2)
    assert dict(stats.reject_top) == {
        "校验失败": 2,
        "语义校验未通过": 1,
        "LLM 失败": 1,
    }


def test_reject_top_scoped_to_task(session_factory):
    first = _seed_rejects(session_factory, ["校验失败: x"], run_id="run-rej-a")
    _seed_rejects(session_factory, ["语义校验未通过: y", "语义校验未通过: z"], run_id="run-rej-b")

    with session_factory() as s:
        assert dict(collect(s, task_id=first).reject_top) == {"校验失败": 1}
        assert dict(collect(s).reject_top) == {"语义校验未通过": 2, "校验失败": 1}


def test_reject_top_empty_when_no_rejections(session_factory):
    """全成功时不能凭空造出类别（空列表而不是 [('', 0)]）。"""
    _generate(session_factory)
    with session_factory() as s:
        assert collect(s).reject_top == []
