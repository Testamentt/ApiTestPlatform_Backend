# 本项目编码格式：UTF-8（无 BOM）。
# case_generator 单元测试：渲染合法 Python + 断言状态码 + 注入防护 + 鉴权模式渲染 + 断言引擎。
from __future__ import annotations

import ast
import sys
import types
from types import SimpleNamespace

import pytest
from app.models.enums import CaseType
from app.models.test_case import TestCase
from app.utils.case_generator import render_conftest, render_test_file


def _settings_with(**execution_overrides):
    from app.core.config import Settings

    s = Settings()
    return s.model_copy(update={"execution": s.execution.model_copy(update=execution_overrides)})


def test_renders_valid_python():
    case = TestCase(
        id=1,
        name="get users",
        method="GET",
        path="/get",
        operation_id="booking_tickets",
        expected_status=200,
        status="active",
    )
    src = render_test_file(case)
    compile(src, "<test>", "exec")  # 语法必须合法
    assert f"def test_{case.id}" in src
    assert "assert r.status_code == 200" in src


def test_body_injected():
    case = TestCase(
        id=2,
        name="post",
        method="POST",
        path="/post",
        operation_id="x",
        body={"a": 1},
        expected_status=201,
        status="active",
    )
    src = render_test_file(case)
    assert "{'a': 1}" in src


def _top_level_structure(src: str) -> tuple[int, list[str]]:
    """返回模块级节点数与节点类型列表——注入防护的权威断言。"""
    tree = ast.parse(src)
    return len(tree.body), [type(n).__name__ for n in tree.body]


def test_name_injection_escaped():
    # 恶意 name：若进入 docstring/代码区可闭合字符串注入任意 Python 代码（pytest 收集即执行，RCE）。
    # 修复后 name 只出现在文件头注释（repr 转义 + 注释不解析转义序列），注入必然失效。
    malicious = 'x"""\nimport os\nos.system("echo PWNED")\n# '
    case = TestCase(
        id=9,
        name=malicious,
        method="GET",
        path="/get",
        operation_id="booking_tickets",
        expected_status=200,
        status="active",
    )
    src = render_test_file(case)
    tree = ast.parse(src)  # 语法必须合法（旧实现此步即 SyntaxError）
    count, node_types = _top_level_structure(src)
    # 模块级应只有 import os + import httpx + def test_9；注入的 import os / os.system 调用不得成为节点
    assert count == 3, f"注入代码成为模块级节点: {node_types}"
    assert node_types == ["Import", "Import", "FunctionDef"]
    # AST 中不存在对 os.system 的调用
    system_calls = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "system"
    ]
    assert not system_calls, "注入的 os.system 调用出现在可执行代码中"
    # 首行是注释（保留可读性），且注入内容只存在于注释行内
    first_line = src.splitlines()[0]
    assert first_line.startswith("# case 9:")


def test_auth_mode_renders_token_fixture_and_header(monkeypatch):
    # why：被测系统需登录态（票多星 bookingAPI：Authorization: Bearer <token>）——
    # 签名注入 fixture + headers 注入「前缀 + token」，前缀来自 config 而非写死在渲染层
    monkeypatch.setattr(
        "app.utils.case_generator.get_settings",
        lambda: _settings_with(
            auth_enabled=True,
            auth_token_header="Authorization",
            auth_token_prefix="Bearer ",
        ),
    )
    case = TestCase(
        id=3,
        name="auth get",
        method="GET",
        path="/tickets",
        operation_id="booking_tickets",
        expected_status=200,
        status="active",
    )
    src = render_test_file(case)
    compile(src, "<test>", "exec")  # 语法必须合法
    assert f"def test_{case.id}(token):" in src
    assert "headers={'Authorization': 'Bearer ' + token}" in src


def test_auth_mode_legacy_custom_header_without_prefix(monkeypatch):
    # why：旧式被测系统（如 jshERP）用自定义头且 token 裸传——auth_token_prefix 置空即回到历史行为
    monkeypatch.setattr(
        "app.utils.case_generator.get_settings",
        lambda: _settings_with(
            auth_enabled=True,
            auth_token_header="X-Access-Token",
            auth_token_prefix="",
        ),
    )
    case = TestCase(
        id=4,
        name="legacy auth get",
        method="GET",
        path="/depot/list",
        operation_id="depot_list",
        expected_status=200,
        status="active",
    )
    src = render_test_file(case)
    compile(src, "<test>", "exec")
    assert "headers={'X-Access-Token': token}" in src


