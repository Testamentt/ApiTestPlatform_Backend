# 本项目编码格式：UTF-8（无 BOM）。
"""生产化与前端配置建模测试。

why：验证新增 security / frontend / app.docs_enabled 的默认值契约与
TESTPLATFORM_* env 覆盖链路（配置契约三处同步）。
"""

from app.core.config import get_settings


def test_frontend_defaults():
    """默认契约：/docs 开、dev token、CORS 空白名单（零前端部署时不发 CORS 头）。"""
    settings = get_settings()
    assert settings.app.docs_enabled is True
    assert settings.security.api_token == "testplatform-dev-token"
    assert settings.frontend.cors_origins == []


def test_swagger_hash_version_contract():
    """默认契约：hash_version=3。why 递增两次的语义：md5→sha256 是 2；
    本次把 method/path 纳入请求侧指纹（修「改动词/改路由被判无变化」的漏报）是 3。
    旧快照与新解析 diff 时 hash_version_equal=False → 公共接口保守全标 changed，
    防跨算法指纹混比（文档漂移审计 2026-09-03）。
    """
    settings = get_settings()
    assert settings.swagger.hash_version == 3


def test_env_override_security_token(monkeypatch):
    """生产必须经 env 覆盖 token（dev 默认仅供演示）。"""
    monkeypatch.setenv("TESTPLATFORM_SECURITY_API_TOKEN", "ci-token")
    get_settings.cache_clear()
    try:
        assert get_settings().security.api_token == "ci-token"
    finally:
        get_settings.cache_clear()


def test_env_override_docs_disabled(monkeypatch):
    """生产关 /docs。"""
    monkeypatch.setenv("TESTPLATFORM_APP_DOCS_ENABLED", "false")
    get_settings.cache_clear()
    try:
        assert get_settings().app.docs_enabled is False
    finally:
        get_settings.cache_clear()


def test_env_override_cors_origins(monkeypatch):
    """CORS 白名单 env 注入（列表解析走 _parse_value）。"""
    monkeypatch.setenv("TESTPLATFORM_FRONTEND_CORS_ORIGINS", '["http://localhost:5173"]')
    get_settings.cache_clear()
    try:
        assert get_settings().frontend.cors_origins == ["http://localhost:5173"]
    finally:
        get_settings.cache_clear()


# ---------- Redis 密码 URL 转义 ----------


def test_redis_password_is_url_escaped(monkeypatch):
    """why：密码含 `@ : / #` 等保留字符时会拼坏 broker URL（`p@ss` 里的 @ 会被当成 userinfo 分隔符）；
    转义后 URL 必须能被标准解析器还原出原始密码。"""
    from urllib.parse import unquote, urlsplit

    settings = get_settings()
    monkeypatch.setattr(settings.redis, "password", "p@ss:w/rd#1")
    url = settings.broker_url
    parsed = urlsplit(url)
    assert parsed.hostname == settings.redis.host  # 主机没被密码里的 @ 抢走
    assert parsed.port == settings.redis.port
    assert unquote(parsed.password or "") == "p@ss:w/rd#1"
    # 结果后端同理（共用 _redis_auth）
    assert unquote(urlsplit(settings.result_backend).password or "") == "p@ss:w/rd#1"


def test_redis_password_empty_keeps_url_clean(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings.redis, "password", "")
    assert "@" not in settings.broker_url.split("//", 1)[1]


def test_explicit_broker_url_wins(monkeypatch):
    """显式配置 broker_url 时不做任何拼接（历史行为保持）。"""
    settings = get_settings()
    monkeypatch.setattr(settings.celery, "broker_url", "redis://custom:6379/9")
    assert settings.broker_url == "redis://custom:6379/9"


# ---------- 新增配置项默认值（默认关闭，不改变历史行为） ----------


def test_celery_queue_default_and_env_override(monkeypatch):
    settings = get_settings()
    assert settings.celery.queue == "testplatform"  # 默认即带命名空间，避免跨环境串扰
    monkeypatch.setenv("TESTPLATFORM_CELERY_QUEUE", "testplatform-ci")
    get_settings.cache_clear()
    try:
        assert get_settings().celery.queue == "testplatform-ci"
    finally:
        get_settings.cache_clear()


def test_security_optional_features_default_off():
    security = get_settings().security
    assert security.jwt_secret == ""  # JWT 通道默认关闭
    assert security.jwt_algorithm == "HS256"
    assert security.rate_limit_per_minute == 0  # 限流默认关闭
    assert security.rate_limit_window_seconds == 60


# ---------- 僵尸回收配置 ----------


