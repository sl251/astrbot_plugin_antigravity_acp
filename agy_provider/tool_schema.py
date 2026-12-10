"""工具 JSON Schema 与调用参数的纯同步校验逻辑（无宿主或异步运行时依赖）。"""

import math
from fractions import Fraction

from .errors import AgyError
from .schema_formats import MAX_FORMAT_NAME_LENGTH, detect_dialect, validate_format_value
from .schema_regex import (
    MAX_REGEX_WORK_UNITS,
    RegexBudgetError,
    RegexSchemaError,
    compile_ecma_regex,
)


def _sanitize_for_gemini(schema, depth=0):
    """为 Gemini 模型副本补齐缺失的 array.items 提示，不改变宿主原始契约校验。

    Gemini 的 GenerateContentRequest 要求所有 array 属性（含 Optional/anyOf 联合分支）
    必须携带 items 字段；执行端仍按独立的宿主原始 schema 校验，不收窄合法参数范围。
    """
    if depth > 32 or not isinstance(schema, dict):
        return schema
    schema_type = schema.get("type")
    is_array = schema_type == "array" or (
        isinstance(schema_type, list) and "array" in schema_type
    )
    if is_array and not isinstance(schema.get("items"), dict):
        schema["items"] = {"type": "string"}
    for map_key in ("properties", "patternProperties", "dependentSchemas", "dependencies"):
        mapping = schema.get(map_key)
        if isinstance(mapping, dict):
            for value in mapping.values():
                if isinstance(value, dict):
                    _sanitize_for_gemini(value, depth + 1)
    for key in (
        "items",
        "additionalProperties",
        "additionalItems",
        "not",
        "if",
        "then",
        "else",
        "contains",
        "propertyNames",
        "contentSchema",
    ):
        child = schema.get(key)
        if isinstance(child, dict):
            _sanitize_for_gemini(child, depth + 1)
        elif key == "items" and isinstance(child, list):
            for item in child:
                if isinstance(item, dict):
                    _sanitize_for_gemini(item, depth + 1)
    for key in ("anyOf", "oneOf", "allOf", "prefixItems"):
        children = schema.get(key)
        if isinstance(children, list):
            for child in children:
                if isinstance(child, dict):
                    _sanitize_for_gemini(child, depth + 1)
    return schema


def validate_json(value, code, depth=0):
    """校验整棵 JSON 树（含无约束附加字段）的合法性与嵌套/整数预算。"""
    if depth > 32:
        raise AgyError(code, "JSON 嵌套超过预算。")
    kind = type(value)
    if kind is dict:
        for key, item in value.items():
            if not isinstance(key, str):
                raise AgyError(code, "JSON 对象键必须为字符串。")
            validate_json(key, code, depth + 1)
            validate_json(item, code, depth + 1)
    elif kind is list:
        for item in value:
            validate_json(item, code, depth + 1)
    elif kind is float:
        if not math.isfinite(value):
            raise AgyError(code, "JSON 不接受非有限数值。")
    elif kind is int:
        # 对进程内直接调用同样施加位数上限，低于 Python 默认 4300 位十进制转换限制。
        if value.bit_length() > 14000:
            raise AgyError(code, "JSON 整数超过预算。")
    elif kind is str:
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise AgyError(code, "JSON 字符串包含无效 Unicode。") from None
    elif value is not None and kind is not bool:
        raise AgyError(code, "工具数据必须为 JSON 类型。")


def reject_constant(_value):
    """在 json.loads(parse_constant=...) 中拒绝 NaN/Infinity 等非标准常数。"""
    raise ValueError("Non-finite JSON number")


_VALID_SCHEMA_TYPES = frozenset({
    "object",
    "array",
    "string",
    "integer",
    "number",
    "boolean",
    "null",
})

