# 本项目编码格式：UTF-8（无 BOM）。
# 评估集公共设施：key 守卫 + fixture 加载/文档切片 + 运行模式报告。
#
# 本目录的用例分两类，**只有一类需要 key**：
#   1. 离线契约用例（parser 产物 / 空文档 / fixture 完整性 / baseline 自检）——不调 LLM，永不 skip；
#   2. live 质量用例（真 LLM 生成后核对 expectations）——无 key 必须 skip。
# why 不整体 skip：全 skip 的绿色无法回答「这套评估集到底还在不在跑」。离线用例必须给出
# passed 数，才算证明了评估集本身没有空转（比 CI 里 grep "::" 的收集守卫更强）。
#
# ⚠️ pytest 8.4 坑：`python -m pytest -q` 会和 pyproject addopts 里的 `-q` 叠加成 `-qq`，
# 而 `-qq` 不再输出最后的 `N passed` 汇总行（exit code 仍正确）——很容易被误判成「没跑」。
# 需要看计数时用 `-o addopts= -q`，或只保留一个 `-q`。
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

import pytest

# tests/eval/conftest.py -> backend/
BACKEND = Path(__file__).resolve().parents[2]
EVAL_DIR = Path(__file__).resolve().parent
FIXTURES_DIR = EVAL_DIR / "fixtures"

# 任务要求 8~15 个。低于下限说明 fixture 被误删或新加的文件没被识别（防空转第一道）。
MIN_FIXTURES = 8
# task-6 要求必须覆盖的素材类型；每个 fixture 用 coverage 字段自报，未全覆盖即失败。
REQUIRED_COVERAGE = frozenset(
    {
        "positive_crud",
        "no_response_schema",
        "auth",
        "ref_nested",
        "enum",
        "required_fields",
        "empty_document",
    }
)
HTTP_METHODS = frozenset({"get", "post", "put", "patch", "delete", "head", "options"})
VALID_MODES = frozenset({"live", "parser", "failure"})


def _real_llm_key() -> str:
    """探测真实 LLM key。返回值只用于真伪判定，绝不打印 key 本身。

    why 与 tests/e2e/test_real_full_chain.py 同口径：显式 load_dotenv——单跑本目录时
    app 可能还没导入过；why 不做 `sk-` 前缀硬校验：key 形态由 provider 决定，
    前缀 gate 会把合法第三方 key 误判成「没配」。
    """
    from dotenv import load_dotenv

    load_dotenv(BACKEND / ".env", override=False)
    for name in ("DEEPSEEK_API_KEY", "COMMANDCODE_API_KEY", "OPENAI_API_KEY"):
        key = os.getenv(name, "").strip()
        if key and "your-" not in key:
            return key
    return ""


# 模块级求值一次：skipif 在收集期就要知道结果，避免每个用例重复读 .env
LLM_KEY = _real_llm_key()

needs_llm = pytest.mark.skipif(
    not LLM_KEY,
    reason="需要真实 LLM key（质量评估禁止 mock LLM；离线契约用例不受影响，仍会执行）",
)


def load_fixture_files() -> list[Path]:
    return sorted(FIXTURES_DIR.glob("*.json"))


def load_fixtures() -> list[dict]:
    """读取全部 fixture。返回顺序按文件名，保证 parametrize id 稳定可复现。"""
    fixtures: list[dict] = []
    for path in load_fixture_files():
        data = json.loads(path.read_text(encoding="utf-8"))
        data["_file"] = path.name
        fixtures.append(data)
    return fixtures


def live_fixtures() -> list[dict]:
    return [f for f in load_fixtures() if f["mode"] == "live"]


def offline_fixtures() -> list[dict]:
    """不需要 LLM key 的 fixture：parser 契约 + 失败路径。"""
    return [f for f in load_fixtures() if f["mode"] != "live"]


def build_document(fixture: dict) -> dict:
    """构造该 fixture 送进生成链路/解析器的文档。

    fixture 里的 document 有两种写法：
      - 内联对象：直接深拷贝（合成样例与失败样例用）；
      - {"file": ..., "operation_ids": [...]}：从真实示例文档切出指定 operation。

    why 切片必须带全量 components：parser 的 warnings 是 **document 级**的——漏掉任何一个
    $ref 目标都会让该文档所有 operation 挂 `op_has_warnings`，score_case 直接 −20，
    评估结果就被切片方式污染了。实测：只切 paths 的 createOrder 文档立刻产出
    「$ref 目标不存在」warning。带上 components 后 warnings 为 0。
    """
    spec = fixture["document"]
    if not isinstance(spec, dict) or "file" not in spec:
        return copy.deepcopy(spec)

    source = json.loads((BACKEND / spec["file"]).read_text(encoding="utf-8"))
    wanted = list(spec.get("operation_ids") or [])
    # all_operations：整篇保留（全量口径断言用，如「96 个 operation 的响应全无 schema」）
    take_all = bool(spec.get("all_operations"))
    doc: dict[str, Any] = {
        "openapi": source.get("openapi"),
        "info": copy.deepcopy(source.get("info") or {"title": "slice", "version": "1"}),
        "paths": {},
    }
    found: set[str] = set()
    for path, item in (source.get("paths") or {}).items():
        if not isinstance(item, dict):
            continue
        for method, op in item.items():
            if not isinstance(op, dict) or method.lower() not in HTTP_METHODS:
                continue
            op_id = op.get("operationId")
            if take_all or op_id in wanted:
                doc["paths"].setdefault(path, {})[method] = copy.deepcopy(op)
                found.add(op_id)
    missing = set(wanted) - found
    if not take_all and missing:
        raise AssertionError(f"{fixture['_file']}: 源文档中不存在 operation_ids {sorted(missing)}")
    # components 全量保留：schemas 供 $ref 解析，securitySchemes 供鉴权素材保真
    if source.get("components"):
        doc["components"] = copy.deepcopy(source["components"])
    if source.get("security"):
        doc["security"] = copy.deepcopy(source["security"])
    return doc


def pytest_report_header(config: pytest.Config) -> list[str]:
    """在报告头显式声明本次 eval 的运行模式与素材规模。

    why：无 key 时是一串 skip，只有报告头能把「设计如此」和「环境坏了」区分开；
    有 key 时也让人一眼看到 live 用例确实被收集到了（skip 数量可对账）。
    """
    fixtures = load_fixtures()
    live = sum(1 for f in fixtures if f["mode"] == "live")
    mode = "live（真实 LLM 已配置）" if LLM_KEY else "parser-only（无 key：仅 live 用例 skip）"
    return [
        f"eval 模式: {mode}",
        f"eval 素材: {len(fixtures)} 个 fixture（live={live} / 离线={len(fixtures) - live}）",
    ]
