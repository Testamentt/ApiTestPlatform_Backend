# 本项目编码格式：UTF-8（无 BOM）。
# OpenAPI 3.x 解析器。why：纯规则提取（无 Session、无状态），供影响分析 O(1) diff 与 AI 生成复用。
# 宽容解析：只提取不校验——畸形 schema 原样保留不抛异常，降级/跳过问题逐条记入 warnings（不静默）。
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field

from app.core.exceptions import AppError

# 影响用例请求/断言的「结构键」白名单；description/example/default/x-* 等文档键不参与 hash（防误报）
_STRUCT_KEYS = {
    "type",
    "properties",
    "items",
    "required",
    "enum",
    "format",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "minLength",
    "maxLength",
    "pattern",
    "minItems",
    "maxItems",
    "uniqueItems",
    "nullable",
}
# 宽容解析的占位键与跨文件引用原文，参与 hash 以暴露差异
_EXTRA_KEYS = {"$ref", "x-circular", "x-broken-ref"}
# schema $ref/嵌套展开的最大深度。why：恶意/畸形文档可构造万层嵌套触发 RecursionError，
# 超限截断并记 warning（降级不静默）
_MAX_SCHEMA_DEPTH = 50

_METHODS = ("get", "post", "put", "patch", "delete", "head", "options")
_PATH_PARAM_RE = re.compile(r"\{[^}]+\}")


@dataclass(frozen=True)
class ParsedOperation:
    operation_id: str
    method: str
    path: str
    parameters: list[dict]
    request_body: dict | None
    responses: dict
    contract: dict
    # 鉴权声明：供 Prompt 生成侧判断该不该产 anonymous/invalid_token 用例，以及校验侧做自洽检查。
    # why 不进 _hash_op：它与 method/path/response_schemas 同类——只给校验与生成用，
    # 进了指纹会让「文档补了 security 声明」被 impact diff 误判成 breaking 变更。
    requires_auth: bool = False
    auth_schemes: list[str] = field(default_factory=list)


@dataclass
class ParsedApi:
    operations: list[ParsedOperation]
    operation_ids: list[str]
    operation_hashes: dict
    operation_contracts: dict
    warnings: list[str] = field(default_factory=list)


def parse_openapi(document: dict) -> ParsedApi:
    """解析 OpenAPI 3.x 文档，返回 operations + 分段 hashes + contracts + warnings。非法文档抛 AppError。"""
    if not isinstance(document, dict) or not isinstance(document.get("paths"), dict):
        raise AppError("INVALID_SWAGGER", status_code=422, detail="缺少 paths（OpenAPI 3.x 结构）")
    openapi = str(document.get("openapi", "")).split(".")[0]
    if openapi != "3":
        raise AppError(
            "INVALID_SWAGGER",
            status_code=422,
            detail=f"仅支持 OpenAPI 3.x，当前 {document.get('openapi')}",
        )

    components = document.get("components") or {}
    schemas = components.get("schemas") or {}
    param_components = components.get("parameters") or {}
    # 文档级鉴权声明：OpenAPI 3 语义下它套用到所有未显式声明 security 的 operation
    doc_security = document.get("security")
    warnings: list[str] = []
    operations: list[ParsedOperation] = []

    for path, item in document["paths"].items():
        if not isinstance(item, dict):
            continue
        for method, op in item.items():
            if method.lower() not in _METHODS or not isinstance(op, dict):
                continue
            operations.append(
                _extract_operation(
                    path, method.upper(), op, schemas, param_components, warnings, doc_security
                )
            )

    if not operations:
        raise AppError("INVALID_SWAGGER", status_code=422, detail="paths 下无有效 operation")

    warnings.extend(_detect_duplicate_ids(operations))
    # 排序去重保证 operation_ids 确定性（diff 的集合输入）
    operation_ids = sorted({op.operation_id for op in operations})
    return ParsedApi(
        operations=operations,
        operation_ids=operation_ids,
        operation_hashes={op.operation_id: _hash_op(op) for op in operations},
        operation_contracts={op.operation_id: op.contract for op in operations},
        warnings=warnings,
    )


