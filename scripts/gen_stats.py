# 本项目编码格式：UTF-8（无 BOM）。
"""AI 生成采纳率统计：回答「生成的草稿有多少被人采纳、采纳前改了多少」。

## 为什么需要它

链路里此前只记「生成了多少条、校验拒了多少条」（`generation_tasks.result_summary`），
从不记「人怎么处置这些草稿」。缺了这一段，prompt 改动的效果只能靠主观感觉：
生成数变多不代表更有用——可能只是灌了更多没人采纳的噪音。

## 指标口径

| 指标 | 口径 |
| :--- | :--- |
| `draft_total` | 范围内的 AI 生成用例数（`source='ai'`），即采纳率的分母 |
| `adopted` | 其中被 confirm 过的数量（`confirmed_at` 非空） |
| `adoption_rate` | `adopted / draft_total` |
| `edit_rate` | 已采纳用例中，**当前内容与生成时快照不同**的比例 |
| `avg_trust_score` | 范围内 `trust_score` 均值（生成质量信号，不随采纳行为变化） |
| `reject_top` | 生成期被拒的原因分布（Top 5），来自 `result_summary.rejected_detail` |

`edit_rate` 靠 `test_cases.generated_fingerprint`（生成那一刻的内容指纹）与当前行重算的指纹
比对得出。两处必须共用 `app.services.generation_service.case_fingerprint`：两份算法一旦漂移，
`edit_rate` 会恒等于 100%，而这个 bug 不报错、不红测试，只是数字难看。

## 已知边界（口径解释不了的部分，如实说明而不是假装精确）

- **改在 confirm 前还是后分不清**：只有「生成时快照」与「当前内容」两个点，中间没有留痕。
  确认后被改动会因语义闸降级回 draft，但仍计入 `adopted` 与 `edit_rate`。
- **历史数据无法归因**：`generated_task_id` / `generated_fingerprint` 是本列引入后才有值，
  更早的 AI 用例两者皆空——`--task` 筛不到它们，`edit_rate` 也无从判定（单独计数上报，
  不混进分母）。
- **拒绝原因按前缀归类**：原始 `reason` 带具体字段与接口名，直接分组会得到一堆单例；
  取冒号前的类别（`校验失败` / `语义校验未通过` / `LLM 失败` / `敏感扫描拦截`）才有 Top 意义。

用法（在 backend/ 目录下）：

    python scripts/gen_stats.py              # 全量
    python scripts/gen_stats.py --task 12    # 只看某次生成任务
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models.enums import CaseSource  # noqa: E402
from app.models.generation_task import GenerationTask  # noqa: E402
from app.models.test_case import TestCase  # noqa: E402
from app.services.generation_service import case_fingerprint  # noqa: E402
from sqlalchemy import select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

# Top 原因的展示条数。why 5：再多就不是「主要失分点」而是日志了
REJECT_TOP_N = 5

# 原因归类的前缀最大长度：超过它说明这条 reason 没有稳定的类别前缀，退回截断展示
_REASON_PREFIX_MAX = 24


@dataclass(frozen=True)
class GenStats:
    """一次统计的结果。why 用 dataclass 而不是 dict：字段名即口径，调用方不必猜键名。"""

    draft_total: int
    adopted: int
    adoption_rate: float
    edit_rate: float
    avg_trust_score: float
    reject_top: list[tuple[str, int]]
    # 无法判定是否被编辑的已采纳用例数（历史行缺指纹）。单独上报而不是默认算「没改」
    fingerprint_missing: int

    def render(self) -> str:
        """渲染成多行报告。why 分开显示原始数与比例：只有百分比时看不出样本量（1/1 也是 100%）。"""
        # why 分母为 0 时打印 N/A 而不是 0%：`adoption_rate: 0%` 读起来是「一条都没采纳」
        # （有草稿、没人要），而「库里还没有 AI 用例」是另一件事——把两者印成同一个数字，
        # 会让「埋点没生效」看起来像「效果极差」。
        adoption = (
            f"{self.adoption_rate:.2%}" if self.draft_total else "N/A（范围内无 AI 生成用例）"
        )
        # why 均值同样要区分：`avg_trust_score: 0.0` 会被读成「生成质量极差」，
        # 而实际是「没有样本」——同一个数字代表两件相反的事，必须显式分开
        trust = f"{self.avg_trust_score:.1f}" if self.draft_total else "N/A（无样本）"
        if self.fingerprint_missing:
            # 全部已采纳用例都缺快照 → 样本为 0，同样不可算比例
            judgeable = self.adopted - self.fingerprint_missing
            edit = f"{self.edit_rate:.2%}" if judgeable else "N/A（无生成快照可比对）"
        else:
            edit = f"{self.edit_rate:.2%}" if self.adopted else "N/A（范围内无已采纳用例）"
        lines = [
            f"draft_total: {self.draft_total}",
            f"adopted: {self.adopted}",
            f"adoption_rate: {adoption}",
            f"edit_rate: {edit}",
            f"avg_trust_score: {trust}",
        ]
        if self.fingerprint_missing:
            lines.append(
                f"fingerprint_missing: {self.fingerprint_missing}"
                "（历史用例缺生成快照，未计入 edit_rate 分母）"
            )
        if self.reject_top:
            lines.append("reject_top:")
            lines.extend(f"  {reason}: {count}" for reason, count in self.reject_top)
        else:
            lines.append("reject_top: （范围内无拒绝记录）")
        return "\n".join(lines)


def _reason_category(reason: str) -> str:
    """把一条拒绝原因压成类别前缀，供聚合。

    why 取冒号前：`校验失败: ...` / `语义校验未通过: ...` 这类 reason 的尾部带具体字段与
    接口名（几乎每条都不同），直接分组只会得到一堆计数为 1 的条目，看不出主要失分点。
    """
    head = reason.split(":", 1)[0].split("：", 1)[0].strip()
    if head and len(head) <= _REASON_PREFIX_MAX:
        return head
    return reason[:_REASON_PREFIX_MAX] or "（空原因）"


def _reject_reasons(session: Session, task_id: int | None) -> list[str]:
    """收集范围内生成任务的拒绝原因。why 不查 generation_logs：那里是逐次调用明细，
    而 rejected_detail 是任务级汇总口径，与「哪类问题最常拦下生成」更贴近。"""
    stmt = select(GenerationTask)
    if task_id is not None:
        stmt = stmt.where(GenerationTask.id == task_id)
    reasons: list[str] = []
    for task in session.scalars(stmt):
        for item in (task.result_summary or {}).get("rejected_detail") or []:
            reason = str(item.get("reason") or "").strip()
            if reason:
                reasons.append(reason)
    return reasons


def collect(session: Session, task_id: int | None = None) -> GenStats:
    """统计 AI 生成用例的采纳情况。

    why 只统计 `source='ai'`：手工/swagger 用例没有生成快照，混进来会把 `edit_rate` 变成
    「全部未编辑」的假象，也会把采纳率的分母稀释掉。
    """
    stmt = select(TestCase).where(TestCase.source == CaseSource.AI.value)
    if task_id is not None:
        stmt = stmt.where(TestCase.generated_task_id == task_id)
    cases = list(session.scalars(stmt))

    draft_total = len(cases)
    adopted_cases = [c for c in cases if c.confirmed_at is not None]
    adopted = len(adopted_cases)

    # why 分母只算「有生成快照」的已采纳用例：没有快照就无法判定改没改，
    # 把它们默认算成「未编辑」会把 edit_rate 系统性压低，且随历史数据量变化而漂移。
    judgeable = [c for c in adopted_cases if c.generated_fingerprint]
    edited = sum(1 for c in judgeable if case_fingerprint(c) != c.generated_fingerprint)

    trust_scores = [c.trust_score for c in cases if c.trust_score is not None]
    reasons = Counter(_reason_category(r) for r in _reject_reasons(session, task_id))

    return GenStats(
        draft_total=draft_total,
        adopted=adopted,
        adoption_rate=adopted / draft_total if draft_total else 0.0,
        edit_rate=edited / len(judgeable) if judgeable else 0.0,
        avg_trust_score=sum(trust_scores) / len(trust_scores) if trust_scores else 0.0,
        reject_top=reasons.most_common(REJECT_TOP_N),
        fingerprint_missing=len(adopted_cases) - len(judgeable),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="统计 AI 生成用例的采纳率与编辑率")
    parser.add_argument("--task", type=int, help="只看某次生成任务（id）；缺省为全量")
    args = parser.parse_args(argv)

    # 延迟导入：只有真正读库时才需要引擎，被单测 import 时不建立任何连接
    from app.core.database import SessionLocal

    scope = f"生成任务 #{args.task}" if args.task is not None else "全量"
    with SessionLocal() as session:
        stats = collect(session, task_id=args.task)

    print(f"AI 生成采纳率统计（范围：{scope}）")
    print()
    print(stats.render())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