def test_render_conftest_valid_and_no_secret_leak(monkeypatch):
    # why：凭证只经环境变量在 pytest 运行时读取——生成文件里绝不能出现密码明文
    monkeypatch.setenv("BOOKING_TEST_PASSWORD", "super-secret-123")
    monkeypatch.setattr(
        "app.utils.case_generator.get_settings",
        lambda: _settings_with(
            auth_enabled=True,
            base_url="http://127.0.0.1:8088/api",
            auth_login_path="/admin/login",
            auth_login_body={"username": "{username}", "password": "{password}"},
            auth_username_env="BOOKING_TEST_USERNAME",
            auth_password_env="BOOKING_TEST_PASSWORD",
            auth_password_encoding="plain",
        ),
    )
    src = render_conftest()
    compile(src, "<conftest>", "exec")
    assert 'scope="session"' in src
    assert "'/admin/login'" in src
    assert "'plain'" in src
    assert "super-secret-123" not in src
    assert "BOOKING_TEST_PASSWORD" in src  # 凭证经 env 名引用


# ---------- case_type 三态渲染 ----------

# why 这组测试的存在理由：渲染层曾经对整批用例注入同一个有效 token，
# 「期望 401」与「期望 200」的用例渲染出逐字节相同的请求——反向用例结构上不可证伪
# （要么必红，要么恒真）。三态分支即修复，因此断言必须钉住「渲染出的字节确实不同」。


def _case_of_type(case_id: int, case_type, monkeypatch, **overrides) -> TestCase:
    """构造指定 case_type 的用例；默认开启鉴权（三态差异只在鉴权场景下才有意义）。"""
    cfg = {
        "auth_enabled": True,
        "auth_token_header": "Authorization",
        "auth_token_prefix": "Bearer ",
    }
    cfg.update(overrides)  # 调用方可覆盖头名/前缀，不必重复传已默认的键
    monkeypatch.setattr("app.utils.case_generator.get_settings", lambda: _settings_with(**cfg))
    case = TestCase(
        id=case_id,
        name="typed case",
        method="GET",
        path="/tickets",
        operation_id="booking_tickets",
        expected_status=200,
        status="active",
    )
    case.case_type = case_type
    return case


def test_anonymous_renders_no_auth_header_and_no_fixture(monkeypatch):
    """无 token 用例：既不能带头，也不能声明 token fixture。

    why 后半句才是关键：若签名沿用 (token)，pytest 会先执行 conftest 的 session 登录
    fixture 并成功登录——一条「测未登录应被拒」的用例反而先做了一次成功登录。
    """
    src = render_test_file(_case_of_type(21, CaseType.ANONYMOUS, monkeypatch))
    compile(src, "<test>", "exec")
    assert "def test_21():" in src
    assert "(token)" not in src  # 不得请求 token fixture
    assert "headers=" not in src  # 不得注入任何鉴权头
    assert "Authorization" not in src


def test_invalid_token_renders_invalid_header_and_no_fixture(monkeypatch):
    """错 token 用例：头必须在，且值必须是非空固定串。"""
    src = render_test_file(_case_of_type(22, CaseType.INVALID_TOKEN, monkeypatch))
    compile(src, "<test>", "exec")
    assert "def test_22():" in src
    assert "(token)" not in src
    assert "headers={'Authorization': 'Bearer invalid-token-for-test'}" in src
    # why：`Bearer ` + 空串 多数网关判格式错误，落到与「验签失败」不同的分支
    assert "'Bearer '" not in src


def test_positive_unchanged_renders_fixture_and_token(monkeypatch):
    """正向分支一行不改：既有 519 个用例全走这条，改动必红。"""
    src = render_test_file(_case_of_type(23, CaseType.POSITIVE, monkeypatch))
    assert "def test_23(token):" in src
    assert "headers={'Authorization': 'Bearer ' + token}" in src


