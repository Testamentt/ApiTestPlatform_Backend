# 本项目编码格式：UTF-8（无 BOM）。
# 配置管理。why：settings.yaml 管可读默认值，.env / 环境变量管密钥与运行时覆盖；
# 显式合并保证「yaml 默认、env 覆盖」方向正确——pydantic-settings 的 init 参数优先级高于 env，
# 不能直接 Settings(**yaml)（会把 .env 覆盖吞掉）。
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any, get_args, get_origin
from urllib.parse import quote

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict

# why 在 core 内部 import core.exceptions 是安全的：exceptions 只定义异常类、不反向依赖 config，
# 不构成循环。启动期校验失败用 AppError 而不是裸 ValueError——统一错误契约（code/message/detail）。
from app.core.exceptions import AppError

PROJECT_ROOT = Path(__file__).resolve().parents[2]  # backend/


class AppSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = "testplatform"
    debug: bool = False
    version: str = "0.1.0"
    host: str = "0.0.0.0"
    port: int = 8000
    docs_enabled: bool = (
        True  # Swagger UI /docs 开关（生产设 TESTPLATFORM_APP_DOCS_ENABLED=false 即关）
    )


class DatabaseSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = "sqlite:///./data/platform.db"
    echo: bool = False


class RedisSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str = "127.0.0.1"
    port: int = 6379
    password: str = ""
    db: int = 0
    socket_timeout: float = 2.0  # 健康检查探测超时（来自 config，禁止硬编码）


class CelerySettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    broker_url: str = ""
    result_backend: str = ""
    soft_time_limit: int = 300
    time_limit: int = 360
    visibility_timeout: int = 3600
    max_retries: int = 3
    result_expires: int = 3600
    # why：PENDING 孤儿判定阈值——消息已入队但无人领取（Redis 丢消息/Worker 长期缺席/
    # 队列被清）时，任务会永久停在 pending 且同输入被永久复用；超过该时长由 scan_stale_tasks 回收为 FAILED。
    # 注意本值是「无人领取」的基础宽限，不是「排队上限」：solo 串行下前面任务的执行时间会按队列位置叠加
    # （见 app/tasks/supervisor.py:pending_allowance_seconds）
    pending_timeout: int = 600
    # why：僵尸回收的周期（秒）——此前只在 Worker 启动时扫一次，Worker 长期不重启则僵尸任务永不回收。
    # 0 = 关闭 Beat 周期扫描（仅保留启动扫描，兼容无 Beat 的部署形态）
    stale_scan_interval: int = 60
    # why：队列名即「环境命名空间」——dev/CI/多环境共用同一 Redis 时，同队列会互相消费对方消息
    # （实测：新起的 Worker 消费到另一个库发出的任务并 skip）；按环境改本值即可物理隔离
    queue: str = "testplatform"


class ExecutionSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # why：执行器可切换——local=平台自起 pytest 子进程；jenkins=投递到 Jenkins 并回读 JUnit。
    # 默认 local 保持既有行为；切换只改配置，不动调用链。
    executor: str = "local"
    workspace_dir: str = ".workspace"
    # 被测系统：票多星票务平台（bookingAPI，Spring Boot，context-path=/api）
    base_url: str = "http://127.0.0.1:8088/api"
    # 整个 pytest 子进程的预算（任务级兜底）——由 run_cmd 的 communicate(timeout) 执行。
    pytest_timeout: int = 300
    # 单条 HTTP 请求的超时（含登录请求）。why 必须与 pytest_timeout 分开：
    # 此前渲染层把 pytest_timeout（300s）直接塞进每条用例的 httpx request，导致被测系统
    # 只要有一个接口挂住，第一条用例就吃光整个任务预算，剩余用例一个都不跑，
    # 最终落 SUBPROCESS_TIMEOUT——用户看到"执行超时"，真实原因（单接口不响应）被完全掩盖。
    # 单请求超时应当远小于任务预算，让挂起的接口快速失败，其余用例照常执行。
    request_timeout: int = 15
    # why=含 python3*：代码默认须与 settings.example.yaml 契约对齐——新环境无 settings.yaml 时
    # （如容器内未挂配置）Linux/Docker 的 sys.executable=python3.12 才能过白名单
    command_whitelist: list[str] = ["python", "python3*", "pytest"]
    # 被测系统鉴权适配（配置驱动，如票多星 bookingAPI 的 Authorization: Bearer JWT）。why：扁平字段而非嵌套——
    # env 合并逻辑（_merge_env_overrides）只支持一级 section.field，嵌套 dict 无法经 env 覆盖；
    # enabled 时执行层生成登录 conftest：session 级登录一次取 token 注入每个请求头，
    # 凭证经 env 名引用（密钥只放 .env），生成的测试文件不含密钥
    auth_enabled: bool = False
    auth_login_path: str = "/admin/login"  # 登录接口路径（与 base_url 同源拼接）
    auth_login_body: dict = {"username": "{username}", "password": "{password}"}  # 字段名模板
    auth_username_env: str = "BOOKING_TEST_USERNAME"
    auth_password_env: str = "BOOKING_TEST_PASSWORD"
    auth_token_header: str = "Authorization"
    # why：JWT 系统要求 `Authorization: Bearer <token>`——前缀与 token 拼接后再注入请求头；
    # 旧式自定义头（如 jshERP 的 X-Access-Token 裸 token）显式配空串即可回到历史行为
    auth_token_prefix: str = "Bearer "
    auth_token_field: str = "data.token"  # 登录响应里 token 的点路径
    auth_password_encoding: str = "plain"  # plain|md5（部分旧系统密码需摘要后传输）


