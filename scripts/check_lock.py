# 本项目编码格式：UTF-8（无 BOM）。
"""依赖锁漂移门禁：`pyproject.toml` 的声明与 `requirements.lock` 的锁定必须对得上。

## 为什么需要它

锁文件的价值在于「同一份代码在任何日期构建出同一套依赖」。但只要有人改了 pyproject 却忘了
重生成锁文件，锁就退化成一份**过期快照**：CI 按锁安装出来的环境与 pyproject 声明的区间不一致，
症状是「pyproject 里明明写了某个包，CI 里却 import 不到」——排查方向会被锁文件本身带偏。

本脚本不判断版本对不对（那是人升级时该拍的板），只判断**两边是不是同一套事实**：

## 为什么不检查「锁里有、pyproject 没声明」的包

那是传递依赖的正常形态（`starlette`、`kombu`、`billiard` 都不在 pyproject 里）。判断某个锁定条目
「该不该在」需要完整解析依赖图，而本门禁刻意不联网、不装包；把传递依赖一律报出来，结果就是
几十条每条都合理、只能整份忽略的报告——那种红灯比没有红灯更糟。真判断静态做不到，就不假装能判。

## 设计约束

- 纯标准库：门禁自身不引入依赖，否则「用依赖检查依赖」就先在地狱里了。
- 只认 `name==version` 行；`#` 注释、空行、`-e`/`-r` 等 pip 指令一律忽略——
  锁文件头部是给人读的维护说明，不该被解析。
- 不联网、不装包：门禁必须在无网络的 CI 里秒级跑完。
- 退出码语义与其它门禁脚本一致：0 通过 / 1 有失败 / 2 输入错误。

## 为什么锁文件必须全程 ASCII：见 L5

pip 用**区域设置编码**读 requirements 文件，不是 UTF-8。本仓库其余文本文件统一 UTF-8 无 BOM，
锁文件若照此写中文注释，在 cp936 的 Windows 控制台上 `pip install -r requirements.lock` 会
直接 UnicodeDecodeError 退出码 2——**一个装不上的锁文件比没有锁更糟**：CI 报的是解码崩溃，
没人会往「锁文件编码」上想。故该文件用英文注释，规则说明留在本脚本里（.py 按 UTF-8 读取）。

## 检查项

| 代号 | 检查内容 |
| :--- | :--- |
| L1 | pyproject 声明的每个包都在锁文件里（否则 CI 按锁安装会缺包） |
| L2 | 锁里每个版本都落在 pyproject 声明的区间内（否则锁装出来的是被禁用的版本） |
| L3 | 锁文件每一行都是精确固定（`name==version`），没有裸包名或开区间（否则同一个锁装出不同版本） |
| L4 | 锁文件无重复条目（同名多行时 pip 按出现顺序取用，结果不可靠） |
| L5 | 锁文件为纯 ASCII（否则 `pip install -r` 在非 UTF-8 区域设置下直接崩） |
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

# 只需比较「包名 + 版本」；extras 与 marker 在锁文件里不出现（那是解析期的事）。
# why 用宽松的正则而不是 import packaging：对齐 packaging 的规范化版本规则是解析器的工作，
# 门禁只要认得出 `name==version` 这一种形状即可。
PIN_RE = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\s*==\s*(?P<version>[^\s;#,]+)\s*$")

# 允许出现在锁文件里、但本门禁不解释的 pip 指令行。
PIP_DIRECTIVE_PREFIXES = (
    "-e ",
    "-r ",
    "--index-url",
    "--extra-index-url",
    "--find-links",
    "--hash",
)

# 归一化包名：`typing_extensions` 与 `typing-extensions` 是同一个包。
NORMALIZE_RE = re.compile(r"[-_.]+")


@dataclass(frozen=True)
class Problem:
    """一条失败明细。why 必须能定位到具体包，否则拿到报告也只能整份重生成。"""

    code: str
    message: str

    def render(self) -> str:
        """渲染成 `[代号] 说明`，与其它门禁脚本的输出风格保持一致。"""
        return f"    [{self.code}] {self.message}"


@dataclass
class RuleResult:
    """一项检查的结果。why 按代号聚合，才看得出是哪条约束破了。"""

    code: str
    title: str
    problems: list[Problem] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """零失败即通过。"""
        return not self.problems


def normalize(name: str) -> str:
    """包名规范化（PEP 503）：`PyYAML` / `pyyaml` 视为同一个包。"""
    return NORMALIZE_RE.sub("-", name).lower()


@dataclass(frozen=True)
class LockFile:
    """锁文件的解析结果。

    why 分三个字段而不是只返回 pins：L3 要报告「哪些行不是精确固定」，那需要保留原始行号；
    L4 要报告重复次数，需要计数。分开存比在检查时反推更直接。
    """

    pins: dict[str, str]  # 规范化名 → 原始 `Name==version`
    counts: dict[str, int]  # 规范化名 → 出现次数
    unpinned: list[tuple[int, str]]  # (行号, 原始行)：合法需求但未精确固定


def read_lock(path: Path) -> LockFile:
    """解析锁文件。why 解析与判定分开：L3/L4 的失败明细都要引用原始行号。"""
    pins: dict[str, str] = {}
    counts: dict[str, int] = {}
    unpinned: list[tuple[int, str]] = []
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(PIP_DIRECTIVE_PREFIXES):
            continue
        match = PIN_RE.match(line)
        if not match:
            unpinned.append((lineno, line))
            continue
        key = normalize(match.group("name"))
        counts[key] = counts.get(key, 0) + 1
        pins[key] = f"{match.group('name')}=={match.group('version')}"
    return LockFile(pins=pins, counts=counts, unpinned=unpinned)


def declared(pyproject: Path) -> dict[str, str]:
    """取出 pyproject 声明的全部依赖（含各 extra），返回 {规范化名: 原始声明串}。

    why 保留原始声明串：L2 的报告要写出实际区间，只留包名的话人得再翻一遍 pyproject。
    """
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    project = data.get("project", {})
    specs: list[str] = list(project.get("dependencies", []))
    for extra_specs in project.get("optional-dependencies", {}).values():
        specs.extend(extra_specs)
    out: dict[str, str] = {}
    for spec in specs:
        # 只取包名：`uvicorn[standard]>=0.30,<1.0` → `uvicorn`
        head = re.split(r"[\s<>=!~;\[(]", spec.strip(), maxsplit=1)[0]
        out.setdefault(normalize(head), spec.strip())
    return out


def bound_pairs(spec: str) -> list[tuple[str, str]]:
    """把 `>=0.115,<1.0` 拆成 [('>=', '0.115'), ('<', '1.0')]；无区间时返回空列表。"""
    body = spec.split(";")[0]  # 去掉环境 marker
    body = re.sub(r"^\s*[A-Za-z0-9][A-Za-z0-9._-]*\s*(\[[^\]]*\])?", "", body)
    pairs: list[tuple[str, str]] = []
    for token in body.split(","):
        token = token.strip()
        for op in (">=", "<=", "==", "!=", "~=", ">", "<"):
            if token.startswith(op):
                pairs.append((op, token[len(op) :].strip()))
                break
    return pairs


def version_key(version: str) -> tuple[int, ...]:
    """把版本号压成可比较的元组。

    why 不求完整 PEP 440：本项目锁的是 `X.Y.Z` 形状的发布版，逐段取数字即可；遇到
    `2.9.0.post0` 这类后缀，前导数字段仍然可比（预发布版的排序留给升级时人确认）。
    """
    parts: list[int] = []
    for chunk in version.split("."):
        digits = re.match(r"\d+", chunk)
        parts.append(int(digits.group(0)) if digits else 0)
    return tuple(parts)


def satisfies(version: str, spec: str) -> bool:
    """锁里的版本是否满足声明区间。"""
    actual = version_key(version)
    for op, bound in bound_pairs(spec):
        target = version_key(bound)
        if op == ">=" and not actual >= target:
            return False
        if op == ">" and not actual > target:
            return False
        if op == "<=" and not actual <= target:
            return False
        if op == "<" and not actual < target:
            return False
        if op == "==" and actual != target:
            return False
        if op == "!=" and actual == target:
            return False
    return True


def check(root: Path) -> list[RuleResult]:
    """执行 L1–L4 全部检查。why main 只负责编排与汇总。"""
    pyproject = root / "pyproject.toml"
    lock_path = root / "requirements.lock"
    for path, label in ((pyproject, "pyproject.toml"), (lock_path, "requirements.lock")):
        if not path.is_file():
            raise SystemExit(f"缺少 {label}：{path}")

    lock = read_lock(lock_path)
    specs = declared(pyproject)

    coverage = RuleResult("L1", "pyproject 声明的包都在锁文件里")
    in_range = RuleResult("L2", "锁里版本满足 pyproject 区间")
    precise = RuleResult("L3", "锁文件均为精确固定")
    unique = RuleResult("L4", "锁文件无重复条目")

    for key, spec in sorted(specs.items()):
        name = re.split(r"[\s<>=!~;\[(]", spec, maxsplit=1)[0]
        if key not in lock.pins:
            coverage.problems.append(
                Problem("L1", f"{name} 已声明但锁文件未锁定——CI 按锁安装会缺这个包：{spec}")
            )

    for key, pin in sorted(lock.pins.items()):
        spec = specs.get(key)
        if spec is None:
            continue  # 传递依赖：合理存在，见模块 docstring
        name, _, version = pin.partition("==")
        if not satisfies(version, spec):
            in_range.problems.append(Problem("L2", f"{name}=={version} 不在声明区间 {spec} 内"))

    for lineno, line in lock.unpinned:
        precise.problems.append(
            Problem(
                "L3",
                f"第 {lineno} 行未精确固定：{line!r}——裸包名或开区间会让同一份锁装出不同版本",
            )
        )

    for key, count in sorted(lock.counts.items()):
        if count > 1:
            name = lock.pins[key].partition("==")[0]
            unique.problems.append(
                Problem("L4", f"{name} 出现 {count} 次，pip 按出现顺序取用，结果不可靠")
            )

    return [coverage, in_range, precise, unique, ascii_only(lock_path)]


def ascii_only(lock_path: Path) -> RuleResult:
    """L5：锁文件必须能被 pip 在任意区域设置下读取。

    why 按字节判而不是 `str.isascii()`：要抓的正是「UTF-8 中文注释被写成字节」这件事，
    先解码再判会先撞上同一段 locale 逻辑；直接看原始字节才不受本进程区域设置影响。
    """
    result = RuleResult("L5", "锁文件为纯 ASCII（pip 按区域设置解码）")
    data = lock_path.read_bytes()
    if data.startswith(b"\xef\xbb\xbf"):
        result.problems.append(Problem("L5", "锁文件带 UTF-8 BOM，pip 会把它读成包名的一部分"))
    try:
        data.decode("ascii")
    except UnicodeDecodeError as exc:
        offending = data[: exc.start].count(b"\n") + 1
        char = data[exc.start : exc.start + 1]
        result.problems.append(
            Problem(
                "L5",
                f"第 {offending} 行出现非 ASCII 字节 {char!r}——"
                "pip 用区域设置编码读该文件，cp936 控制台下会 UnicodeDecodeError 直接退出",
            )
        )
    return result


def emit(rule: RuleResult) -> None:
    """打印单项结果与失败明细。why CI 日志要能一眼看出「哪条破、破在哪个包」。"""
    status = "FAIL" if rule.problems else "OK"
    print(f"[{status}] {rule.code} {rule.title}")
    for problem in rule.problems:
        print(problem.render())


def force_utf8_stdio() -> None:
    """把 stdout/stderr 切到 UTF-8，并对无法编码的字符降级替换。

    why：本门禁的输出全是中文，而失败明细会 `repr()` 原始行——锁文件被人存成别的编码、
    或某行带上了不可见字符时，repr 里就会出现 GBK 编不出的字符。Windows 控制台默认 cp936，
    `print` 会直接抛 UnicodeEncodeError：门禁在报错现场崩掉，比不报还糟。
    这里不靠调用方设 PYTHONIOENCODING，脚本自己兜住。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            # why 吞掉：极少数被重定向到不可重配的流时，宁可保持原样继续跑完检查。
            continue


def main(argv: list[str] | None = None) -> int:
    """门禁入口：打印报告与汇总，返回退出码（0 通过 / 1 有失败 / 2 输入错误）。"""
    parser = argparse.ArgumentParser(description="依赖锁漂移门禁（L1–L5）")
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="仓库根，默认脚本父目录的上一级（backend/）",
    )
    args = parser.parse_args(argv)
    force_utf8_stdio()
    root = args.root.expanduser().resolve()

    print("依赖锁漂移门禁：声明覆盖 / 版本区间 / 精确固定 / 重复条目 / 编码可读")
    print(f"  根目录：{root}")
    print()

    rules = check(root)
    for rule in rules:
        emit(rule)

    failed = [rule for rule in rules if not rule.ok]
    print()
    print("== 汇总 ==")
    detail = f"{len(rules) - len(failed)}/{len(rules)} 项通过"
    if failed:
        detail += "：" + "、".join(f"{rule.code}（{len(rule.problems)} 项）" for rule in failed)
    print(f"[{'FAIL' if failed else 'OK'}] {detail}")
    exit_code = 1 if failed else 0
    total = sum(len(rule.problems) for rule in failed)
    print(f"exit code = {exit_code}" + (f"（失败明细共 {total} 项）" if failed else ""))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