def test_missing_resource_renders_as_positive(monkeypatch):
    """资源不存在：不改请求头，只要求 path 带不存在的主键——故与 positive 同形。"""
    src = render_test_file(_case_of_type(24, CaseType.MISSING_RESOURCE, monkeypatch))
    assert "def test_24(token):" in src
    assert "headers={'Authorization': 'Bearer ' + token}" in src


def test_case_type_missing_or_none_falls_back_to_positive(monkeypatch):
    """存量兼容：大量夹具直接构造 TestCase(...) 不加 case_type，其属性在 INSERT 前为 None。"""
    monkeypatch.setattr(
        "app.utils.case_generator.get_settings", lambda: _settings_with(auth_enabled=True)
    )
    plain = TestCase(
        id=25,
        name="legacy",
        method="GET",
        path="/tickets",
        operation_id="booking_tickets",
        expected_status=200,
        status="active",
    )
    assert getattr(plain, "case_type", "MISSING") is None  # 前提本身就值得钉住
    src = render_test_file(plain)
    assert "def test_25(token):" in src  # 落到正向分支，而非某个异常分支

    plain.case_type = None
    assert "def test_25(token):" in render_test_file(plain)


def test_same_case_three_types_render_different_bytes(monkeypatch):
    """回归的权威断言：四种前置条件不得渲染出相同请求。"""
    rendered = {
        ct: render_test_file(_case_of_type(26, ct, monkeypatch))
        for ct in (
            CaseType.POSITIVE,
            CaseType.ANONYMOUS,
            CaseType.INVALID_TOKEN,
            CaseType.MISSING_RESOURCE,
        )
    }
    # positive 与 missing_resource 刻意同形；其余三者两两不同
    assert rendered[CaseType.POSITIVE] == rendered[CaseType.MISSING_RESOURCE]
    assert rendered[CaseType.ANONYMOUS] != rendered[CaseType.POSITIVE]
    assert rendered[CaseType.INVALID_TOKEN] != rendered[CaseType.POSITIVE]
    assert rendered[CaseType.ANONYMOUS] != rendered[CaseType.INVALID_TOKEN]


def test_invalid_token_respects_configured_prefix(monkeypatch):
    """错 token 也必须走配置的前缀：裸传头的旧式系统前缀为空串。"""
    src = render_test_file(
        _case_of_type(
            27,
            CaseType.INVALID_TOKEN,
            monkeypatch,
            auth_token_header="X-Access-Token",
            auth_token_prefix="",
        )
    )
    assert "headers={'X-Access-Token': 'invalid-token-for-test'}" in src


# ---------- base_url 运行时覆盖 ----------


def test_url_line_reads_env_override_at_runtime(monkeypatch):
    """base_url 可在 pytest 运行时经环境变量覆盖：不重新生成就能指到另一套环境。

    why 必须实际 exec 一次：只断言渲染文本的话，`env or base + path` 这种优先级写错
    （path 被 or 短路丢掉）在文本断言下照样通过，只有真跑一遍才暴露。
    """
    monkeypatch.setattr(
        "app.utils.case_generator.get_settings", lambda: _settings_with(auth_enabled=False)
    )
    case = TestCase(
        id=28,
        name="url case",
        method="GET",
        path="/tickets",
        operation_id="booking_tickets",
        expected_status=200,
        status="active",
    )
    src = render_test_file(case)
    compile(src, "<test>", "exec")
    assert "os.environ.get('TESTPLATFORM_EXECUTION_BASE_URL')" in src
    assert "import os" in src

    seen: list[str] = []
    fake = types.ModuleType("httpx")
    fake.request = lambda method, url, **kw: (
        seen.append(url),
        SimpleNamespace(status_code=200, json=lambda: None),
    )[1]
    monkeypatch.setitem(sys.modules, "httpx", fake)
    ns: dict = {}
    exec(compile(src, "<gen>", "exec"), ns)

    monkeypatch.delenv("TESTPLATFORM_EXECUTION_BASE_URL", raising=False)
    ns["test_28"]()
    assert seen[-1].endswith("/tickets")  # 缺省用 config 的 base_url

    monkeypatch.setenv("TESTPLATFORM_EXECUTION_BASE_URL", "http://staging.local:9000/v2")
    ns["test_28"]()
    # why 必须校验 path 仍在：覆盖只替换 base_url，不得把请求打到根路径上
    assert seen[-1] == "http://staging.local:9000/v2/tickets"