def test_stale_scan_interval_default_and_env_override(monkeypatch):
    """周期扫描默认开启（60s）——只为启动扫一次时，Worker 不重启就永远不回收僵尸任务。"""
    assert get_settings().celery.stale_scan_interval == 60
    monkeypatch.setenv("TESTPLATFORM_CELERY_STALE_SCAN_INTERVAL", "0")
    get_settings.cache_clear()
    try:
        assert get_settings().celery.stale_scan_interval == 0  # 0 = 关闭周期扫描
    finally:
        get_settings.cache_clear()


def test_pending_timeout_default_is_base_allowance():
    """pending_timeout 仍是基础宽限（600s），队列位置叠加发生在 supervisor 层。"""
    assert get_settings().celery.pending_timeout == 600


# ---------- 被测系统鉴权适配（票多星 bookingAPI） ----------


def test_auth_token_prefix_env_override(monkeypatch):
    """Bearer 前缀是配置而非硬编码：JWT 系统（票多星）与旧式自定义头（裸 token）靠它切换。"""
    monkeypatch.setenv("TESTPLATFORM_EXECUTION_AUTH_TOKEN_PREFIX", "Bearer ")
    get_settings.cache_clear()
    try:
        execution = get_settings().execution
        assert execution.auth_token_prefix == "Bearer "
        assert execution.auth_token_header == "Authorization"
    finally:
        get_settings.cache_clear()


def test_auth_defaults_target_booking_contract():
    """默认契约对齐票多星：登录取 data.token、明文密码、凭证经 BOOKING_TEST_* 注入。

    why 用 ExecutionSettings() 而非 get_settings()：这是「代码默认值」契约，
    不应被本地 config/settings.yaml（用户可改成旧系统）影响。
    """
    from app.core.config import ExecutionSettings

    execution = ExecutionSettings()
    assert execution.auth_login_path == "/admin/login"
    assert execution.auth_token_field == "data.token"
    assert execution.auth_password_encoding == "plain"
    assert execution.auth_login_body == {"username": "{username}", "password": "{password}"}
    assert execution.auth_username_env == "BOOKING_TEST_USERNAME"
    assert execution.auth_password_env == "BOOKING_TEST_PASSWORD"
    assert execution.auth_token_header == "Authorization"
    assert execution.auth_token_prefix == "Bearer "
    assert execution.base_url.endswith(":8088/api")


# ---------- 生产防呆：默认 token / docs 开关 ----------


def test_assert_token_not_default_rejects_dev_token_in_strict_mode():
    """严格模式下用公开的 dev 默认 token 必须拒绝启动。

    why：`docker compose up` 与 settings.example.yaml 的默认值都是这个公开字符串，
    落到对外环境等于给全网一个已知口令的后台。仅靠注释提醒已被多轮迭代证明无效。
    """
    import pytest
    from app.core.config import assert_token_not_default, get_settings

    settings = get_settings().model_copy(deep=True)
    settings.security.allow_insecure_defaults = False
    settings.security.api_token = "testplatform-dev-token"
    with pytest.raises(Exception) as exc:
        assert_token_not_default(settings)
    assert "INSECURE_DEFAULT_TOKEN" in str(exc.value)


def test_assert_token_not_default_permits_local_demo_by_default():
    """默认（本地演示）允许默认 token——快速开始里的 uvicorn 直跑必须能起来。

    why 需要这个开关：本机 settings.yaml 就是 debug:false + 默认 token，
    若把它们绑在一起，clone 下来照文档跑会直接启动失败。
    """
    from app.core.config import assert_token_not_default, get_settings

    settings = get_settings().model_copy(deep=True)
    settings.security.allow_insecure_defaults = True
    settings.security.api_token = "testplatform-dev-token"
    assert_token_not_default(settings)  # 不抛即通过


def test_assert_token_not_default_allows_overridden_token():
    """严格模式下只要覆盖了 token 就合法。"""
    from app.core.config import Settings, assert_token_not_default

    settings = Settings()
    settings.security.allow_insecure_defaults = False
    settings.security.api_token = "a-real-strong-token"
    assert_token_not_default(settings)


def test_warn_default_token_emits_critical(caplog):
    """检测到默认 token 必须打 CRITICAL——这条永远可见，不依赖严格模式。

    why 用 CRITICAL：这是「任何拿到仓库的人都能调通你的接口」级别的事实，
    埋在 INFO 里等于没有。
    """
    import logging

    from app.core.config import get_settings, warn_default_token

    settings = get_settings().model_copy(deep=True)
    settings.security.api_token = "testplatform-dev-token"
    logger = logging.getLogger("test.token.guard")
    with caplog.at_level(logging.CRITICAL, logger=logger.name):
        original = get_settings()
        try:
            warn_default_token(logger)
        finally:
            assert original is not None
    assert any(r.levelno == logging.CRITICAL for r in caplog.records)