class SwaggerSettings(BaseModel):
    """影响分析配置。why：全带 default——settings.yaml/.env 缺失新字段时启动不阻塞（兼容 执行闭环已部署配置）。"""

    model_config = ConfigDict(extra="forbid")

    max_upload_bytes: int = 2_000_000
    # why=3：指纹算法 md5→sha256 时递增到 2；本次把 method/path 纳入请求侧指纹
    # （修「改动词/改路由被判无变化」的漏报）再次递增。跨版本比对时旧快照保守全标 changed，
    # 防「旧算法指纹 vs 新算法指纹」混比得出错误结论。
    hash_version: int = 3
    max_operation_ids_warn: int = 200


class LlmSettings(BaseModel):
    """AI 生成配置。why：密钥经环境变量名引用（api_key_env，只放 .env）；
    cost 为 demo 均价估算（精算留生产）；task_timeout_seconds 是生成任务 Celery 硬超时。"""

    model_config = ConfigDict(extra="forbid")

    api_key_env: str = "DEEPSEEK_API_KEY"
    base_url: str = "https://api.deepseek.com"
    model: str = "deepseek-chat"
    temperature: float = 0
    max_tokens: int = 4096
    max_input_chars: int = 50000  # 调用前输入长度预检阈值（超限拒绝，防上下文裸奔）
    connect_timeout: float = 5
    read_timeout: float = 60
    max_retries: int = 3
    retry_backoff: float = 1
    cost_per_1k_tokens: float = 0.001
    task_soft_timeout_seconds: int = (
        540  # 生成任务软超时（< task_timeout_seconds，留 60s 清理窗口）
    )
    task_timeout_seconds: int = 600


class JenkinsSettings(BaseModel):
    """Jenkins 集成配置（execution.executor=jenkins 时生效）。

    why：平台不内嵌 Jenkins 凭据——api_token_env 存的是「环境变量名」，真实 token 只放 .env；
    artifact_path 指向 Jenkins 构建里产出的 JUnit XML（默认沿用本仓库 Jenkinsfile 的 reports 布局）。
    全字段带默认值：未启用 Jenkins 的环境无需在 settings.yaml 里补段也能启动。
    """

    model_config = ConfigDict(extra="forbid")

    base_url: str = ""  # 如 http://jenkins.internal:8080
    username: str = ""  # API Token 对应的用户名
    api_token_env: str = "JENKINS_API_TOKEN"  # 密钥只放 .env，配置里只存变量名
    job_name: str = ""  # 流水线 job 名（如 testplatform-cases）
    artifact_path: str = "reports/junit.xml"  # 构建制品中 JUnit XML 的相对路径
    poll_interval_seconds: int = 5
    connect_timeout: float = 5.0
    read_timeout: float = 30.0


class SecuritySettings(BaseModel):
    """鉴权与准入配置。why：api_token 的 dev 默认仅供本地演示开箱即用；
    生产/CI 必须经 TESTPLATFORM_SECURITY_API_TOKEN 覆盖（禁写死密钥，dev 占位默认值不泄真实密钥）。

    - jwt_secret：留空 = 关闭 JWT 通道（只认静态 api_token，保持历史行为）；填入后额外接受
      HS256 签名的 JWT（校验签名 + exp/nbf + 可选 iss/aud），为后续「登录发令牌」留出入口。
    - rate_limit_per_minute：0 = 关闭（默认，不改历史行为）；>0 时按「令牌（无则客户端 IP）+
      固定窗口」限流，超限 429。Redis 不可用时**放行并告警**——限流是保护而非正确性前提，不能因它挂掉整站。
    """

    model_config = ConfigDict(extra="forbid")

    api_token: str = "testplatform-dev-token"
    jwt_secret: str = ""
    jwt_algorithm: str = "HS256"
    jwt_issuer: str = ""
    jwt_audience: str = ""
    rate_limit_per_minute: int = 0
    rate_limit_window_seconds: int = 60
    # why 独立开关而不是复用 app.debug：debug 的既有语义是「日志级别」（开发时常设 false
    # 以对齐生产日志），拿它做安全判据会误伤本地开发——本机 settings.yaml 就是 debug:false
    # + 默认 token，硬拦会让「clone 下来按快速开始跑」直接起不来。
    # 默认 True 保持既有部署行为不变；生产/对外环境设
    # TESTPLATFORM_SECURITY_ALLOW_INSECURE_DEFAULTS=false 即把「公开默认 token」变成启动硬错误。
    # 注：无论此项为何，检测到默认 token 都会打 CRITICAL 告警（见 warn_default_token）。
    allow_insecure_defaults: bool = True