def _extract_operation(
    path: str,
    method: str,
    op: dict,
    schemas: dict,
    param_components: dict,
    warnings: list[str],
    doc_security: object = None,
) -> ParsedOperation:
    """单个 operation 提取：operationId（缺失自动生成+归一化）+ 参数/请求体/响应（$ref 展开）+ contract。"""
    operation_id = op.get("operationId") or _autogen_operation_id(method, path)
    parameters = [
        _resolve_parameter(p, schemas, param_components, warnings)
        for p in (op.get("parameters") or [])
    ]
    request_body = None
    rb = op.get("requestBody")
    if isinstance(rb, dict):
        content = (rb.get("content") or {}).get("application/json") or {}
        rb_schema = content.get("schema")
        request_body = {
            "required": bool(rb.get("required")),
            "schema": _resolve_schema(rb_schema, schemas, set(), warnings)
            if isinstance(rb_schema, dict)
            else {},
        }
    responses: dict = {}
    for code, r in (op.get("responses") or {}).items():
        resp_schema = None
        if isinstance(r, dict):
            rc = (r.get("content") or {}).get("application/json") or {}
            if isinstance(rc.get("schema"), dict):
                resp_schema = _resolve_schema(rc["schema"], schemas, set(), warnings)
        responses[str(code)] = {"schema": resp_schema}
    requires_auth, auth_schemes = _resolve_auth(op, path, doc_security)
    return ParsedOperation(
        operation_id=operation_id,
        method=method,
        path=path,
        parameters=parameters,
        request_body=request_body,
        responses=responses,
        contract=_extract_contract(
            parameters,
            request_body,
            responses,
            method=method,
            path=path,
            requires_auth=requires_auth,
        ),
        requires_auth=requires_auth,
        auth_schemes=auth_schemes,
    )


# 语义上「不应该要鉴权」的端点路径特征。why 需要这条启发式：文档常把鉴权写成
# 文档级 security（如 bookingapi 的 `security: [{Bearer: []}]`），而登录/注册这类
# 接口只能在**没有 token 的前提下**调用——它们没写 per-op `security: []`，按 OpenAPI
# 语义会继承文档级声明，被判成「需要鉴权」。实测 bookingapi 的 `/admin/login`、
# `/user/login`、`/user/register` 都是这种形态，而执行层 conftest 正是裸调
# `/admin/login` 拿 token 的。
# 这是对「文档没写全」的兜底，不是 OpenAPI 标准实现——若文档显式写了 per-op security，
# 一律以文档为准（见 _resolve_auth 的第 1 步）。
# why 名单里没有 logout：登出必须带凭证才能识别是哪个会话，无 token 的登出没有意义。
# 初版按「登出不需要登录态」的错觉把它加了进去，实测 bookingapi 的 `POST /user/logout`
# 因此被误判为公开端点——判定名单要以真实语义为准，不能靠词形联想。
_PUBLIC_PATH_HINTS = (
    "login",
    "signin",
    "register",
    "signup",
    "refresh",
    "captcha",
    "public",
)


def _resolve_auth(op: dict, path: str, doc_security: object) -> tuple[bool, list[str]]:
    """判定该 operation 是否需要鉴权，返回 (requires_auth, scheme 名列表)。

    覆盖顺序按 OpenAPI 3 语义：
    1. per-op `security` 存在即以它为准（显式 `[]` = 该接口不需要鉴权，是最强的声明）
    2. 否则继承文档级 `security`
    3. 都没有 → 不需要鉴权

    在第 2 步命中文档级声明时，再用路径特征做一次兜底：登录/注册类端点即便被文档级
    声明覆盖，也判为不需要鉴权（否则会产「登录接口应返回 401」这类错用例）。
    """
    raw = op.get("security", doc_security)
    if not isinstance(raw, list):
        return False, []
    declared = [req for req in raw if isinstance(req, dict)]
    if not declared:
        # 显式 [] 或畸形声明：都归为「不需要鉴权」。畸形不抛错，宽容解析是既有口径。
        return False, []
    schemes = sorted({str(name) for req in declared for name in req})
    if "security" not in op and any(hint in path.lower() for hint in _PUBLIC_PATH_HINTS):
        # 仅对「继承文档级」的情形生效；显式 per-op 声明不走这条
        return False, schemes
    return True, schemes