_ALLOWED_SCHEMA_KEYWORDS = frozenset({
    "type",
    "properties",
    "patternProperties",
    "required",
    "additionalProperties",
    "propertyNames",
    "dependentRequired",
    "dependentSchemas",
    "dependencies",
    "items",
    "prefixItems",
    "additionalItems",
    "contains",
    "minContains",
    "maxContains",
    "enum",
    "const",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "multipleOf",
    "minLength",
    "maxLength",
    "pattern",
    "format",
    "minItems",
    "maxItems",
    "uniqueItems",
    "minProperties",
    "maxProperties",
    "anyOf",
    "oneOf",
    "allOf",
    "not",
    "if",
    "then",
    "else",
    "nullable",
    "description",
    "title",
    "default",
    "examples",
    "readOnly",
    "writeOnly",
    "deprecated",
    "contentEncoding",
    "contentMediaType",
    "contentSchema",
    "$schema",
    "$id",
    "$comment",
    "$vocabulary",
})

_SCHEMA_STR_KEYWORDS = (
    "description",
    "title",
    "contentEncoding",
    "contentMediaType",
    "$schema",
    "$id",
    "$comment",
)
_SCHEMA_BOOL_KEYWORDS = (
    "uniqueItems",
    "readOnly",
    "writeOnly",
    "deprecated",
    "nullable",
)
_SCHEMA_INT_KEYWORDS = (
    "minLength",
    "maxLength",
    "minItems",
    "maxItems",
    "minProperties",
    "maxProperties",
    "minContains",
    "maxContains",
)
_SCHEMA_SUBSCHEMA_KEYWORDS = (
    "additionalProperties",
    "additionalItems",
    "propertyNames",
    "not",
    "if",
    "then",
    "else",
    "contains",
    "contentSchema",
)


def _safe_diag_token(value: object, *, limit: int = 48, empty_label: str = "<empty>") -> str:
    """清理控制字符与换行并截断长度，仅用于本地结构化诊断定位。"""
    if not isinstance(value, str):
        return "<non-str>"
    cleaned = "".join(
        ch if (ch.isprintable() and ch not in "\r\n\t") else " "
        for ch in value
    ).strip()
    if not cleaned:
        return empty_label
    return cleaned[:limit] + ("..." if len(cleaned) > limit else "")


def _safe_diag_path(segments: tuple[str, ...]) -> str:
    """将 schema 路径片段格式化为脱敏诊断定位串。"""
    if not segments:
        return ""
    kept = [_safe_diag_token(seg, limit=40) for seg in segments[:8]]
    suffix = ".~" if len(segments) > 8 else ""
    return " @ " + ".".join(kept) + suffix


def _schema_error(message: str, reason: str, path: tuple[str, ...] = ()) -> AgyError:
    """构造附带内部诊断原因的 TOOL_SCHEMA 异常。"""
    exc = AgyError("TOOL_SCHEMA", message)
    exc._diag_reason = f"{reason}{_safe_diag_path(path)}"
    return exc