def test_url_override_empty_env_falls_back_to_config(monkeypatch):
    """空串视为未设置：CI 里 `TESTPLATFORM_EXECUTION_BASE_URL=` 这种写法不该把所有用例打到根路径。"""
    monkeypatch.setattr(
        "app.utils.case_generator.get_settings",
        lambda: _settings_with(auth_enabled=False, base_url="http://cfg.local/api"),
    )
    case = TestCase(
        id=29,
        name="url case",
        method="GET",
        path="/tickets",
        operation_id="booking_tickets",
        expected_status=200,
        status="active",
    )
    seen: list[str] = []
    fake = types.ModuleType("httpx")
    fake.request = lambda method, url, **kw: (
        seen.append(url),
        SimpleNamespace(status_code=200, json=lambda: None),
    )[1]
    monkeypatch.setitem(sys.modules, "httpx", fake)
    monkeypatch.setenv("TESTPLATFORM_EXECUTION_BASE_URL", "")
    ns: dict = {}
    exec(compile(render_test_file(case), "<gen>", "exec"), ns)
    ns["test_29"]()
    assert seen[-1] == "http://cfg.local/api/tickets"


# ---------- 断言引擎渲染 ----------


def _case_with_assertions(case_id: int, assertions) -> TestCase:
    return TestCase(
        id=case_id,
        name="assert case",
        method="GET",
        path="/get",
        operation_id="x",
        expected_status=200,
        status="active",
        assertions=assertions,
    )


def _exec_with_fake_response(monkeypatch, status_code=200, payload=None):
    """exec 渲染产物（假 httpx 无网络），返回命名空间。why：验证断言逻辑真实可执行。"""
    # why：本仓库 .env auth_enabled=true（票多星 bookingAPI 被测系统）——渲染签名默认带 token fixture，
    # 断言执行测试统一关闭鉴权，与免鉴权用例口径一致
    monkeypatch.setattr(
        "app.utils.case_generator.get_settings", lambda: _settings_with(auth_enabled=False)
    )
    fake = types.ModuleType("httpx")
    fake.request = lambda *a, **k: SimpleNamespace(status_code=status_code, json=lambda: payload)
    monkeypatch.setitem(sys.modules, "httpx", fake)
    return None


def test_assertions_rendered_dig_and_message():
    case = _case_with_assertions(
        11,
        [
            {"path": "data.id", "op": "eq", "value": 7},
            {"path": "status_code", "op": "eq", "value": 200},
        ],
    )
    src = render_test_file(case)
    compile(src, "<test>", "exec")
    assert "_dig(payload, 'data.id') == 7" in src
    assert f"case {case.id} 断言失败: path=data.id op=eq" in src
    assert "payload = r.json()" in src  # 有字段断言才渲染 payload 解析块
    # 模块级结构：import os + import httpx + _dig + test（注入防护的权威断言口径同 test_name_injection_escaped）
    nodes = [type(n).__name__ for n in ast.parse(src).body]
    assert nodes == ["Import", "Import", "FunctionDef", "FunctionDef"]


def test_no_field_assertions_no_payload_block():
    case = _case_with_assertions(12, [{"path": "status_code", "op": "eq", "value": 200}])
    src = render_test_file(case)
    compile(src, "<test>", "exec")
    assert "_dig" not in src  # 纯契约层断言不生成取值函数
    nodes = [type(n).__name__ for n in ast.parse(src).body]
    assert nodes == ["Import", "Import", "FunctionDef"]


def test_rendered_assertion_fails_with_message(monkeypatch):
    case = _case_with_assertions(13, [{"path": "data.id", "op": "eq", "value": 7}])
    _exec_with_fake_response(monkeypatch, payload={"data": {"id": 1}})
    src = render_test_file(case)
    ns: dict = {}
    exec(compile(src, "<gen>", "exec"), ns)
    with pytest.raises(AssertionError, match="case 13 断言失败: path=data.id op=eq"):
        ns["test_13"]()