def _resolve_parameter(p, schemas: dict, param_components: dict, warnings: list[str]) -> dict:
    """参数解析：支持 components/parameters 引用（一级循环，防死循环靠 visited 集合）。"""
    visited: set[str] = set()
    while (
        isinstance(p, dict)
        and "$ref" in p
        and str(p["$ref"]).startswith("#/components/parameters/")
    ):
        name = p["$ref"].rsplit("/", 1)[-1]
        if name in visited:
            break
        target = (param_components or {}).get(name)
        if not isinstance(target, dict):
            warnings.append(f"参数 $ref 目标不存在: {p['$ref']}")
            break
        visited.add(name)
        p = target
    return {
        "name": p.get("name", "") if isinstance(p, dict) else "",
        "in": p.get("in", "") if isinstance(p, dict) else "",
        "required": bool(p.get("required")) if isinstance(p, dict) else False,
        "schema": _resolve_schema(p.get("schema", {}), schemas, set(), warnings)
        if isinstance(p, dict)
        else {},
    }


def _resolve_schema(
    schema, schemas: dict, visited: set[str], warnings: list[str], *, depth: int = 0
) -> dict:
    """$ref 内联 + allOf/oneOf/items/properties 递归展开，保留原键（白名单过滤留给 _normalize）。"""
    if not isinstance(schema, dict):
        return schema if schema is not None else {}
    if depth > _MAX_SCHEMA_DEPTH:
        warnings.append(f"schema 嵌套深度超限（>{_MAX_SCHEMA_DEPTH}），截断展开，hash 可能不完整")
        return {"type": "object"}
    if "$ref" in schema:
        ref = schema["$ref"]
        if not isinstance(ref, str) or not ref.startswith("#/components/schemas/"):
            # 跨文件/外部引用：保留原文参与 hash + warning，用户可见 hash 可能不完整
            warnings.append(f"跨文件/外部 $ref 未解析，hash 可能不完整: {ref}")
            return {"$ref": ref}
        name = ref.rsplit("/", 1)[-1]
        if name in visited:
            return {"type": "object", "x-circular": True}  # 循环引用占位，防死循环
        target = (schemas or {}).get(name)
        if target is None:
            warnings.append(f"$ref 目标不存在，hash 不可靠: {ref}")  # 不静默
            return {"type": "object", "x-broken-ref": True}
        return _resolve_schema(target, schemas, visited | {name}, warnings, depth=depth + 1)

    out: dict = {}
    for k, v in schema.items():
        if k in ("items", "additionalProperties"):
            out[k] = _resolve_schema(v, schemas, visited, warnings, depth=depth + 1)
        elif k == "properties":
            out[k] = {
                kk: _resolve_schema(vv, schemas, visited, warnings, depth=depth + 1)
                for kk, vv in (v or {}).items()
            }
        elif k == "allOf" and isinstance(v, list):
            # 合并各分支 properties + required（对齐 ai-generation 文档）
            merged = {"type": "object", "properties": {}, "required": []}
            for part in v:
                resolved = _resolve_schema(part, schemas, visited, warnings, depth=depth + 1)
                merged["properties"].update(resolved.get("properties") or {})
                merged["required"].extend(resolved.get("required") or [])
            merged["required"] = sorted(set(merged["required"]))
            out.update(merged)
        elif k in ("oneOf", "anyOf") and isinstance(v, list):
            if v:
                warnings.append("oneOf/anyOf 取首个分支，hash 可能不完整")
                out.update(_resolve_schema(v[0], schemas, visited, warnings, depth=depth + 1))
        else:
            out[k] = v
    return out