# dev 开箱即用占位 token。why 单独常量：它同时是「默认值」与「生产必须覆盖的哨兵」，
# 两处引用必须同源，否则改了一边另一边就失去防护意义。
DEV_DEFAULT_API_TOKEN = "testplatform-dev-token"


def assert_token_not_default(settings: Settings) -> None:
    """启用严格模式时，拒绝以公开的 dev 默认 token 启动。

    why 需要这道硬拦：`docker compose up` 与 `config/settings.example.yaml` 的默认值都是
    这个公开字符串，落到对外环境等于给全网一个已知口令的后台（可建/删用例、触发执行、
    消耗真实 LLM 额度）。仅靠注释提醒已在多轮迭代里被证明无效——注释不会阻止部署。
    why 需要开关：本地演示（快速开始里的 uvicorn 直跑）就是靠默认 token 开箱即用，
    无条件硬拦会让新用户第一步就失败；而那类本地进程本就只监听 127.0.0.1。
    """
    if settings.security.allow_insecure_defaults:
        return
    if settings.security.api_token.strip() == DEV_DEFAULT_API_TOKEN:
        raise AppError(
            "INSECURE_DEFAULT_TOKEN",
            status_code=500,
            detail=(
                "security.allow_insecure_defaults=false 时不得使用 dev 默认 api_token"
                "（testplatform-dev-token）。请用 TESTPLATFORM_SECURITY_API_TOKEN 覆盖，"
                "或本地演示时把 security.allow_insecure_defaults 置回 true。"
            ),
        )


def warn_default_token(logger) -> None:
    """检测到公开默认 token 时打 CRITICAL——永远可见，不依赖严格模式。

    why 用 CRITICAL 而不是 WARNING：这是「任何拿到仓库的人都能调通你的接口」级别的
    事实，埋在 INFO 里等于没有。日志里只要出现这一条，就说明该环境不得对外暴露。
    """
    if get_settings().security.api_token.strip() != DEV_DEFAULT_API_TOKEN:
        return
    logger.critical(
        "安全提示：正在使用公开的 dev 默认 api_token（%s）。该值写在仓库与 compose 里，"
        "任何拿到源码的人都能调通本服务；本地演示可接受，对外暴露前必须用 "
        "TESTPLATFORM_SECURITY_API_TOKEN 覆盖并设 security.allow_insecure_defaults=false。",
        DEV_DEFAULT_API_TOKEN,
    )


class FrontendSettings(BaseModel):
    """CORS 配置（预留）。why：零前端部署时默认空白名单，不发 CORS 头（禁止 *）；
    前端做时把来源填进 cors_origins 即自动挂 CORSMiddleware。"""

    model_config = ConfigDict(extra="forbid")

    cors_origins: list[str] = []


class Settings(BaseModel):
    """全量配置。extra=forbid：未建模键（含将来 影响分析+ 的 TESTPLATFORM_LLM_* 等）会启动即报错。
    why：env 合并是手动的（settings.yaml 默认值 + .env/os.environ 覆盖），故用 BaseModel 而非 BaseSettings——
    BaseSettings 的 env_prefix 会把 TESTPLATFORM_APP_DEBUG 当扁平字段注入，与嵌套结构冲突。"""

    model_config = ConfigDict(extra="forbid")

    app: AppSettings = AppSettings()
    database: DatabaseSettings = DatabaseSettings()
    redis: RedisSettings = RedisSettings()
    celery: CelerySettings = CelerySettings()
    execution: ExecutionSettings = ExecutionSettings()
    swagger: SwaggerSettings = SwaggerSettings()
    llm: LlmSettings = LlmSettings()
    jenkins: JenkinsSettings = JenkinsSettings()
    security: SecuritySettings = SecuritySettings()
    frontend: FrontendSettings = FrontendSettings()

    @property
    def broker_url(self) -> str:
        if self.celery.broker_url:
            return self.celery.broker_url
        return f"redis://{self._redis_auth()}{self.redis.host}:{self.redis.port}/{self.redis.db}"

    @property
    def result_backend(self) -> str:
        if self.celery.result_backend:
            return self.celery.result_backend
        return (
            f"redis://{self._redis_auth()}{self.redis.host}:{self.redis.port}/{self.redis.db + 1}"
        )

    def _redis_auth(self) -> str:
        """Redis 认证片段。why：密码必须 URL 编码——含 `@ : / # ?` 等保留字符时会拼坏 URL
        （如 `p@ss` 会被解析成 host 的一部分），而本地 `.env` 的密码恰好是任意字符串。"""
        if not self.redis.password:
            return ""
        return f":{quote(self.redis.password, safe='')}@"