def test_rendered_assertion_passes(monkeypatch):
    case = _case_with_assertions(
        14,
        [
            {"path": "data.id", "op": "eq", "value": 1},
            {"path": "data.name", "op": "exists", "value": None},
            {"path": "data.name", "op": "contains", "value": "ok"},
        ],
    )
    _exec_with_fake_response(monkeypatch, payload={"data": {"id": 1, "name": "ok-200"}})
    src = render_test_file(case)
    ns: dict = {}
    exec(compile(src, "<gen>", "exec"), ns)
    ns["test_14"]()  # 不抛即过


def test_non_json_response_field_assertion_fails_not_errors(monkeypatch):
    # why：500 HTML 页 r.json() 抛 ValueError——按取值 None 断言失败（消息可读），非 error
    case = _case_with_assertions(15, [{"path": "data.id", "op": "eq", "value": 1}])
    monkeypatch.setattr(
        "app.utils.case_generator.get_settings", lambda: _settings_with(auth_enabled=False)
    )
    fake = types.ModuleType("httpx")
    # why：status_code 用 200——基线状态码断言先执行，500 会在字段断言前就失败
    fake.request = lambda *a, **k: SimpleNamespace(
        status_code=200, json=lambda: (_ for _ in ()).throw(ValueError("no json"))
    )
    monkeypatch.setitem(sys.modules, "httpx", fake)
    src = render_test_file(case)
    ns: dict = {}
    exec(compile(src, "<gen>", "exec"), ns)
    with pytest.raises(AssertionError, match="断言失败"):
        ns["test_15"]()


def test_assertion_value_injection_neutralized():
    # 恶意 value：若直接拼代码可闭合字符串注入任意 Python——repr 进字面量后必然失效
    malicious = "x'\nimport os\nos.system('echo PWNED')\n#'"
    case = _case_with_assertions(16, [{"path": "data.id", "op": "eq", "value": malicious}])
    src = render_test_file(case)
    tree = ast.parse(src)  # 语法必须合法
    nodes = [type(n).__name__ for n in tree.body]
    assert nodes == ["Import", "Import", "FunctionDef", "FunctionDef"]
    system_calls = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "system"
    ]
    assert not system_calls, "注入的 os.system 调用出现在可执行代码中"


def test_invalid_legacy_assertion_skipped_as_comment():
    # why：历史库可能存有未过校验的断言——渲染为注释跳过，不炸语法不阻断执行
    case = _case_with_assertions(17, [{"path": "a b", "op": "eq", "value": 1}])
    src = render_test_file(case)
    compile(src, "<test>", "exec")
    assert "跳过非法断言" in src
    assert "_dig" not in src  # 非法条目不计入字段断言，不渲染 payload 块


def test_eq_none_uses_is_comparison():
    case = _case_with_assertions(18, [{"path": "data.err", "op": "eq", "value": None}])
    src = render_test_file(case)
    compile(src, "<test>", "exec")
    assert "_dig(payload, 'data.err') is None" in src
    assert "== None" not in src


# ---------- 单请求超时与任务预算分离 ----------


def test_renders_request_timeout_not_pytest_timeout(monkeypatch):
    """渲染进用例的超时必须是 request_timeout（单请求），不是 pytest_timeout（整个子进程）。

    why 是回归用例：此前渲染层直接读 pytest_timeout（300s）塞进每条 httpx 请求，
    被测系统只要有一个接口挂住，第一条用例就吃光整个任务预算，剩余用例一个都不跑，
    最终落 SUBPROCESS_TIMEOUT——用户看到「执行超时」，真实原因（单接口不响应）被完全掩盖。
    """
    from app.core.config import get_settings

    execution = get_settings().execution
    monkeypatch.setattr(execution, "request_timeout", 7)
    monkeypatch.setattr(execution, "pytest_timeout", 300)
    case = TestCase(
        id=90,
        name="t",
        method="GET",
        path="/x",
        operation_id="op",
        expected_status=200,
        status="active",
    )
    src = render_test_file(case)
    assert "timeout=7)" in src
    assert "timeout=300)" not in src