def _validate_schema_node(
    schema,
    depth: int = 0,
    path: tuple[str, ...] = (),
    dialect: str = "draft2020-12",
    format_assertion: bool = False,
) -> None:
    if depth > 32:
        raise _schema_error("工具 schema 无效或嵌套过深。", "max_depth_exceeded", path)
    if depth == 0:
        if not isinstance(schema, dict):
            raise _schema_error("工具 schema 无效或嵌套过深。", "invalid_schema_type", path)
        validate_json(schema, "TOOL_SCHEMA")
    elif type(schema) is bool:
        return
    elif not isinstance(schema, dict):
        raise _schema_error("工具 schema 无效或嵌套过深。", "invalid_schema_type", path)

    unsupported = sorted(set(schema) - _ALLOWED_SCHEMA_KEYWORDS)
    if unsupported:
        shown = ",".join(_safe_diag_token(k, limit=40) for k in unsupported[:3])
        if len(unsupported) > 3:
            shown += f",+{len(unsupported) - 3}"
        raise _schema_error(
            "工具 schema 含未支持的验证约束。",
            f"unsupported_keyword={shown}",
            path,
        )

    for key in _SCHEMA_STR_KEYWORDS:
        if key in schema and not isinstance(schema[key], str):
            raise _schema_error("工具 schema 文本字段无效。", f"invalid_{key}", path)

    if "$vocabulary" in schema:
        vocab = schema["$vocabulary"]
        if not isinstance(vocab, dict) or any(
            not isinstance(k, str) or type(v) is not bool for k, v in vocab.items()
        ):
            raise _schema_error("工具 schema $vocabulary 无效。", "invalid_vocabulary", path)

    dialect, format_assertion = detect_dialect(schema, dialect, format_assertion)

    if "type" in schema:
        raw_type = schema["type"]
        if isinstance(raw_type, list):
            if not raw_type or any(
                not isinstance(t, str) or t not in _VALID_SCHEMA_TYPES for t in raw_type
            ):
                raise _schema_error("工具 schema 类型无效。", "invalid_type", path)
        elif not isinstance(raw_type, str) or raw_type not in _VALID_SCHEMA_TYPES:
            raise _schema_error("工具 schema 类型无效。", "invalid_type", path)

    props = schema.get("properties", {})
    if not isinstance(props, dict) or any(not isinstance(k, str) for k in props):
        raise _schema_error("工具属性无效。", "invalid_properties", path)
    for key, child in props.items():
        _validate_schema_node(child, depth + 1, (*path, "properties", key), dialect, format_assertion)

    if "patternProperties" in schema:
        pat_props = schema["patternProperties"]
        if not isinstance(pat_props, dict) or any(not isinstance(k, str) for k in pat_props):
            raise _schema_error("工具正则属性无效。", "invalid_pattern_properties", path)
        for pat, child in pat_props.items():
            try:
                compile_ecma_regex(pat)
            except RegexSchemaError as exc:
                raise _schema_error("工具 schema 正则属性无效。", exc.code, (*path, "patternProperties")) from None
            _validate_schema_node(child, depth + 1, (*path, "patternProperties"), dialect, format_assertion)

    required = schema.get("required", [])
    if not isinstance(required, list) or any(not isinstance(k, str) for k in required):
        raise _schema_error("工具必填属性无效。", "invalid_required", path)

    if "dependentRequired" in schema:
        dep_req = schema["dependentRequired"]
        if not isinstance(dep_req, dict) or any(
            not isinstance(k, str) or not isinstance(v, list) or any(not isinstance(x, str) for x in v)
            for k, v in dep_req.items()
        ):
            raise _schema_error("工具依赖必填属性无效。", "invalid_dependentRequired", path)

    if "dependentSchemas" in schema:
        dep_schemas = schema["dependentSchemas"]
        if not isinstance(dep_schemas, dict) or any(not isinstance(k, str) for k in dep_schemas):
            raise _schema_error("工具依赖 schema 无效。", "invalid_dependentSchemas", path)
        for key, child in dep_schemas.items():
            _validate_schema_node(child, depth + 1, (*path, "dependentSchemas", key), dialect, format_assertion)

    if "dependencies" in schema:
        deps = schema["dependencies"]
        if not isinstance(deps, dict) or any(not isinstance(k, str) for k in deps):
            raise _schema_error("工具依赖定义无效。", "invalid_dependencies", path)
        for key, dep in deps.items():
            if isinstance(dep, list):
                if any(not isinstance(x, str) for x in dep):
                    raise _schema_error("工具依赖属性列表无效。", "invalid_dependencies", (*path, "dependencies", key))
            else:
                _validate_schema_node(dep, depth + 1, (*path, "dependencies", key), dialect, format_assertion)

    if "items" in schema:
        items_node = schema["items"]
        if isinstance(items_node, list):
            if not items_node:
                raise _schema_error("工具数组元组 schema 无效。", "invalid_items", path)
            for idx, child in enumerate(items_node):
                _validate_schema_node(child, depth + 1, (*path, "items", str(idx)), dialect, format_assertion)
        else:
            _validate_schema_node(items_node, depth + 1, (*path, "items"), dialect, format_assertion)

    if "prefixItems" in schema:
        prefix_items = schema["prefixItems"]
        if not isinstance(prefix_items, list) or not prefix_items:
            raise _schema_error("工具 prefixItems schema 无效。", "invalid_prefixItems", path)
        for idx, child in enumerate(prefix_items):
            _validate_schema_node(child, depth + 1, (*path, "prefixItems", str(idx)), dialect, format_assertion)

    for key in _SCHEMA_SUBSCHEMA_KEYWORDS:
        if key in schema:
            _validate_schema_node(schema[key], depth + 1, (*path, key), dialect, format_assertion)

    for key in ("anyOf", "oneOf", "allOf"):
        if key in schema:
            if not isinstance(schema[key], list) or not schema[key]:
                raise _schema_error("工具组合 schema 无效。", f"invalid_{key}", path)
            for idx, child in enumerate(schema[key]):
                _validate_schema_node(child, depth + 1, (*path, key, str(idx)), dialect, format_assertion)

    for key in _SCHEMA_INT_KEYWORDS:
        if key in schema and (type(schema[key]) is not int or schema[key] < 0):
            raise _schema_error("工具 schema 长度无效。", f"invalid_{key}", path)

    for key in ("minimum", "maximum"):
        if key in schema and (
            type(schema[key]) not in (int, float)
            or (type(schema[key]) is float and not math.isfinite(schema[key]))
        ):
            raise _schema_error("工具 schema 数值无效。", f"invalid_{key}", path)

    for key, bound_key in (("exclusiveMinimum", "minimum"), ("exclusiveMaximum", "maximum")):
        if key in schema:
            val = schema[key]
            if dialect == "draft-04":
                if type(val) is not bool or bound_key not in schema:
                    raise _schema_error("工具 schema 数值无效。", f"invalid_{key}", path)
            elif type(val) not in (int, float) or (type(val) is float and not math.isfinite(val)):
                raise _schema_error("工具 schema 数值无效。", f"invalid_{key}", path)

    if "multipleOf" in schema:
        mult = schema["multipleOf"]
        if type(mult) not in (int, float) or (type(mult) is float and not math.isfinite(mult)) or mult <= 0:
            raise _schema_error("工具 schema multipleOf 无效。", "invalid_multipleOf", path)

    if "pattern" in schema:
        pat = schema["pattern"]
        if not isinstance(pat, str):
            raise _schema_error("工具 schema pattern 无效。", "invalid_pattern", path)
        try:
            compile_ecma_regex(pat)
        except RegexSchemaError as exc:
            raise _schema_error("工具 schema pattern 无效或存在 ReDoS 风险。", exc.code, (*path, "pattern")) from None

    if "format" in schema:
        fmt = schema["format"]
        if (
            not isinstance(fmt, str)
            or not (0 < len(fmt) <= MAX_FORMAT_NAME_LENGTH)
            or any(not ch.isprintable() or ch in "\r\n\t" for ch in fmt)
        ):
            raise _schema_error("工具 schema format 无效。", "invalid_format", (*path, "format"))

    if "enum" in schema and (
        not isinstance(schema["enum"], list) or not schema["enum"]
    ):
        raise _schema_error("工具 schema 枚举无效。", "invalid_enum", path)

    if "examples" in schema and not isinstance(schema["examples"], list):
        raise _schema_error("工具 schema examples 无效。", "invalid_examples", path)

    for key in _SCHEMA_BOOL_KEYWORDS:
        if key in schema and type(schema[key]) is not bool:
            raise _schema_error(f"工具 schema {key} 无效。", f"invalid_{key}", path)