def test_docs_disabled_closes_openapi_endpoint(monkeypatch):
    """docs_enabled=false 必须同时关掉 /docs、/redoc 与 /openapi.json。

    why 是安全回归用例：此前只关前两个，/openapi.json 仍匿名返回全部接口清单、
    参数 schema 与鉴权方案——「以为关了其实没关」的假加固。
    """
    from app.main import create_app

    monkeypatch.setenv("TESTPLATFORM_APP_DOCS_ENABLED", "false")
    get_settings.cache_clear()
    try:
        fresh = create_app()
        assert fresh.docs_url is None
        assert fresh.redoc_url is None
        # 关键断言：只关 docs_url 不够，openapi_url 是独立的暴露面
        assert fresh.openapi_url is None
    finally:
        get_settings.cache_clear()


def test_docs_enabled_keeps_openapi_endpoint():
    """反向守卫：默认（演示）形态下 /openapi.json 仍可用，别把开关修成永久关闭。"""
    from app.main import create_app

    fresh = create_app()
    assert fresh.docs_url == "/docs"
    assert fresh.openapi_url == "/openapi.json"


# ---------- env 类型还原：str 字段不得被强转 ----------


def test_numeric_password_env_stays_string(monkeypatch):
    """纯数字密码/令牌必须原样当字符串，不能被 env 解析层转成 int。

    why 是启动级回归：`TESTPLATFORM_REDIS_PASSWORD=12345678` 曾被 `int()` 转成整数，
    再交给 str 字段校验直接 ValidationError——**进程起不来**，而且报错里还回显了那个密码。
    所有 str 配置项（password / api_token / jenkins.username / llm.model）都中招。
    """
    monkeypatch.setenv("TESTPLATFORM_REDIS_PASSWORD", "12345678")
    monkeypatch.setenv("TESTPLATFORM_SECURITY_API_TOKEN", "999999")
    get_settings.cache_clear()
    try:
        settings = get_settings()
        assert settings.redis.password == "12345678"
        assert settings.security.api_token == "999999"
    finally:
        get_settings.cache_clear()


def test_stringly_value_stays_string_for_str_field(monkeypatch):
    """str 字段的 "true" / "123" / "[a,b]" 都该原样保留，不做任何形态推断。"""
    monkeypatch.setenv("TESTPLATFORM_SECURITY_API_TOKEN", "true")
    get_settings.cache_clear()
    try:
        assert get_settings().security.api_token == "true"
    finally:
        get_settings.cache_clear()


def test_numeric_field_still_parsed_as_int(monkeypatch):
    """反向守卫：数字字段仍能从 env 读到数字（别把类型还原修成「一律当字符串」）。"""
    monkeypatch.setenv("TESTPLATFORM_EXECUTION_REQUEST_TIMEOUT", "25")
    get_settings.cache_clear()
    try:
        assert get_settings().execution.request_timeout == 25
    finally:
        get_settings.cache_clear()


def test_bool_field_still_parsed(monkeypatch):
    """布尔字段仍能从 env 读到 bool。"""
    monkeypatch.setenv("TESTPLATFORM_EXECUTION_AUTH_ENABLED", "true")
    get_settings.cache_clear()
    try:
        assert get_settings().execution.auth_enabled is True
    finally:
        get_settings.cache_clear()


def test_list_field_still_parsed(monkeypatch):
    """列表字段仍能解析成列表。"""
    monkeypatch.setenv("TESTPLATFORM_FRONTEND_CORS_ORIGINS", '["http://a.test"]')
    get_settings.cache_clear()
    try:
        assert get_settings().frontend.cors_origins == ["http://a.test"]
    finally:
        get_settings.cache_clear()


def test_unknown_section_falls_back_to_heuristic():
    """未建模的 section/field 取不到类型提示时，回退历史推断路径（不抛异常）。"""
    from app.core.config import _field_type_hint, _parse_value

    assert _field_type_hint("nosuchsection", "x") is None
    assert _parse_value("42", None) == 42  # 回退：仍按形态推断


def test_field_type_hint_resolves_real_fields():
    """类型提示解析要能剥开 Optional/集合包装，拿到真正用于判定的类型。"""
    from app.core.config import _field_type_hint

    assert _field_type_hint("security", "api_token") is str
    assert _field_type_hint("execution", "request_timeout") is int
    assert _field_type_hint("execution", "auth_enabled") is bool
