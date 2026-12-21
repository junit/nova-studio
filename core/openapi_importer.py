"""OpenAPI 3.0/3.1 specification parser, schema flattener, and risk classifier."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import yaml

from .agent.constants import HIGH_RISK_API_KEYWORDS
from .agent.risk import (
    _COMPOUND_DESTRUCTIVE_VERBS,
    _DESTRUCTIVE_VERBS,
    _tokenize_identifier,
)
from .extensions.network import origin
from .protocols import CompiledHttpRequest, ExecutionContext, GuardedHttpTransport
from .runtime_context import AuthScope, runtime_auth_scope

MAX_OPENAPI_SPEC_BYTES = 5 * 1024 * 1024
MAX_OPENAPI_ENDPOINTS = 500
RESERVED_SERVICE_IDS = frozenset({"im", "tim", "live", "trtc", "vod", "cvm"})
SUPPORTED_HTTP_METHODS = ("get", "post", "put", "patch", "delete", "head", "options")

_MAX_REF_DEPTH = 12
_MAX_FIELD_DEPTH = 7
_SERVICE_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
_CONSTRAINT_KEYS = (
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
    "multipleOf",
)


def slugify_service_id(raw: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "_", str(raw or "").strip().lower()).strip("_-")
    if not cleaned:
        raise ValueError("服务标识 (service_id) 不能为空，且只能包含小写字母、数字、下划线或连字符")
    if not cleaned[0].isalpha():
        cleaned = f"svc_{cleaned}"
    cleaned = cleaned[:32].rstrip("_-")
    if not _SERVICE_ID_RE.match(cleaned):
        raise ValueError("服务标识格式无效，需为 2-32 位小写字母/数字/下划线/连字符")
    if cleaned in RESERVED_SERVICE_IDS:
        raise ValueError(f"服务标识 '{cleaned}' 为系统保留名称，请换一个内部服务标识")
    return cleaned


def validate_base_url(raw_url: str) -> str:
    url = str(raw_url or "").strip().rstrip("/")
    if not url:
        raise ValueError("请在 Base URL 中提供完整的 http:// 或 https:// 服务地址")
    origin(url)
    parsed = urlsplit(url)
    clean_path = parsed.path.rstrip("/")
    return urlunsplit((parsed.scheme, parsed.netloc, clean_path, "", ""))


def parse_spec_text(raw_text: str) -> dict[str, Any]:
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise ValueError("OpenAPI 文档内容不能为空")
    encoded = raw_text.encode("utf-8")
    if len(encoded) > MAX_OPENAPI_SPEC_BYTES:
        raise ValueError(f"OpenAPI 文档大小不能超过 {MAX_OPENAPI_SPEC_BYTES // (1024 * 1024)} MiB")

    parsed: Any = None
    stripped = raw_text.lstrip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            parsed = None

    if parsed is None:
        try:
            parsed = yaml.safe_load(raw_text)
        except yaml.YAMLError as exc:
            raise ValueError(f"OpenAPI JSON/YAML 解析失败: {exc}") from exc

    if not isinstance(parsed, dict):
        raise ValueError("OpenAPI 文档根节点必须是 JSON/YAML 对象")

    if "swagger" in parsed and "openapi" not in parsed:
        raise ValueError("当前仅支持 OpenAPI 3.0/3.1 规范，请先将 Swagger 2.0 转换为 OpenAPI 3.0 后导入")

    version = str(parsed.get("openapi") or "").strip()
    if not version.startswith("3."):
        raise ValueError(f"不支持的 OpenAPI 版本 '{version or 'unknown'}'，仅支持 3.0/3.1")
    return parsed


def fetch_openapi_spec(
    spec_url: str,
    *,
    scope: AuthScope | None = None,
    timeout: float = 15.0,
) -> str:
    clean_url = str(spec_url or "").strip()
    origin(clean_url)
    active_scope = scope or runtime_auth_scope.get()
    ctx = ExecutionContext(auth_scope=active_scope)
    raw_resp = GuardedHttpTransport().send(
        CompiledHttpRequest(
            method="GET",
            base_and_path=clean_url,
            headers={"Accept": "application/json, application/yaml, text/yaml, */*"},
        ),
        timeout=timeout,
        ctx=ctx,
        max_response_bytes=MAX_OPENAPI_SPEC_BYTES,
    )
    if raw_resp.status_code < 200 or raw_resp.status_code >= 300:
        raise ValueError(f"拉取 OpenAPI 文档失败: HTTP {raw_resp.status_code}")
    return raw_resp.body.decode("utf-8", errors="replace")


def _lookup_json_pointer(doc: dict[str, Any], ref: str) -> Any:
    if not ref.startswith("#/"):
        raise ValueError(f"安全策略禁止引用外部 $ref 地址: {ref}")
    current: Any = doc
    for raw_part in ref[2:].split("/"):
        part = raw_part.replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            raise ValueError(f"无法解析 OpenAPI 本地引用: {ref}")
    return current


def _resolve_ref(
    doc: dict[str, Any],
    node: Any,
    *,
    depth: int = 0,
    seen: frozenset[str] = frozenset(),
) -> Any:
    if not isinstance(node, dict) or "$ref" not in node:
        return node
    if depth >= _MAX_REF_DEPTH:
        return {}
    ref = str(node["$ref"]).strip()
    if not ref.startswith("#/"):
        raise ValueError(f"安全策略禁止引用外部 $ref 地址: {ref}")
    if ref in seen:
        return {}
    target = _lookup_json_pointer(doc, ref)
    if isinstance(target, dict):
        siblings = {k: v for k, v in node.items() if k != "$ref"}
        merged = {**target, **siblings} if siblings else dict(target)
        return _resolve_ref(doc, merged, depth=depth + 1, seen=seen | {ref})
    return target


def _resolve_schema(
    doc: dict[str, Any],
    schema: Any,
    *,
    depth: int = 0,
    seen: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    resolved = _resolve_ref(doc, schema, depth=depth, seen=seen)
    if not isinstance(resolved, dict):
        return {}
    if depth >= _MAX_REF_DEPTH:
        return resolved

    all_of = resolved.get("allOf")
    if isinstance(all_of, list) and all_of:
        combined_props: dict[str, Any] = dict(resolved.get("properties") or {})
        combined_req: list[str] = list(resolved.get("required") or [])
        base_copy = {k: v for k, v in resolved.items() if k != "allOf"}
        for sub in all_of:
            sub_resolved = _resolve_schema(doc, sub, depth=depth + 1, seen=seen)
            if isinstance(sub_resolved.get("properties"), dict):
                combined_props.update(sub_resolved["properties"])
            if isinstance(sub_resolved.get("required"), list):
                for item in sub_resolved["required"]:
                    if item not in combined_req:
                        combined_req.append(str(item))
            if not base_copy.get("type") and sub_resolved.get("type"):
                base_copy["type"] = sub_resolved["type"]
        if combined_props:
            base_copy["type"] = "object"
            base_copy["properties"] = combined_props
        if combined_req:
            base_copy["required"] = combined_req
        return base_copy

    for composite_key in ("oneOf", "anyOf"):
        variants = resolved.get(composite_key)
        if isinstance(variants, list) and variants and not resolved.get("properties") and not resolved.get("type"):
            chosen_variant = variants[0]
            for cand in variants:
                if not _is_null_only_schema(doc, cand, seen=seen):
                    chosen_variant = cand
                    break
            first = _resolve_schema(doc, chosen_variant, depth=depth + 1, seen=seen)
            return {**first, **{k: v for k, v in resolved.items() if k != composite_key}}
    return resolved


def _map_schema_type(schema: dict[str, Any]) -> str:
    raw_type = schema.get("type")
    if isinstance(raw_type, list):
        non_null = [t for t in raw_type if t != "null"]
        raw_type = non_null[0] if non_null else "string"
    t = str(raw_type or "").lower()
    if t in {"integer", "number"}:
        return "number"
    if t == "boolean":
        return "boolean"
    if t == "array":
        return "list"
    if t == "object" or isinstance(schema.get("properties"), dict):
        return "json"
    return "string"


def _is_nullable_schema(schema: dict[str, Any]) -> bool:
    if schema.get("nullable") is True:
        return True
    raw_type = schema.get("type")
    if isinstance(raw_type, list) and "null" in raw_type:
        return True
    return False


def _is_null_only_schema(doc: dict[str, Any], schema: Any, seen: frozenset[str] = frozenset()) -> bool:
    if not isinstance(schema, dict):
        return False
    res = _resolve_ref(doc, schema, seen=seen)
    if not isinstance(res, dict):
        return False
    t = res.get("type")
    if t == "null":
        return True
    if t == ["null"]:
        return True
    enum_vals = res.get("enum")
    if isinstance(enum_vals, list) and enum_vals == [None]:
        return True
    return False


def _extract_constraints(schema: dict[str, Any]) -> dict[str, Any] | None:
    out: dict[str, Any] = {}
    for key in _CONSTRAINT_KEYS:
        val = schema.get(key)
        if val is not None:
            out[key] = val
    return out or None


def _extract_discriminator(schema: dict[str, Any]) -> dict[str, Any] | None:
    disc = schema.get("discriminator")
    if not isinstance(disc, dict):
        return None
    prop_name = str(disc.get("propertyName") or "").strip()
    if not prop_name:
        return None
    out: dict[str, Any] = {"property_name": prop_name}
    raw_mapping = disc.get("mapping")
    if isinstance(raw_mapping, dict) and raw_mapping:
        out["mapping"] = {str(k): str(v) for k, v in raw_mapping.items()}
    return out


def _variant_title(raw_branch: Any, resolved_branch: dict[str, Any], idx: int) -> str:
    explicit = str(resolved_branch.get("title") or "").strip()
    if explicit:
        return explicit
    if isinstance(raw_branch, dict) and isinstance(raw_branch.get("$ref"), str):
        ref_name = raw_branch["$ref"].rstrip("/").split("/")[-1].strip()
        if ref_name:
            return ref_name
    mapped = _map_schema_type(resolved_branch)
    return f"方案 {idx + 1} ({mapped})"


def _resolve_ref_with_seen(
    doc: dict[str, Any],
    node: Any,
    *,
    depth: int = 0,
    seen: frozenset[str] = frozenset(),
) -> tuple[Any, frozenset[str]]:
    if not isinstance(node, dict) or "$ref" not in node:
        return node, seen
    if depth >= _MAX_REF_DEPTH:
        return {}, seen
    ref = str(node["$ref"]).strip()
    if not ref.startswith("#/"):
        raise ValueError(f"安全策略禁止引用外部 $ref 地址: {ref}")
    if ref in seen:
        return {}, seen
    target = _lookup_json_pointer(doc, ref)
    if isinstance(target, dict):
        siblings = {k: v for k, v in node.items() if k != "$ref"}
        merged = {**target, **siblings} if siblings else dict(target)
        return _resolve_ref_with_seen(doc, merged, depth=depth + 1, seen=seen | {ref})
    return target, seen | {ref}


def _extract_variants(
    doc: dict[str, Any],
    raw_schema: Any,
    *,
    depth: int = 0,
    location: str = "body",
    include_read_only: bool = True,
    seen: frozenset[str] = frozenset(),
) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None, bool]:
    """Return (variants, discriminator, saw_null_branch) for oneOf/anyOf schemas."""
    if not isinstance(raw_schema, dict) or depth >= _MAX_FIELD_DEPTH:
        return None, None, False
    ref_resolved, next_seen = _resolve_ref_with_seen(doc, raw_schema, seen=seen)
    if not isinstance(ref_resolved, dict):
        return None, None, False

    raw_branches: list[Any] | None = None
    for key in ("oneOf", "anyOf"):
        cand = ref_resolved.get(key)
        if isinstance(cand, list) and cand:
            raw_branches = cand
            break
    if not raw_branches:
        return None, None, False

    saw_null = False
    non_null_branches: list[Any] = []
    for branch in raw_branches:
        if _is_null_only_schema(doc, branch, seen=next_seen):
            saw_null = True
        else:
            non_null_branches.append(branch)

    disc = _extract_discriminator(ref_resolved)
    if len(non_null_branches) < 2:
        return None, disc, saw_null

    variants: list[dict[str, Any]] = []
    for idx, raw_branch in enumerate(non_null_branches[:20]):
        b_ref, b_seen = _resolve_ref_with_seen(doc, raw_branch, seen=next_seen)
        if not isinstance(b_ref, dict):
            continue
        b_res = _resolve_schema(doc, b_ref, seen=b_seen)
        v_type = _map_schema_type(b_res)
        v_dict: dict[str, Any] = {
            "title": _variant_title(raw_branch, b_res, idx),
            "type": v_type,
        }
        v_fmt = str(b_res.get("format") or "").strip()
        if v_fmt:
            v_dict["format"] = v_fmt
        v_enum = _extract_enum_values(doc, b_res)
        if v_enum:
            v_dict["enum"] = v_enum
        if _is_nullable_schema(b_res):
            v_dict["nullable"] = True
        v_constraints = _extract_constraints(b_res)
        if v_constraints:
            v_dict["constraints"] = v_constraints
        if b_res.get("description"):
            v_dict["description"] = str(b_res["description"]).strip()
        if v_type == "json" and depth + 1 < _MAX_FIELD_DEPTH:
            v_fields = _schema_to_fields(
                doc,
                b_res,
                depth=depth + 1,
                location=location,
                include_read_only=include_read_only,
                seen=b_seen,
            )
            if v_fields:
                v_dict["fields"] = v_fields
            v_ap = _extract_additional_properties(
                doc,
                b_res,
                depth=depth + 1,
                location=location,
                include_read_only=include_read_only,
                seen=b_seen,
            )
            if v_ap is not None:
                v_dict["additional_properties"] = v_ap
        elif v_type == "list" and isinstance(b_res.get("items"), dict) and depth + 1 < _MAX_FIELD_DEPTH:
            v_item = _extract_item_schema(
                doc,
                b_res["items"],
                name_hint=v_dict["title"],
                depth=depth + 1,
                location=location,
                include_read_only=include_read_only,
                seen=b_seen,
            )
            if v_item is not None:
                v_dict["item_schema"] = v_item
        v_dict["sample"] = _sample_value_for_schema(
            doc,
            b_res,
            v_dict["title"],
            depth=depth + 1,
            include_read_only=include_read_only,
            seen=b_seen,
        )
        variants.append(v_dict)

    return (variants if len(variants) >= 2 else None), disc, saw_null


def _extract_additional_properties(
    doc: dict[str, Any],
    schema: dict[str, Any],
    *,
    depth: int = 0,
    location: str = "body",
    include_read_only: bool = True,
    seen: frozenset[str] = frozenset(),
) -> bool | dict[str, Any] | None:
    ap = schema.get("additionalProperties")
    if ap is True:
        return True
    if not isinstance(ap, dict) or depth >= _MAX_FIELD_DEPTH:
        return None
    ap_ref, ap_seen = _resolve_ref_with_seen(doc, ap, seen=seen)
    if not isinstance(ap_ref, dict):
        return True
    ap_res = _resolve_schema(doc, ap_ref, seen=ap_seen)
    ap_type = _map_schema_type(ap_res)
    out: dict[str, Any] = {"type": ap_type}
    ap_fmt = str(ap_res.get("format") or "").strip()
    if ap_fmt:
        out["format"] = ap_fmt
    ap_enum = _extract_enum_values(doc, ap_res)
    if ap_enum:
        out["enum"] = ap_enum
    if _is_nullable_schema(ap_res):
        out["nullable"] = True
    ap_constraints = _extract_constraints(ap_res)
    if ap_constraints:
        out["constraints"] = ap_constraints
    ap_variants, ap_disc, ap_saw_null = _extract_variants(
        doc,
        ap,
        depth=depth + 1,
        location=location,
        include_read_only=include_read_only,
        seen=ap_seen,
    )
    if ap_saw_null:
        out["nullable"] = True
    if ap_variants:
        out["variants"] = ap_variants
    if ap_disc:
        out["discriminator"] = ap_disc
    if ap_type == "json" and isinstance(ap_res.get("properties"), dict) and depth + 1 < _MAX_FIELD_DEPTH:
        out["sub_fields"] = _schema_to_fields(
            doc,
            ap_res,
            depth=depth + 1,
            location=location,
            include_read_only=include_read_only,
            seen=ap_seen,
        )
    if ap_type == "json" and ap_res.get("additionalProperties") is not None and depth + 1 < _MAX_FIELD_DEPTH:
        nested_ap = _extract_additional_properties(
            doc,
            ap_res,
            depth=depth + 1,
            location=location,
            include_read_only=include_read_only,
            seen=ap_seen,
        )
        if nested_ap is not None:
            out["additional_properties"] = nested_ap
    elif ap_type == "list" and isinstance(ap_res.get("items"), dict) and depth + 1 < _MAX_FIELD_DEPTH:
        nested_item = _extract_item_schema(
            doc,
            ap_res["items"],
            name_hint="item",
            depth=depth + 1,
            location=location,
            include_read_only=include_read_only,
            seen=ap_seen,
        )
        if nested_item is not None:
            out["item_schema"] = nested_item
    return out


def _extract_item_schema(
    doc: dict[str, Any],
    item_raw: Any,
    *,
    name_hint: str = "item",
    depth: int = 0,
    location: str = "body",
    include_read_only: bool = True,
    seen: frozenset[str] = frozenset(),
) -> dict[str, Any] | None:
    if not isinstance(item_raw, dict) or depth >= _MAX_FIELD_DEPTH:
        return None
    item_ref, item_seen = _resolve_ref_with_seen(doc, item_raw, seen=seen)
    if not isinstance(item_ref, dict):
        return None
    item_variants, item_disc, item_saw_null = _extract_variants(
        doc,
        item_raw,
        depth=depth,
        location=location,
        include_read_only=include_read_only,
        seen=seen,
    )
    item_res = _resolve_schema(doc, item_ref, seen=item_seen)
    item_type = _map_schema_type(item_res)
    out: dict[str, Any] = {"type": item_type}
    if _is_nullable_schema(item_res) or item_saw_null:
        out["nullable"] = True
    item_fmt = str(item_res.get("format") or "").strip()
    if item_fmt:
        out["format"] = item_fmt
    item_enum = _extract_enum_values(doc, item_res)
    if item_enum:
        out["enum"] = item_enum
    item_constraints = _extract_constraints(item_res)
    if item_constraints:
        out["constraints"] = item_constraints
    if item_variants:
        out["variants"] = item_variants
    if item_disc:
        out["discriminator"] = item_disc

    if item_type == "json" or isinstance(item_res.get("properties"), dict):
        out["type"] = "json"
        out["struct_name"] = str(item_res.get("title") or name_hint)
        if isinstance(item_res.get("properties"), dict) and depth + 1 <= _MAX_FIELD_DEPTH:
            out["fields"] = _schema_to_fields(
                doc,
                item_res,
                depth=depth + 1,
                location=location,
                include_read_only=include_read_only,
                seen=item_seen,
            )
        nested_ap = _extract_additional_properties(
            doc,
            item_res,
            depth=depth + 1,
            location=location,
            include_read_only=include_read_only,
            seen=item_seen,
        )
        if nested_ap is not None:
            out["additional_properties"] = nested_ap
    elif item_type == "list" and isinstance(item_res.get("items"), dict) and depth + 1 < _MAX_FIELD_DEPTH:
        nested_item = _extract_item_schema(
            doc,
            item_res["items"],
            name_hint=name_hint,
            depth=depth + 1,
            location=location,
            include_read_only=include_read_only,
            seen=item_seen,
        )
        if nested_item is not None:
            out["item_schema"] = nested_item
    return out


def _sample_value_for_schema(
    doc: dict[str, Any],
    schema: dict[str, Any],
    name_hint: str = "",
    *,
    depth: int = 0,
    include_read_only: bool = True,
    seen: frozenset[str] = frozenset(),
) -> Any:
    if depth >= _MAX_FIELD_DEPTH:
        return ""
    ref_node, next_seen = _resolve_ref_with_seen(doc, schema, seen=seen)
    if not isinstance(ref_node, dict):
        return name_hint or "string"
    resolved = _resolve_schema(doc, ref_node, seen=next_seen)
    if "example" in resolved and resolved["example"] is not None:
        return resolved["example"]
    if "default" in resolved and resolved["default"] is not None:
        return resolved["default"]
    enum_vals = resolved.get("enum")
    if isinstance(enum_vals, list) and enum_vals:
        return enum_vals[0]

    mapped = _map_schema_type(resolved)
    if mapped == "number":
        return 0 if resolved.get("type") == "integer" else 0.0
    if mapped == "boolean":
        return False
    if mapped == "list":
        item_schema = resolved.get("items")
        if isinstance(item_schema, dict):
            return [
                _sample_value_for_schema(
                    doc,
                    item_schema,
                    name_hint,
                    depth=depth + 1,
                    include_read_only=include_read_only,
                    seen=next_seen,
                )
            ]
        return []
    if mapped == "json":
        props = resolved.get("properties")
        if isinstance(props, dict):
            out: dict[str, Any] = {}
            for k, v in list(props.items())[:16]:
                if not isinstance(v, dict):
                    continue
                if not include_read_only:
                    v_res = _resolve_schema(doc, v, seen=next_seen)
                    if v_res.get("readOnly") is True:
                        continue
                out[str(k)] = _sample_value_for_schema(
                    doc,
                    v,
                    str(k),
                    depth=depth + 1,
                    include_read_only=include_read_only,
                    seen=next_seen,
                )
            return out
        return {}
    return name_hint or "string"


def _extract_enum_values(doc: dict[str, Any], schema: dict[str, Any]) -> list[Any] | None:
    resolved = _resolve_schema(doc, schema)
    raw_enum = resolved.get("enum")
    if isinstance(raw_enum, list) and raw_enum:
        return list(raw_enum)
    items = resolved.get("items")
    if isinstance(items, dict):
        item_res = _resolve_schema(doc, items)
        item_enum = item_res.get("enum")
        if isinstance(item_enum, list) and item_enum:
            return list(item_enum)
    return None


def _is_binary_schema(schema: dict[str, Any]) -> bool:
    fmt = str(schema.get("format") or "").strip().lower()
    if fmt in {"binary", "byte"}:
        return True
    if schema.get("contentMediaType") and str(schema.get("contentEncoding") or "").lower() in {"", "binary", "base64"}:
        return True
    return False


def _schema_to_fields(
    doc: dict[str, Any],
    schema: dict[str, Any],
    *,
    depth: int = 0,
    location: str = "body",
    include_read_only: bool = True,
    seen: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    resolved = _resolve_schema(doc, schema, seen=seen)
    props = resolved.get("properties")
    if not isinstance(props, dict) or depth >= _MAX_FIELD_DEPTH:
        return []
    required_set = {str(r) for r in (resolved.get("required") or [])}
    fields: list[dict[str, Any]] = []
    for prop_name, prop_raw in props.items():
        if not isinstance(prop_raw, dict):
            continue
        prop_ref, prop_seen = _resolve_ref_with_seen(doc, prop_raw, seen=seen)
        if not isinstance(prop_ref, dict):
            continue
        variants, discriminator, saw_null_branch = _extract_variants(
            doc,
            prop_raw,
            depth=depth,
            location=location,
            include_read_only=include_read_only,
            seen=seen,
        )
        prop_resolved = _resolve_schema(doc, prop_ref, seen=prop_seen)
        is_read_only = bool(prop_resolved.get("readOnly") is True)
        if not include_read_only and is_read_only:
            continue
        is_write_only = bool(prop_resolved.get("writeOnly") is True)
        is_deprecated = bool(prop_resolved.get("deprecated") is True)
        is_nullable = _is_nullable_schema(prop_resolved) or saw_null_branch

        is_binary = _is_binary_schema(prop_resolved)
        field_type = "file" if is_binary else _map_schema_type(prop_resolved)
        desc = str(prop_resolved.get("description") or prop_resolved.get("title") or "").strip()
        example = prop_resolved.get("example")
        placeholder = str(example) if example is not None else ""
        field_dict: dict[str, Any] = {
            "name": str(prop_name),
            "label": str(prop_resolved.get("title") or prop_name),
            "type": field_type,
            "required": str(prop_name) in required_set,
            "default": prop_resolved.get("default"),
            "placeholder": placeholder,
            "help_text": desc,
            "aliases": [],
            "location": location,
        }
        enum_vals = _extract_enum_values(doc, prop_resolved)
        if enum_vals:
            field_dict["enum"] = enum_vals
        prop_fmt = str(prop_resolved.get("format") or "").strip()
        if prop_fmt:
            field_dict["format"] = prop_fmt
        if is_nullable:
            field_dict["nullable"] = True
        if is_read_only:
            field_dict["read_only"] = True
        if is_write_only:
            field_dict["write_only"] = True
        if is_deprecated:
            field_dict["deprecated"] = True
        constraints = _extract_constraints(prop_resolved)
        if constraints:
            field_dict["constraints"] = constraints
        if variants:
            field_dict["variants"] = variants
        if discriminator:
            field_dict["discriminator"] = discriminator

        if field_type == "json" and depth + 1 < _MAX_FIELD_DEPTH:
            if isinstance(prop_resolved.get("properties"), dict):
                field_dict["sub_fields"] = _schema_to_fields(
                    doc,
                    prop_resolved,
                    depth=depth + 1,
                    location=location,
                    include_read_only=include_read_only,
                    seen=prop_seen,
                )
            ap = _extract_additional_properties(
                doc,
                prop_resolved,
                depth=depth + 1,
                location=location,
                include_read_only=include_read_only,
                seen=prop_seen,
            )
            if ap is not None:
                field_dict["additional_properties"] = ap
        elif field_type == "list" and isinstance(prop_resolved.get("items"), dict) and depth + 1 < _MAX_FIELD_DEPTH:
            item_schema = _extract_item_schema(
                doc,
                prop_resolved["items"],
                name_hint=str(prop_name),
                depth=depth + 1,
                location=location,
                include_read_only=include_read_only,
                seen=prop_seen,
            )
            if item_schema is not None:
                field_dict["item_schema"] = item_schema
        fields.append(field_dict)
    return fields


def _expand_server_url_template(server_obj: dict[str, Any]) -> str:
    candidate = str(server_obj.get("url") or "").strip()
    if not candidate:
        return ""
    variables = server_obj.get("variables")
    if isinstance(variables, dict):
        for var_name, var_spec in variables.items():
            if isinstance(var_spec, dict) and var_spec.get("default") is not None:
                candidate = candidate.replace(f"{{{var_name}}}", str(var_spec["default"]))
    return candidate.strip()


def _extract_server_base_url(
    doc: dict[str, Any],
    explicit_base_url: str,
    *,
    spec_url: str = "",
    allow_missing: bool = False,
) -> tuple[str, str]:
    """Resolve OpenAPI base URL; returns (resolved_base_url, relative_server_hint)."""
    if explicit_base_url and explicit_base_url.strip():
        return validate_base_url(explicit_base_url), ""

    clean_spec_url = str(spec_url or "").strip()
    has_http_spec_url = clean_spec_url.startswith(("http://", "https://"))
    relative_hint = ""

    servers = doc.get("servers")
    has_server_candidates = False
    if isinstance(servers, list) and servers:
        for entry in servers:
            if not isinstance(entry, dict):
                continue
            candidate = _expand_server_url_template(entry)
            if not candidate:
                continue
            has_server_candidates = True
            if candidate.startswith(("http://", "https://")):
                try:
                    return validate_base_url(candidate), ""
                except ValueError:
                    continue
            if not relative_hint:
                relative_hint = candidate
            if has_http_spec_url:
                resolved = urljoin(clean_spec_url, candidate)
                if resolved.startswith(("http://", "https://")):
                    try:
                        return validate_base_url(resolved), ""
                    except ValueError:
                        continue

    # Per OpenAPI 3.0 spec, omitted/empty servers defaults to "/" relative to spec location.
    if not has_server_candidates and has_http_spec_url:
        resolved_origin = urljoin(clean_spec_url, "/")
        try:
            return validate_base_url(resolved_origin), ""
        except ValueError:
            pass

    if allow_missing:
        return "", relative_hint
    raise ValueError("OpenAPI 文档未包含完整的 http(s):// servers URL，请手动填写 Base URL")


def _infer_media_body_mode(media_type: str, schema: dict[str, Any]) -> str:
    mt = str(media_type or "").split(";", 1)[0].strip().lower()
    if mt == "application/json" or (mt.startswith("application/") and mt.endswith("+json")):
        return "json"
    if mt == "multipart/form-data":
        return "form-data"
    if mt == "application/x-www-form-urlencoded":
        return "urlencoded"
    if (
        mt == "application/octet-stream"
        or mt.startswith(("image/", "audio/", "video/"))
        or mt in {"application/pdf", "application/zip"}
        or _is_binary_schema(schema)
    ):
        return "binary"
    if mt == "*/*":
        mapped = _map_schema_type(schema)
        if mapped in {"json", "list"}:
            return "json"
        return "raw"
    return "raw"


def _xml_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _sample_to_xml(value: Any, tag: str = "root", *, indent: int = 0) -> str:
    safe_tag = re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(tag or "root")).strip(".-") or "item"
    pad = "  " * indent
    if isinstance(value, dict):
        if not value:
            return f"{pad}<{safe_tag} />"
        children = "\n".join(_sample_to_xml(v, str(k), indent=indent + 1) for k, v in value.items())
        return f"{pad}<{safe_tag}>\n{children}\n{pad}</{safe_tag}>"
    if isinstance(value, list):
        if not value:
            return f"{pad}<{safe_tag} />"
        items_xml = "\n".join(_sample_to_xml(v, "item", indent=indent + 1) for v in value[:3])
        return f"{pad}<{safe_tag}>\n{items_xml}\n{pad}</{safe_tag}>"
    if isinstance(value, bool):
        scalar = "true" if value else "false"
    elif value is None:
        scalar = ""
    else:
        scalar = _xml_escape(str(value))
    return f"{pad}<{safe_tag}>{scalar}</{safe_tag}>"


def _media_priority(media_type: str, body_mode: str) -> int:
    mt = str(media_type or "").lower()
    if mt == "application/json":
        return 0
    if mt.startswith("application/") and mt.endswith("+json"):
        return 1
    if body_mode == "form-data":
        return 2
    if body_mode == "urlencoded":
        return 3
    if body_mode == "binary":
        return 4
    if mt in {"application/xml", "text/xml"} or mt.endswith("+xml"):
        return 5
    if mt.startswith("text/"):
        return 6
    if mt == "*/*":
        return 7
    return 8


def _extract_request_media_types(
    doc: dict[str, Any],
    content: dict[str, Any],
) -> list[dict[str, Any]]:
    if not isinstance(content, dict) or not content:
        return []

    entries: list[tuple[int, int, dict[str, Any]]] = []
    for idx, (raw_mt, media_obj) in enumerate(content.items()):
        if not isinstance(media_obj, dict):
            continue
        mt = str(raw_mt or "").split(";", 1)[0].strip().lower()
        if not mt:
            continue
        raw_schema = media_obj.get("schema")
        root_variants: list[dict[str, Any]] | None = None
        root_disc: dict[str, Any] | None = None
        if isinstance(raw_schema, dict):
            root_variants, root_disc, _ = _extract_variants(
                doc, raw_schema, depth=0, location="body", include_read_only=False
            )
            schema = _resolve_schema(doc, raw_schema)
        else:
            schema = {}
        body_mode = _infer_media_body_mode(mt, schema)
        if body_mode == "binary":
            schema_type = "binary"
        else:
            mapped = _map_schema_type(schema)
            schema_type = "object" if mapped == "json" else ("array" if mapped == "list" else mapped)

        fields: list[dict[str, Any]] = []
        item_schema: dict[str, Any] | None = None
        additional_properties: bool | dict[str, Any] | None = None
        if body_mode in {"json", "form-data", "urlencoded"}:
            if schema_type == "object":
                fields = _schema_to_fields(doc, schema, location="body", include_read_only=False)
                additional_properties = _extract_additional_properties(
                    doc, schema, depth=0, location="body", include_read_only=False
                )
            elif schema_type == "array" and isinstance(schema.get("items"), dict):
                item_schema = _extract_item_schema(
                    doc, schema["items"], name_hint="item", depth=0, location="body", include_read_only=False
                )

        media_example = media_obj.get("example")
        if media_example is None and isinstance(media_obj.get("examples"), dict):
            for ex_obj in media_obj["examples"].values():
                resolved_ex = _resolve_ref(doc, ex_obj)
                if isinstance(resolved_ex, dict) and "value" in resolved_ex:
                    media_example = resolved_ex["value"]
                    break

        sample: Any = None
        if body_mode == "binary":
            sample = None
        elif media_example is not None:
            sample = media_example
        elif schema:
            raw_sample = _sample_value_for_schema(doc, schema, "body", include_read_only=False)
            if body_mode == "raw" and ("xml" in mt) and isinstance(raw_sample, (dict, list)):
                xml_root = str((schema.get("xml") or {}).get("name") or schema.get("title") or "root")
                sample = '<?xml version="1.0" encoding="UTF-8"?>\n' + _sample_to_xml(raw_sample, xml_root)
            else:
                sample = raw_sample

        media_entry: dict[str, Any] = {
            "media_type": mt,
            "body_mode": body_mode,
            "schema_type": schema_type,
            "sample": sample,
            "fields": fields,
        }
        if item_schema is not None:
            media_entry["item_schema"] = item_schema
        if additional_properties is not None:
            media_entry["additional_properties"] = additional_properties
        if root_variants:
            media_entry["variants"] = root_variants
        if root_disc:
            media_entry["discriminator"] = root_disc

        entries.append((_media_priority(mt, body_mode), idx, media_entry))

    entries.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in entries]


def _extract_response_media_types(doc: dict[str, Any], responses: Any) -> list[str]:
    if not isinstance(responses, dict):
        return []
    ordered_codes = sorted(
        responses.keys(),
        key=lambda code: (0 if str(code).startswith("2") else (1 if str(code) == "default" else 2), str(code)),
    )
    media_types: list[str] = []
    seen: set[str] = set()
    for code in ordered_codes:
        resp_obj = _resolve_ref(doc, responses.get(code))
        if not isinstance(resp_obj, dict):
            continue
        content = resp_obj.get("content")
        if not isinstance(content, dict):
            continue
        for raw_mt in content.keys():
            mt = str(raw_mt or "").split(";", 1)[0].strip().lower()
            if mt and mt not in seen:
                seen.add(mt)
                media_types.append(mt)
    return media_types


def _extract_response_specs(doc: dict[str, Any], responses: Any) -> list[dict[str, Any]]:
    if not isinstance(responses, dict):
        return []
    ordered_codes = sorted(
        responses.keys(),
        key=lambda code: (
            0 if str(code).startswith("2") else (1 if str(code) == "default" else 2),
            str(code),
        ),
    )
    specs: list[dict[str, Any]] = []
    for raw_code in ordered_codes[:12]:
        resp_obj = _resolve_ref(doc, responses.get(raw_code))
        if not isinstance(resp_obj, dict):
            continue
        code_str = str(raw_code).strip()
        desc = str(resp_obj.get("description") or "").strip()
        content = resp_obj.get("content")
        media_types: list[str] = []
        primary_schema: dict[str, Any] = {}
        primary_schema_type = ""
        fields: list[dict[str, Any]] = []
        sample: Any = None

        if isinstance(content, dict) and content:
            candidates: list[tuple[int, int, str, dict[str, Any]]] = []
            for idx, (raw_mt, media_obj) in enumerate(content.items()):
                if not isinstance(media_obj, dict):
                    continue
                mt = str(raw_mt or "").split(";", 1)[0].strip().lower()
                if not mt:
                    continue
                media_types.append(mt)
                raw_schema = media_obj.get("schema")
                schema = _resolve_schema(doc, raw_schema) if isinstance(raw_schema, dict) else {}
                body_mode = _infer_media_body_mode(mt, schema)
                candidates.append((_media_priority(mt, body_mode), idx, mt, media_obj))

            if candidates:
                candidates.sort(key=lambda item: (item[0], item[1]))
                _, _, primary_mt, primary_media = candidates[0]
                raw_schema = primary_media.get("schema")
                primary_schema = _resolve_schema(doc, raw_schema) if isinstance(raw_schema, dict) else {}
                mapped = _map_schema_type(primary_schema)
                primary_schema_type = (
                    "object" if mapped == "json" else ("array" if mapped == "list" else mapped)
                )
                if primary_schema_type == "object":
                    fields = _schema_to_fields(doc, primary_schema, location="body")
                elif primary_schema_type == "array":
                    item_schema = _resolve_schema(doc, primary_schema.get("items"))
                    if _map_schema_type(item_schema) == "json":
                        fields = _schema_to_fields(doc, item_schema, location="body")

                media_example = primary_media.get("example")
                if media_example is None and isinstance(primary_media.get("examples"), dict):
                    for ex_obj in primary_media["examples"].values():
                        resolved_ex = _resolve_ref(doc, ex_obj)
                        if isinstance(resolved_ex, dict) and "value" in resolved_ex:
                            media_example = resolved_ex["value"]
                            break
                if media_example is not None:
                    sample = media_example
                elif primary_schema:
                    raw_sample = _sample_value_for_schema(doc, primary_schema, "response")
                    if "xml" in primary_mt and isinstance(raw_sample, (dict, list)):
                        xml_root = str((primary_schema.get("xml") or {}).get("name") or primary_schema.get("title") or "root")
                        sample = '<?xml version="1.0" encoding="UTF-8"?>\n' + _sample_to_xml(raw_sample, xml_root)
                    else:
                        sample = raw_sample

        specs.append(
            {
                "status_code": code_str,
                "description": desc,
                "media_types": media_types,
                "schema_type": primary_schema_type,
                "fields": fields,
                "sample": sample,
            }
        )
    return specs


def _extract_security_schemes(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    components = doc.get("components")
    if not isinstance(components, dict):
        return {}
    raw_schemes = components.get("securitySchemes")
    if not isinstance(raw_schemes, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for name, raw_val in raw_schemes.items():
        scheme_obj = _resolve_ref(doc, raw_val)
        if not isinstance(scheme_obj, dict):
            continue
        out[str(name)] = {
            "name": str(name),
            "type": str(scheme_obj.get("type") or "").strip(),
            "scheme": str(scheme_obj.get("scheme") or "").strip().lower(),
            "in": str(scheme_obj.get("in") or "").strip().lower(),
            "param_name": str(scheme_obj.get("name") or "").strip(),
            "bearer_format": str(scheme_obj.get("bearerFormat") or "").strip(),
            "description": str(scheme_obj.get("description") or "").strip(),
        }
    return out


def _resolve_operation_security(
    op: dict[str, Any],
    doc_security: Any,
    schemes: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    raw_sec = op.get("security") if "security" in op else doc_security
    if not isinstance(raw_sec, list):
        return []
    resolved: list[dict[str, Any]] = []
    seen: set[str] = set()
    for req_obj in raw_sec:
        if not isinstance(req_obj, dict):
            continue
        for scheme_name, scopes in req_obj.items():
            key = str(scheme_name)
            if key in seen:
                continue
            seen.add(key)
            meta = schemes.get(key) or {"name": key, "type": "unknown", "scheme": "", "in": "", "param_name": ""}
            resolved.append(
                {
                    "name": key,
                    "type": meta.get("type", ""),
                    "scheme": meta.get("scheme", ""),
                    "in": meta.get("in", ""),
                    "param_name": meta.get("param_name", ""),
                    "scopes": [str(s) for s in scopes] if isinstance(scopes, list) else [],
                }
            )
    return resolved


def _derive_path_category(path_template: str) -> str:
    for seg in str(path_template or "").split("/"):
        cleaned = seg.strip()
        if cleaned and not (cleaned.startswith("{") and cleaned.endswith("}")):
            return cleaned
    return "默认分组"


def classify_openapi_operation(
    http_method: str,
    operation_id: str,
    path_template: str,
) -> tuple[str, bool, str]:
    """Return (risk_level, is_destructive, access_level) for one OpenAPI endpoint."""
    method = str(http_method or "GET").strip().upper()
    if method == "DELETE":
        return "high", True, "high_risk"
    if method in {"GET", "HEAD", "OPTIONS"}:
        return "low", False, "read"

    tokens = list(_tokenize_identifier(operation_id))
    for seg in str(path_template or "").split("/"):
        cleaned = seg.strip()
        if cleaned and not (cleaned.startswith("{") and cleaned.endswith("}")):
            tokens.extend(_tokenize_identifier(cleaned))

    keywords = {str(k).strip().lower() for k in HIGH_RISK_API_KEYWORDS if str(k).strip()}
    if any(tok in _DESTRUCTIVE_VERBS or tok in keywords for tok in tokens):
        return "high", True, "high_risk"
    if any(
        tok.startswith(verb) or tok.endswith(verb)
        for tok in tokens
        for verb in _COMPOUND_DESTRUCTIVE_VERBS
    ):
        return "high", True, "high_risk"
    return "medium", False, "write"


def _apply_risk_level(item: dict[str, Any], access_level: str) -> None:
    item["access_level"] = access_level
    if access_level == "high_risk":
        item["risk_level"] = "high"
        item["is_destructive"] = True
    elif access_level == "write":
        item["risk_level"] = "medium"
        item["is_destructive"] = False
    else:
        item["risk_level"] = "low"
        item["is_destructive"] = False


def build_openapi_catalog(
    doc: dict[str, Any],
    *,
    service_id: str,
    service_name: str = "",
    base_url: str = "",
    spec_url: str = "",
    allow_missing_base_url: bool = False,
    existing_catalog: list[dict[str, Any]] | None = None,
    risk_overrides: dict[str, str] | None = None,
) -> dict[str, Any]:
    clean_service_id = slugify_service_id(service_id)
    resolved_base_url, server_url_hint = _extract_server_base_url(
        doc,
        base_url,
        spec_url=spec_url,
        allow_missing=allow_missing_base_url,
    )
    info = doc.get("info") if isinstance(doc.get("info"), dict) else {}
    resolved_name = (
        str(service_name or "").strip()
        or str(info.get("title") or "").strip()
        or clean_service_id.upper()
    )
    resolved_short_name = resolved_name[:24]
    resolved_desc = str(info.get("description") or f"通过 OpenAPI 3.0 导入的内部服务：{resolved_name}").strip()
    api_version = str(info.get("version") or "1.0.0").strip()

    paths = doc.get("paths")
    if not isinstance(paths, dict) or not paths:
        raise ValueError("OpenAPI 文档中未定义任何 paths 接口")

    existing_by_id = {
        str(item.get("api_id") or ""): item
        for item in (existing_catalog or [])
        if isinstance(item, dict) and item.get("api_id")
    }
    overrides = dict(risk_overrides or {})

    security_schemes = _extract_security_schemes(doc)
    doc_security = doc.get("security")
    raw_doc_tags = doc.get("tags") if isinstance(doc.get("tags"), list) else []
    tag_descriptions: dict[str, str] = {
        str(t.get("name")).strip(): str(t.get("description") or "").strip()
        for t in raw_doc_tags
        if isinstance(t, dict) and str(t.get("name") or "").strip()
    }

    endpoints: list[dict[str, Any]] = []
    seen_op_ids: set[str] = set()
    preserved_high_risk = 0

    for raw_path, path_item in paths.items():
        if not isinstance(path_item, dict):
            continue
        path_template = "/" + str(raw_path).lstrip("/")
        path_params = path_item.get("parameters") if isinstance(path_item.get("parameters"), list) else []

        for method in SUPPORTED_HTTP_METHODS:
            op = path_item.get(method)
            if not isinstance(op, dict):
                continue
            if len(endpoints) >= MAX_OPENAPI_ENDPOINTS:
                raise ValueError(f"单次导入接口数量超过上限 ({MAX_OPENAPI_ENDPOINTS})")

            raw_op_id = str(op.get("operationId") or "").strip()
            if raw_op_id:
                base_op_id = re.sub(r"[^a-zA-Z0-9_.-]+", "_", raw_op_id).strip("_.") or f"{method}_endpoint"
            else:
                path_slug = re.sub(r"[^a-zA-Z0-9]+", "_", path_template).strip("_") or "root"
                base_op_id = f"{method}_{path_slug}"

            op_id = base_op_id
            suffix = 2
            while op_id.lower() in seen_op_ids:
                op_id = f"{base_op_id}_{suffix}"
                suffix += 1
            seen_op_ids.add(op_id.lower())

            api_id = f"{clean_service_id}_{op_id}"
            raw_tags = [str(t).strip() for t in (op.get("tags") or []) if str(t).strip()]
            tags: list[str] = []
            for raw_tag in raw_tags:
                if "/" in raw_tag:
                    parts = [seg.strip() for seg in raw_tag.split("/") if seg.strip()]
                    tags.extend(parts)
                else:
                    tags.append(raw_tag)
            if len(tags) >= 2:
                category = tags[0]
                subcategory = tags[1]
                tree_path = tags[:3]
            elif len(tags) == 1:
                category = tags[0]
                subcategory = ""
                tree_path = [tags[0]]
            else:
                category = _derive_path_category(path_template)
                subcategory = ""
                tree_path = [category]
            summary = str(op.get("summary") or op_id).strip()
            description = str(op.get("description") or op.get("summary") or "").strip()

            # Merge path-level and operation-level parameters (operation wins by (in, name))
            merged_params: dict[tuple[str, str], dict[str, Any]] = {}
            for raw_param in [*path_params, *(op.get("parameters") or [])]:
                resolved_p = _resolve_ref(doc, raw_param)
                if not isinstance(resolved_p, dict):
                    continue
                p_name = str(resolved_p.get("name") or "").strip()
                p_in = str(resolved_p.get("in") or "query").strip().lower()
                if not p_name or p_in not in {"path", "query", "header", "cookie"}:
                    continue
                merged_params[(p_in, p_name)] = resolved_p

            fields: list[dict[str, Any]] = []
            param_locations: dict[str, str] = {}
            sample_payload: dict[str, Any] = {}

            for (p_in, p_name), param_obj in merged_params.items():
                param_schema = _resolve_schema(doc, param_obj.get("schema") or {})
                f_type = _map_schema_type(param_schema)
                required = True if p_in == "path" else bool(param_obj.get("required", False))
                help_text = str(param_obj.get("description") or "").strip()
                param_locations[p_name] = p_in
                explicit_example = param_obj.get("example")
                if explicit_example is None:
                    explicit_example = param_schema.get("example")
                explicit_default = param_schema.get("default")
                enum_vals = _extract_enum_values(doc, param_schema)
                if explicit_example is not None:
                    sample_val = explicit_example
                elif explicit_default is not None:
                    sample_val = explicit_default
                else:
                    sample_val = _sample_value_for_schema(doc, param_schema, p_name)
                if required or explicit_example is not None or explicit_default is not None:
                    sample_payload[p_name] = sample_val
                p_field: dict[str, Any] = {
                    "name": p_name,
                    "label": p_name,
                    "type": f_type,
                    "required": required,
                    "default": explicit_default,
                    "placeholder": str(sample_val) if sample_val is not None else "",
                    "help_text": help_text or f"{p_in} 参数",
                    "aliases": [],
                    "location": p_in,
                }
                if enum_vals:
                    p_field["enum"] = enum_vals
                p_fmt = str(param_schema.get("format") or "").strip()
                if p_fmt:
                    p_field["format"] = p_fmt
                p_style = str(param_obj.get("style") or "").strip()
                if p_style:
                    p_field["style"] = p_style
                if isinstance(param_obj.get("explode"), bool):
                    p_field["explode"] = param_obj["explode"]
                if _is_nullable_schema(param_schema):
                    p_field["nullable"] = True
                if param_obj.get("deprecated") is True or param_schema.get("deprecated") is True:
                    p_field["deprecated"] = True
                p_constraints = _extract_constraints(param_schema)
                if p_constraints:
                    p_field["constraints"] = p_constraints
                fields.append(p_field)

            request_content_type = ""
            request_body_mode = "none"
            request_body_schema_type = ""
            request_body_sample: Any = None
            request_body_item_schema: dict[str, Any] | None = None
            request_body_additional_properties: bool | dict[str, Any] | None = None
            request_body_variants: list[dict[str, Any]] | None = None
            request_body_discriminator: dict[str, Any] | None = None
            request_media_types: list[dict[str, Any]] = []
            raw_req_body = op.get("requestBody")
            if raw_req_body is not None:
                req_body = _resolve_ref(doc, raw_req_body)
                if isinstance(req_body, dict):
                    content = req_body.get("content") if isinstance(req_body.get("content"), dict) else {}
                    request_media_types = _extract_request_media_types(doc, content)
                    if request_media_types:
                        primary_media = request_media_types[0]
                        request_content_type = primary_media["media_type"]
                        request_body_mode = primary_media["body_mode"]
                        request_body_schema_type = primary_media["schema_type"]
                        request_body_sample = primary_media.get("sample")
                        request_body_item_schema = primary_media.get("item_schema")
                        request_body_additional_properties = primary_media.get("additional_properties")
                        request_body_variants = primary_media.get("variants")
                        request_body_discriminator = primary_media.get("discriminator")
                        body_fields = primary_media.get("fields") or []
                        if body_fields:
                            seen_loc_names = {
                                (str(f.get("location") or "").lower(), str(f.get("name") or ""))
                                for f in fields
                            }
                            for bf in body_fields:
                                loc_key = (str(bf.get("location") or "body").lower(), str(bf.get("name") or ""))
                                if loc_key not in seen_loc_names:
                                    fields.append(bf)
                                    seen_loc_names.add(loc_key)
                                param_locations.setdefault(bf["name"], "body")
                            if isinstance(request_body_sample, dict):
                                for bk, bv in request_body_sample.items():
                                    sample_payload.setdefault(bk, bv)

            response_media_types = _extract_response_media_types(doc, op.get("responses"))
            response_specs = _extract_response_specs(doc, op.get("responses"))
            security_requirements = _resolve_operation_security(op, doc_security, security_schemes)

            risk_level, is_destructive, access_level = classify_openapi_operation(
                method.upper(),
                op_id,
                path_template,
            )
            item: dict[str, Any] = {
                "api_id": api_id,
                "service_type": clean_service_id,
                "protocol": "openapi",
                "name": summary,
                "category": category,
                "subcategory": subcategory,
                "path": tree_path,
                "service_name": clean_service_id,
                "command": op_id,
                "raw_command": op_id,
                "action": op_id,
                "version": api_version,
                "http_method": method.upper(),
                "path_template": path_template,
                "param_locations": param_locations,
                "request_content_type": request_content_type,
                "request_body_mode": request_body_mode,
                "request_body_schema_type": request_body_schema_type,
                "request_body_sample": request_body_sample,
                **({"request_body_item_schema": request_body_item_schema} if request_body_item_schema is not None else {}),
                **({"request_body_additional_properties": request_body_additional_properties} if request_body_additional_properties is not None else {}),
                **({"request_body_variants": request_body_variants} if request_body_variants else {}),
                **({"request_body_discriminator": request_body_discriminator} if request_body_discriminator else {}),
                "request_media_types": request_media_types,
                "response_media_types": response_media_types,
                "response_specs": response_specs,
                "security_requirements": security_requirements,
                "endpoint": resolved_base_url,
                "doc_url": "",
                "description": description or f"{method.upper()} {path_template}",
                "risk_level": risk_level,
                "is_destructive": is_destructive,
                "access_level": access_level,
                "fields": fields,
                "sample_payload": sample_payload,
            }

            if api_id in overrides and overrides[api_id] in {"read", "write", "high_risk"}:
                _apply_risk_level(item, overrides[api_id])
            elif api_id in existing_by_id:
                prev = existing_by_id[api_id]
                prev_high = (
                    prev.get("is_destructive") is True
                    or str(prev.get("risk_level") or "").lower() in {"high", "high_risk", "destructive"}
                    or str(prev.get("access_level") or "").lower() == "high_risk"
                )
                if prev_high and item["access_level"] != "high_risk":
                    _apply_risk_level(item, "high_risk")
                    preserved_high_risk += 1

            endpoints.append(item)

    if not endpoints:
        raise ValueError("OpenAPI 文档中未解析到任何可用 HTTP 接口")

    canonical_json = json.dumps(endpoints, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    spec_hash = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()

    new_ids = {ep["api_id"] for ep in endpoints}
    old_ids = set(existing_by_id.keys())
    added_ids = sorted(new_ids - old_ids)
    removed_ids = sorted(old_ids - new_ids)
    updated_count = 0
    unchanged_count = 0
    for ep in endpoints:
        eid = ep["api_id"]
        if eid not in existing_by_id:
            continue
        prev = existing_by_id[eid]
        if (
            prev.get("http_method") != ep.get("http_method")
            or prev.get("path_template") != ep.get("path_template")
            or prev.get("fields") != ep.get("fields")
            or prev.get("access_level") != ep.get("access_level")
        ):
            updated_count += 1
        else:
            unchanged_count += 1

    read_count = sum(1 for ep in endpoints if ep.get("access_level") == "read")
    high_risk_count = sum(1 for ep in endpoints if ep.get("access_level") == "high_risk")
    write_count = len(endpoints) - read_count - high_risk_count

    discovered_tags: list[dict[str, str]] = []
    seen_tags: set[str] = set()
    for ep in endpoints:
        cat = str(ep.get("category") or "").strip()
        if cat and cat not in seen_tags:
            seen_tags.add(cat)
            discovered_tags.append({"name": cat, "description": tag_descriptions.get(cat, "")})

    return {
        "service_id": clean_service_id,
        "name": resolved_name,
        "short_name": resolved_short_name,
        "description": resolved_desc,
        "base_url": resolved_base_url,
        "server_url_hint": server_url_hint,
        "spec_hash": spec_hash,
        "tags": discovered_tags,
        "security_schemes": list(security_schemes.values()),
        "endpoints": endpoints,
        "stats": {
            "api_count": len(endpoints),
            "read_count": read_count,
            "write_count": write_count,
            "high_risk_count": high_risk_count,
        },
        "diff": {
            "added": len(added_ids),
            "removed": len(removed_ids),
            "updated": updated_count,
            "unchanged": unchanged_count,
            "preserved_high_risk": preserved_high_risk,
            "added_ids": added_ids[:50],
            "removed_ids": removed_ids[:50],
        },
    }