def validate_schema(schema, depth=0):
    """对标准库校验器无法执行的关键字执行默认拒绝（fail closed）。"""
    _validate_schema_node(schema, depth=depth)


def _schema_key(value):
    """仅用于 schema 的 JSON 等价关系，历史指纹仍使用原序列化。"""
    if isinstance(value, dict):
        return (dict, frozenset((k, _schema_key(v)) for k, v in value.items()))
    if isinstance(value, list):
        return (list, tuple(map(_schema_key, value)))
    if type(value) in (float, int):
        return (int, value)
    return (type(value), value)


def _validate_node(
    value,
    schema,
    depth: int,
    dialect: str,
    format_assertion: bool,
    budget: list[int],
) -> None:
    def invalid():
        raise AgyError("TOOL_ARGUMENTS", "工具参数不满足完整 schema。")

    if depth > 32:
        invalid()
    if depth == 0:
        validate_json(value, "TOOL_ARGUMENTS")
    if type(schema) is bool:
        if not schema:
            invalid()
        return
    if not isinstance(schema, dict):
        invalid()

    dialect, format_assertion = detect_dialect(schema, dialect, format_assertion)

    matches = {
        "object": isinstance(value, dict),
        "array": isinstance(value, list),
        "string": isinstance(value, str),
        "integer": type(value) is int or (type(value) is float and value.is_integer()),
        "number": type(value) is int or (type(value) is float and math.isfinite(value)),
        "boolean": type(value) is bool,
        "null": value is None,
    }
    types = schema.get("type", [])
    types = types if isinstance(types, list) else [types]
    if types and schema.get("nullable") is True and "null" not in types:
        types = [*types, "null"]
    if types and not any(matches.get(t, False) for t in types):
        invalid()
    if "enum" in schema and _schema_key(value) not in map(_schema_key, schema["enum"]):
        invalid()
    if "const" in schema and _schema_key(value) != _schema_key(schema["const"]):
        invalid()
    for keyword in ("anyOf", "oneOf", "allOf"):
        if keyword not in schema:
            continue
        successes = 0
        for child in schema[keyword]:
            try:
                _validate_node(value, child, depth + 1, dialect, format_assertion, budget)
                successes += 1
            except AgyError:
                pass
        if (
            (keyword == "anyOf" and not successes)
            or (keyword == "oneOf" and successes != 1)
            or (keyword == "allOf" and successes != len(schema[keyword]))
        ):
            invalid()
    if "not" in schema:
        passed_sub = False
        try:
            _validate_node(value, schema["not"], depth + 1, dialect, format_assertion, budget)
            passed_sub = True
        except AgyError:
            pass
        if passed_sub:
            invalid()
    if "if" in schema:
        cond_ok = False
        try:
            _validate_node(value, schema["if"], depth + 1, dialect, format_assertion, budget)
            cond_ok = True
        except AgyError:
            pass
        if cond_ok and "then" in schema:
            _validate_node(value, schema["then"], depth + 1, dialect, format_assertion, budget)
        elif not cond_ok and "else" in schema:
            _validate_node(value, schema["else"], depth + 1, dialect, format_assertion, budget)

    if isinstance(value, dict):
        if not set(schema.get("required", [])) <= value.keys():
            invalid()
        for req_key, req_list in schema.get("dependentRequired", {}).items():
            if req_key in value and not set(req_list) <= value.keys():
                invalid()
        for dep_key, dep_schema in schema.get("dependentSchemas", {}).items():
            if dep_key in value:
                _validate_node(value, dep_schema, depth + 1, dialect, format_assertion, budget)
        for dep_key, dep_val in schema.get("dependencies", {}).items():
            if dep_key in value:
                if isinstance(dep_val, list):
                    if not set(dep_val) <= value.keys():
                        invalid()
                else:
                    _validate_node(value, dep_val, depth + 1, dialect, format_assertion, budget)
        if "propertyNames" in schema:
            prop_names_schema = schema["propertyNames"]
            for key in value:
                _validate_node(key, prop_names_schema, depth + 1, dialect, format_assertion, budget)
        props = schema.get("properties", {})
        pat_props = schema.get("patternProperties", {})
        compiled_pat_props = [
            (compile_ecma_regex(pat), sub) for pat, sub in pat_props.items()
        ] if pat_props else ()
        addl = schema.get("additionalProperties", True)
        for key, item in value.items():
            matched_prop = False
            if key in props:
                _validate_node(item, props[key], depth + 1, dialect, format_assertion, budget)
                matched_prop = True
            for pat_rx, sub in compiled_pat_props:
                if pat_rx.search(key, budget):
                    _validate_node(item, sub, depth + 1, dialect, format_assertion, budget)
                    matched_prop = True
            if not matched_prop:
                if addl is False:
                    invalid()
                elif isinstance(addl, dict):
                    _validate_node(item, addl, depth + 1, dialect, format_assertion, budget)
        low, high = "minProperties", "maxProperties"
    elif isinstance(value, list):
        if "prefixItems" in schema:
            prefix = schema["prefixItems"]
            rest_schema = schema.get("items", True)
            for idx, item in enumerate(value):
                target_schema = prefix[idx] if idx < len(prefix) else rest_schema
                _validate_node(item, target_schema, depth + 1, dialect, format_assertion, budget)
        elif isinstance(schema.get("items"), list):
            tuple_items = schema["items"]
            addl_items = schema.get("additionalItems", True)
            for idx, item in enumerate(value):
                target_schema = tuple_items[idx] if idx < len(tuple_items) else addl_items
                _validate_node(item, target_schema, depth + 1, dialect, format_assertion, budget)
        else:
            item_schema = schema.get("items", True)
            for item in value:
                _validate_node(item, item_schema, depth + 1, dialect, format_assertion, budget)
        if "contains" in schema:
            contains_schema = schema["contains"]
            hits = 0
            for item in value:
                try:
                    _validate_node(item, contains_schema, depth + 1, dialect, format_assertion, budget)
                    hits += 1
                except AgyError:
                    pass
            min_contains = schema.get("minContains", 1)
            max_contains = schema.get("maxContains", float("inf"))
            if hits < min_contains or hits > max_contains:
                invalid()
        if schema.get("uniqueItems") and len(set(map(_schema_key, value))) != len(value):
            invalid()
        low, high = "minItems", "maxItems"
    elif isinstance(value, str):
        if "pattern" in schema:
            try:
                compiled = compile_ecma_regex(schema["pattern"])
            except RegexSchemaError:
                invalid()
            if not compiled.search(value, budget):
                invalid()
        if "format" in schema and not validate_format_value(
            value, schema["format"], format_assertion=format_assertion
        ):
            invalid()
        low, high = "minLength", "maxLength"
    else:
        low = high = None
    if low and (
        len(value) < schema.get(low, 0) or len(value) > schema.get(high, float("inf"))
    ):
        invalid()
    if type(value) in (int, float):
        if (
            (type(value) is float and not math.isfinite(value))
            or value < schema.get("minimum", -float("inf"))
            or value > schema.get("maximum", float("inf"))
        ):
            invalid()
        if dialect == "draft-04":
            if schema.get("exclusiveMinimum") is True and value <= schema["minimum"]:
                invalid()
            if schema.get("exclusiveMaximum") is True and value >= schema["maximum"]:
                invalid()
        else:
            if (
                value <= schema.get("exclusiveMinimum", -float("inf"))
                or value >= schema.get("exclusiveMaximum", float("inf"))
            ):
                invalid()
        if "multipleOf" in schema:
            divisor = schema["multipleOf"]
            val_frac = Fraction(value) if type(value) is int else Fraction(str(value))
            div_frac = Fraction(divisor) if type(divisor) is int else Fraction(str(divisor))
            if (val_frac / div_frac).denominator != 1:
                invalid()


def validate(value, schema, depth=0):
    """按宿主原始 JSON Schema 校验工具调用参数并执行正则预算控制。"""
    try:
        _validate_node(
            value,
            schema,
            depth=depth,
            dialect="draft2020-12",
            format_assertion=False,
            budget=[MAX_REGEX_WORK_UNITS],
        )
    except RegexBudgetError:
        raise AgyError("TOOL_ARGUMENTS", "工具参数正则校验超过资源预算。") from None