def _normalize(value):
    """递归白名单键过滤（hash 输入）。why：description/example 等文档键不参与——改注释不误报。
    properties 的值是「属性名 → schema」映射，属性名本身是结构键必须保留；
    否则嵌套对象字段级变更（type 改/enum 删/字段增删）对 hash 不可见，diff 永不命中（原缺陷）。"""
    if isinstance(value, dict):
        out: dict = {}
        for k, v in value.items():
            if k == "properties" and isinstance(v, dict):
                # 保留属性名键，递归过滤每个属性 schema 内部的非结构键
                out[k] = {kk: _normalize(vv) for kk, vv in v.items()}
            elif k in _STRUCT_KEYS or k in _EXTRA_KEYS:
                out[k] = _normalize(v)
        return out
    if isinstance(value, list):
        return [_normalize(v) for v in value]
    return value


def _build_request_core(op: ParsedOperation) -> dict:
    """请求侧 hash 输入：方法/路径 + 参数元信息（name/in/required）显式保留，schema 过白名单。

    why 把 method/path 纳入指纹：文档用显式 `operationId` 时（bookingAPI 96/96 都是），
    operation_id 在改动词、改路由后**保持不变**，只靠参数与 body 差异判定会让
    「GET /orders/{id} → POST /orders/{id}」「/orders → /purchases」这类最典型的破坏性变更
    被判成「完全没变化」——affected_case_ids 为空、一键回归跑不到用例，且界面显示「无变化」。
    path 归一化到 `:param` 形态：`/orders/{id}` 与 `/orders/{orderId}` 属同一路由的等价写法，
    不该因参数改名被判 breaking（与 `_autogen_operation_id` 的归一化口径一致）。
    """
    params = [
        {
            "name": p["name"],
            "in": p["in"],
            "required": p["required"],
            "schema": _normalize(p.get("schema", {})),
        }
        for p in op.parameters
    ]
    body = (
        {
            "required": op.request_body["required"],
            "schema": _normalize(op.request_body.get("schema", {})),
        }
        if op.request_body
        else None
    )
    return {
        # why 大写：文档里 method 的大小写不可全信，指纹必须在同一口径下比较
        "method": op.method.upper(),
        "path": _PATH_PARAM_RE.sub(":param", op.path),
        "parameters": params,
        "request_body": body,
    }


def _build_response_core(op: ParsedOperation) -> dict:
    """响应侧 hash 输入：状态码指纹 + 各码 schema。why：200→202 语义变化（schema 相同）也必须命中。"""
    return {
        "status_codes": sorted(op.responses.keys()),
        "schemas": {code: _normalize(r["schema"]) for code, r in op.responses.items()},
    }


def _hash_op(op: ParsedOperation) -> dict:
    """分段 hash：{request, response}。O(1) diff 的关键——只存哈希不存原文。"""
    req = json.dumps(_build_request_core(op), sort_keys=True, ensure_ascii=False)
    resp = json.dumps(_build_response_core(op), sort_keys=True, ensure_ascii=False)
    # why：指纹用 sha256——MD5 已非安全哈希（碰撞可构造），合同指纹应防止恶意碰撞
    return {
        "request": hashlib.sha256(req.encode()).hexdigest(),
        "response": hashlib.sha256(resp.encode()).hexdigest(),
    }


def _autogen_operation_id(method: str, path: str) -> str:
    """无 operationId 时自动生成。why：路径参数归一化 /users/{id}→/users/:param，
    {id} 与 {userId} 不误判为不同接口。"""
    norm = _PATH_PARAM_RE.sub(":param", path)
    return f"{method}_{norm}"