def _load_yaml_defaults() -> dict[str, Any]:
    """读取 config/settings.yaml 作为默认值；文件缺失时回退空 dict（用类默认值）。"""
    path = PROJECT_ROOT / "config" / "settings.yaml"
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _parse_value(raw: str, type_hint: type | None = None) -> Any:
    """把 env 字符串转成目标字段需要的类型。

    why 需要 type_hint：env 值永远是字符串，而这一层要做「尽量还原类型」。此前只按字面形态
    猜（能解析成 int 就转 int），于是 `TESTPLATFORM_REDIS_PASSWORD=12345678` 会被转成 int，
    再交给 `str` 字段校验直接 ValidationError——**进程启动失败**，且报错里还回显了那个「密码」。
    所有 str 类型配置项（password / api_token / jenkins.username / llm.model …）都中招。
    猜不出来时按黑名单兜底是死路（字段名会持续增长）；正确做法是问目标字段自己。
    """
    # why 目标明确是 str 时原样返回：字符串字段不该做任何类型推断，
    # "true"/"123"/"[a,b]" 都是合法的字符串取值（密码完全可能长这样）。
    if type_hint is str:
        return raw
    if raw.lower() in ("true", "false"):
        return raw.lower() == "true"
    if raw.startswith("[") and raw.endswith("]"):
        return [item.strip().strip("\"'") for item in raw[1:-1].split(",") if item.strip()]
    # why 只有目标不是 str 时才尝试整数转换：这一步原意是让 timeout 之类数字字段能用 env 覆盖
    if type_hint is int or type_hint is float:
        try:
            return int(raw) if type_hint is int else float(raw)
        except ValueError:
            return raw
    try:
        return int(raw)
    except ValueError:
        return raw


def _field_type_hint(section: str, field: str) -> type | None:
    """查 Settings 里 section.field 的**裸类型**（剥掉 Optional/Annotated 等包装）。

    取不到时返回 None，由 `_parse_value` 走历史推断路径——即「字段新增但这里没跟上」时
    行为不倒退，只是回到旧逻辑。
    """
    section_field = Settings.model_fields.get(section)
    if section_field is None:
        return None
    section_cls = section_field.annotation
    fields = getattr(section_cls, "model_fields", None)
    if not fields or field not in fields:
        return None
    annotation = fields[field].annotation
    # 剥掉集合/注解包装，只关心「最内层是不是 str / int / float」。
    # 例如 str | None → str；list[str] → list（不参与 str 判定，交给下面的形态推断）
    origin = get_origin(annotation)
    if origin in (list, dict, set, tuple):
        return origin
    for arg in get_args(annotation):
        if arg is type(None):
            continue
        if get_origin(arg) in (list, dict, set, tuple):
            return get_origin(arg)
        if isinstance(arg, type):
            return arg
    return annotation if isinstance(annotation, type) else None


def _merge_env_overrides(data: dict[str, Any]) -> dict[str, Any]:
    """把 TESTPLATFORM_EXECUTION_PYTEST_TIMEOUT 之类环境变量覆盖进嵌套 data。
    拆分规则：首段为配置段名，其余为字段名（字段名本身可含下划线，如 pytest_timeout）。"""
    env: dict[str, str] = {}
    for key, value in os.environ.items():
        if key.startswith("TESTPLATFORM_"):
            env[key[len("TESTPLATFORM_") :].lower()] = value
    for key, value in env.items():
        section, _, field = key.partition("_")
        data.setdefault(section, {})
        data[section][field] = _parse_value(value, _field_type_hint(section, field))
    return data


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """单例工厂。why：启动时加载一次，避免每次请求重复解析 yaml/env。"""
    load_dotenv(PROJECT_ROOT / ".env")  # 不覆盖已存在的系统环境变量
    data = _load_yaml_defaults()
    data = _merge_env_overrides(data)
    return Settings.model_validate(data)