def test_conftest_login_timeout_uses_request_timeout(monkeypatch):
    """登录请求同样用单请求超时：登录挂住时应快速失败并报「未获取到 token」，
    而不是占满整个任务预算后表现为「执行超时」。"""
    from app.core.config import get_settings

    execution = get_settings().execution
    monkeypatch.setattr(execution, "request_timeout", 9)
    monkeypatch.setattr(execution, "pytest_timeout", 300)
    src = render_conftest()
    assert "LOGIN_TIMEOUT = 9" in src
    assert "LOGIN_TIMEOUT = 300" not in src


# ---------- 用例自带 headers 必须真正生效 ----------


def test_case_headers_are_rendered(monkeypatch):
    """用例声明的 headers 要真的出现在请求里。

    why 是回归用例：headers 这一列有模型字段、有 schema 白名单（24 行校验），
    但渲染层从未读取过它——写进去能存、能读、能过校验，就是不生效。
    调用方会误以为请求头已按声明发出，而这在「不同网关用不同鉴权头名」时是错的。
    """
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings().execution, "auth_enabled", False)
    case = TestCase(
        id=80,
        name="custom header",
        method="GET",
        path="/x",
        operation_id="op",
        expected_status=401,
        status="active",
        headers={"X-Gateway-Token": "invalid_token"},
    )
    src = render_test_file(case)
    compile(src, "<t>", "exec")
    assert "X-Gateway-Token" in src
    assert "invalid_token" in src
    assert "headers=heads" in src


def test_case_headers_token_placeholder_binds_session_fixture(monkeypatch):
    """<TOKEN> 占位符在运行时替换成 session token，且凭证不落生成文件。

    why 占位符而不是明文：schema 不允许填真凭据，而「自定义头名 + 真实 token」
    是真实场景。运行时替换同时满足两点——既生效，又不把凭证写进执行产物。
    """
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings().execution, "auth_enabled", True)
    case = TestCase(
        id=81,
        name="custom header with token",
        method="GET",
        path="/x",
        operation_id="op",
        expected_status=200,
        status="active",
        headers={"X-Api-Key": "<TOKEN>"},
    )
    src = render_test_file(case)
    compile(src, "<t>", "exec")
    assert "def test_81(token):" in src  # 依赖 session fixture
    assert "heads = {'X-Api-Key': '<TOKEN>'}" in src
    assert ".replace('<TOKEN>', token)" in src


def test_case_headers_take_precedence_over_executor_default(monkeypatch):
    """用例 headers 非空时不再注入执行层默认鉴权头（以用例声明为准）。"""
    from app.core.config import get_settings

    execution = get_settings().execution
    monkeypatch.setattr(execution, "auth_enabled", True)
    monkeypatch.setattr(execution, "auth_token_header", "Authorization")
    case = TestCase(
        id=82,
        name="override",
        method="GET",
        path="/x",
        operation_id="op",
        expected_status=401,
        status="active",
        headers={"X-Custom": "invalid_token"},
    )
    src = render_test_file(case)
    compile(src, "<t>", "exec")
    assert "X-Custom" in src
    # 默认头不应再被单独注入
    assert "'Authorization': 'Bearer ' + token" not in src


def test_case_without_headers_keeps_executor_default(monkeypatch):
    """反向守卫：没有 headers 的用例行为不变（别把默认注入路径改坏）。"""
    from app.core.config import get_settings

    execution = get_settings().execution
    monkeypatch.setattr(execution, "auth_enabled", True)
    monkeypatch.setattr(execution, "auth_token_header", "Authorization")
    monkeypatch.setattr(execution, "auth_token_prefix", "Bearer ")
    case = TestCase(
        id=83,
        name="default",
        method="GET",
        path="/x",
        operation_id="op",
        expected_status=200,
        status="active",
    )
    src = render_test_file(case)
    compile(src, "<t>", "exec")
    assert "'Authorization': 'Bearer ' + token" in src