def _extract_contract(
    parameters: list[dict],
    request_body: dict | None,
    responses: dict | None = None,
    *,
    method: str = "",
    path: str = "",
    requires_auth: bool | None = None,
) -> dict:
    """请求侧契约：required 集合 + 字段级 type/enum 签名——breaking 联合判定的输入。
    额外记录响应状态码集合：200→202 等状态码变化会让下游按旧码断言静默失败，须纳入 breaking。

    method/path/response_schemas 供 confirm 侧语义校验复用：confirm 拿不到 document，
    只能靠快照反查「这条用例是否属于该接口」。why 不落进 hash——`_hash_op` 只读
    `_build_request_core` / `_build_response_core`，加这几个键不影响 impact diff 判定。
    """
    required: list[str] = []
    # why 单独记一份「请求体顶层必填」：`required` 是 breaking 判定口径（path/query 必填参数
    # 与 body 必填字段合并，回答「这个接口多了哪些必需项」），而 confirm 侧要回答的是另一个
    # 问题——「这条用例的 body 缺没缺必填字段」。两者混用一个键时，`PUT /orders/{id}` 这类
    # 「必填 path 参数 + 有 body」的接口会让 confirm 拿 id 去要求 body.member，
    # 合法用例被误判 body_missing_required(422)。故拆成 body_required 供校验侧专用。
    body_required: list[str] = []
    signature: dict = {}
    for p in parameters:
        if p.get("required"):
            required.append(p["name"])
        _collect_signature(f"param:{p['in']}:{p['name']}", p.get("schema", {}), signature)
    if request_body:
        # why：请求体顶层必填字段也是「必需项」——breaking 的 required 收紧判定必须覆盖
        body_required = list((request_body.get("schema") or {}).get("required") or [])
        required.extend(body_required)
        _collect_signature("body", request_body.get("schema", {}), signature)
    contract: dict = {
        "required": sorted(set(required)),
        # why 恒写（含空列表）：旧快照缺这个键时 confirm 侧按「不可判定」降级，
        # 新快照显式给空列表才表示「确实没有必填 body 字段」。
        "body_required": sorted(set(body_required)),
        "signature": signature,
    }
    if responses is not None:
        contract["response_status_codes"] = sorted(str(c) for c in responses)
        # 响应 schema 归一化后存入：断言字段校验需要叶子结构，hash 侧的 _normalize 会剥掉
        # 判定所需的 properties 形态，故单独存一份
        contract["response_schemas"] = {
            str(code): _normalize(entry.get("schema")) for code, entry in responses.items()
        }
    if method:
        contract["method"] = method
    if path:
        contract["path"] = path
    if requires_auth is not None:
        # why 进快照：confirm 链路拿不到 document，只能靠 api_definitions 里的这份扁平化
        # 契约反查——生成侧与确认侧必须能用同一把尺子做鉴权自洽检查。
        # why 不影响 hash：_hash_op 只读 _build_request_core / _build_response_core。
        contract["requires_auth"] = requires_auth
    return contract


def _collect_signature(path: str, schema, out: dict) -> None:
    """递归收集字段 type/enum 签名（object properties / array items 展开）。"""
    schema = schema or {}
    # why：OpenAPI 3 允许 object 省略 type 只写 properties——只按 type=="object" 判定会漏展开
    # 嵌套字段，其增删/变更进不了 signature（breaking 漏报）
    if (schema.get("type") == "object" or "properties" in schema) and isinstance(
        schema.get("properties"), dict
    ):
        for k, v in schema["properties"].items():
            _collect_signature(f"{path}.{k}", v, out)
    elif "items" in schema:
        _collect_signature(f"{path}[]", schema["items"], out)
    else:
        out[path] = {"type": schema.get("type"), "enum": list(schema.get("enum") or [])}


def _detect_duplicate_ids(operations: list[ParsedOperation]) -> list[str]:
    """检测 operation_id 重复。why：copy-paste 共用 id 会误圈定血缘，提前告警。"""
    seen: dict[str, list[str]] = {}
    for op in operations:
        seen.setdefault(op.operation_id, []).append(f"{op.method} {op.path}")
    return [
        f"operation_id 重复: {oid}（{'、'.join(paths)}），血缘可能误圈定"
        for oid, paths in seen.items()
        if len(paths) > 1
    ]
