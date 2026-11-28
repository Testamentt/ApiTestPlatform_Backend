# 本项目编码格式：UTF-8（无 BOM）。
"""核心模块覆盖率逐文件门禁（services + utils，含子包）。

why 需要逐文件判定：`coverage report --include=... --fail-under=80` 的 fail_under
判的是 **TOTAL**，不是每个文件。实测该集合 TOTAL 93%，于是 `dispatcher.py`（72%）
这类真正需要盯的文件混在均值里永远不红——门禁看起来在，实际不设防。

why 要单独成脚本而不是一行 shell：glob 语义容易被误读。`app/services/*.py` 只匹配
直接子文件，**不含** `app/services/executors/`（local / jenkins 两个执行器实现正是
最容易出事的地方）。这里按目录前缀递归收集，避免同一个坑再踩一次。

用法：
    python scripts/check_core_coverage.py            # 读 coverage json，逐文件判定
    python scripts/check_core_coverage.py --json reports/coverage.json --min 80
退出码：0 全部达标；1 有文件不达标（并逐条列出）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# 纳入门禁的模块前缀（相对仓库根）。why 用前缀而非 glob：
# 递归覆盖子包，新增 services/xxx/ 目录自动纳入，不会像 glob 那样静默漏掉。
CORE_PREFIXES = ("app/services/", "app/utils/")

DEFAULT_JSON = "reports/coverage.json"
DEFAULT_MIN = 80.0


def _norm(path: str) -> str:
    """统一路径分隔符。why：coverage json 在 Windows 上写 `app\\services\\x.py`，
    在 Linux 上写 `app/services/x.py`；比对前必须归一，否则门禁在本地与 CI 上行为不一致。"""
    return path.replace("\\", "/")


def collect_core_files(report: dict) -> list[tuple[float, str, int, int]]:
    """从 coverage json 取出核心模块的 (覆盖率, 路径, 语句数, 未覆盖行数)。"""
    rows: list[tuple[float, str, int, int]] = []
    for raw_path, entry in report.get("files", {}).items():
        path = _norm(raw_path)
        if not any(path.startswith(prefix) for prefix in CORE_PREFIXES):
            continue
        summary = entry.get("summary", {})
        rows.append(
            (
                float(summary.get("percent_covered", 0.0)),
                path,
                int(summary.get("num_statements", 0)),
                int(summary.get("missing_lines", 0)),
            )
        )
    rows.sort()
    return rows


def format_report(rows: list[tuple[float, str, int, int]], min_percent: float) -> tuple[str, bool]:
    """生成逐文件报告文本，并返回 (文本, 是否全部达标)。"""
    if not rows:
        return (
            "覆盖率报告里没有任何核心模块文件——coverage json 可能没生成或路径口径变了，"
            "这种「空集合通过」比不达标更危险，按失败处理。",
            False,
        )

    lines: list[str] = []
    failed: list[str] = []
    for percent, path, stmts, missing in rows:
        if percent < min_percent:
            failed.append(path)
            lines.append(f"  FAIL  {percent:6.2f}%  ({stmts} stmts, {missing} miss)  {path}")
        else:
            lines.append(f"  ok    {percent:6.2f}%  {path}")

    lines.append("")
    lines.append(
        f"核心模块 {len(rows)} 个文件，阈值 {min_percent:.0f}%，"
        f"{len(failed)} 个不达标（覆盖语句 {sum(r[2] for r in rows)} 行）"
    )
    if failed:
        lines.append("不达标文件：" + ", ".join(failed))
        lines.append(
            "why 逐文件而不是均值：均值会把低覆盖文件藏在达标文件里，"
            "而真正需要盯的往往是少数几个（如 dispatcher 的失败分支）。"
        )
    return "\n".join(lines), not failed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="核心模块覆盖率逐文件门禁")
    parser.add_argument(
        "--json",
        default=DEFAULT_JSON,
        help=f"coverage json 路径（默认 {DEFAULT_JSON}）",
    )
    parser.add_argument(
        "--min",
        type=float,
        default=DEFAULT_MIN,
        help=f"逐文件最低覆盖率（默认 {DEFAULT_MIN:.0f}）",
    )
    args = parser.parse_args(argv)

    report_path = Path(args.json)
    if not report_path.is_file():
        print(
            f"[check_core_coverage] 找不到覆盖率报告 {report_path}。"
            "请先用 `pytest --cov=app --cov-report=json:<该路径>` 生成。"
            "缺报告按失败处理——跳过校验等于没有门禁。",
            file=sys.stderr,
        )
        return 1

    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[check_core_coverage] 覆盖率报告解析失败: {exc}", file=sys.stderr)
        return 1

    rows = collect_core_files(report)
    text, ok = format_report(rows, args.min)
    print(text)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
