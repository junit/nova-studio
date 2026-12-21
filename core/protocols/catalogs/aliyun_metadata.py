"""Alibaba Cloud OpenAPI metadata catalog provider (RPC + ROA api-docs.json parser)."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from ..models import CompiledHttpRequest, ExecutionContext
from ..transport import GuardedHttpTransport, HttpTransport

_PRODUCT_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_VERSION_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_READ_PREFIXES = ("describe", "get", "list", "query", "check", "search", "fetch", "lookup")
_HIGH_RISK_PREFIXES = (
    "delete",
    "destroy",
    "drop",
    "release",
    "terminate",
    "remove",
    "revoke",
    "stop",
    "reboot",
    "reset",
    "modifyinstancecharge",
)


def fetch_aliyun_metadata(
    product: str,
    version: str,
    *,
    ctx: ExecutionContext | None = None,
    transport: HttpTransport | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Fetch official Alibaba Cloud OpenAPI metadata JSON with SSRF protection."""
    clean_prod = str(product or "").strip()
    clean_ver = str(version or "").strip()
    if not _PRODUCT_RE.fullmatch(clean_prod):
        raise ValueError(f"非法的阿里云产品标识: {product!r}")
    if not _VERSION_RE.fullmatch(clean_ver):
        raise ValueError(f"非法的阿里云 API 版本号（应为 YYYY-MM-DD）: {version!r}")

    url = f"https://api.aliyun.com/meta/v1/products/{clean_prod}/versions/{clean_ver}/api-docs.json"
    active_transport = transport or GuardedHttpTransport()
    raw = active_transport.send(
        CompiledHttpRequest(method="GET", base_and_path=url),
        timeout=float(timeout),
        ctx=ctx,
        max_response_bytes=16 * 1024 * 1024,
    )
    if raw.status_code < 200 or raw.status_code >= 300:
        raise ValueError(f"获取阿里云产品元数据失败: HTTP {raw.status_code}")
    try:
        parsed = json.loads(raw.body.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"阿里云元数据 JSON 解析失败: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("阿里云元数据根节点必须为 JSON 对象")
    return parsed


def _resolve_schema_ref(
    doc: dict[str, Any],
    node: Any,
    *,
    depth: int = 0,
    seen: set[str] | None = None,
) -> dict[str, Any]:
    if not isinstance(node, dict) or depth > 6:
        return node if isinstance(node, dict) else {}
    ref = node.get("$ref")
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return node
    visited = set(seen or ())
    if ref in visited:
        return {}
    visited.add(ref)
    target: Any = doc
    for seg in ref[2:].split("/"):
        seg_unescaped = seg.replace("~1", "/").replace("~0", "~")
        if isinstance(target, dict) and seg_unescaped in target:
            target = target[seg_unescaped]
        else:
            return {}
    resolved = _resolve_schema_ref(doc, target, depth=depth + 1, seen=visited)
    if len(node) > 1:
        merged = dict(resolved)
        for k, v in node.items():
            if k != "$ref":
                merged[k] = v
        return merged
    return resolved


def _map_aliyun_type(schema: dict[str, Any]) -> str:
    raw = str(schema.get("type") or "string").strip().lower()
    if raw in {"integer", "int", "int32", "int64"}:
        return "number"
    if raw in {"number", "float", "double"}:
        return "number"
    if raw == "boolean":
        return "boolean"
    if raw == "array":
        return "list"
    if raw == "object":
        return "json"
    return "string"


def _sample_from_schema(
    doc: dict[str, Any],
    schema: Any,
    name_hint: str = "",
    *,
    depth: int = 0,
) -> Any:
    if depth > 4:
        return None
    resolved = _resolve_schema_ref(doc, schema, depth=depth)
    if not isinstance(resolved, dict):
        return None
    if resolved.get("example") is not None:
        return resolved["example"]
    if resolved.get("default") is not None:
        return resolved["default"]
    enum_vals = resolved.get("enum")
    if isinstance(enum_vals, list) and enum_vals:
        return enum_vals[0]

    s_type = str(resolved.get("type") or "").lower()
    if s_type == "object" or isinstance(resolved.get("properties"), dict):
        props = resolved.get("properties") if isinstance(resolved.get("properties"), dict) else {}
        out: dict[str, Any] = {}
        for k, v in list(props.items())[:8]:
            out[str(k)] = _sample_from_schema(doc, v, str(k), depth=depth + 1)
        return out
    if s_type == "array":
        item_val = _sample_from_schema(doc, resolved.get("items") or {}, name_hint, depth=depth + 1)
        return [item_val] if item_val is not None else []
    if s_type in {"integer", "int", "number"}:
        return 1
    if s_type == "boolean":
        return True
    if "region" in name_hint.lower():
        return "cn-hangzhou"
    return f"<{name_hint}>" if name_hint else "string"


def _schema_fields(doc: dict[str, Any], schema: Any, *, location: str = "body") -> list[dict[str, Any]]:
    resolved = _resolve_schema_ref(doc, schema)
    props = resolved.get("properties")
    if not isinstance(props, dict):
        return []
    required_set = set(resolved.get("required") or []) if isinstance(resolved.get("required"), list) else set()
    fields: list[dict[str, Any]] = []
    for prop_name, prop_raw in props.items():
        prop_schema = _resolve_schema_ref(doc, prop_raw)
        name_str = str(prop_name).strip()
        if not name_str:
            continue
        desc = str(prop_schema.get("description") or prop_schema.get("title") or "").strip()
        fields.append(
            {
                "name": name_str,
                "label": str(prop_schema.get("title") or name_str),
                "type": _map_aliyun_type(prop_schema),
                "required": name_str in required_set,
                "default": prop_schema.get("default"),
                "placeholder": str(prop_schema.get("example") or ""),
                "help_text": desc,
                "aliases": [],
                "location": location,
                "enum": list(prop_schema["enum"]) if isinstance(prop_schema.get("enum"), list) else None,
            }
        )
    return fields


def _build_directory_lookup(directories: Any) -> dict[str, tuple[str, ...]]:
    """Map action_name -> directory path tuple from Alibaba Cloud metadata directories tree."""
    mapping: dict[str, tuple[str, ...]] = {}

    def _walk(nodes: Any, prefix: tuple[str, ...]) -> None:
        if not isinstance(nodes, list):
            return
        for node in nodes:
            if not isinstance(node, dict):
                continue
            title = str(node.get("title") or node.get("name") or "").strip()
            next_prefix = (*prefix, title) if title else prefix
            for api_name in node.get("apis") or []:
                if isinstance(api_name, str) and api_name.strip():
                    mapping[api_name.strip()] = next_prefix or (title or "默认分组",)
            _walk(node.get("children"), next_prefix)

    _walk(directories, ())
    return mapping


def _classify_aliyun_action(action_name: str, http_method: str) -> tuple[str, bool, str]:
    lower = str(action_name or "").strip().lower()
    method_upper = str(http_method or "").strip().upper()
    if lower.startswith(_HIGH_RISK_PREFIXES) or method_upper == "DELETE":
        return "high", True, "high_risk"
    if lower.startswith(_READ_PREFIXES) or method_upper in {"GET", "HEAD", "OPTIONS"}:
        return "low", False, "read"
    return "medium", False, "write"


def parse_aliyun_metadata_catalog(
    meta_doc: dict[str, Any],
    *,
    product: str,
    version: str = "",
    service_id: str = "",
    service_name: str = "",
    endpoint: str = "",
) -> dict[str, Any]:
    """Parse an Alibaba Cloud ``api-docs.json`` metadata document into normalized catalog entries."""
    if not isinstance(meta_doc, dict):
        raise ValueError("阿里云元数据必须是 JSON 对象")

    info = meta_doc.get("info") if isinstance(meta_doc.get("info"), dict) else {}
    raw_apis = meta_doc.get("apis")
    if not isinstance(raw_apis, dict) or not raw_apis:
        raise ValueError("阿里云元数据中未找到可用 apis 定义")

    clean_product = str(product or info.get("product") or "").strip()
    if not clean_product:
        raise ValueError("缺少阿里云产品标识 (product)")
    clean_service_id = (
        re.sub(r"[^a-z0-9_-]+", "_", str(service_id or clean_product).strip().lower()).strip("_")
        or clean_product.lower()
    )
    resolved_version = str(version or info.get("version") or "").strip()
    if not resolved_version:
        raise ValueError("缺少阿里云 API 版本号 (version)")

    resolved_name = str(
        service_name or info.get("title") or f"阿里云 {clean_product.upper()}"
    ).strip()
    short_name = clean_product.upper()[:16]
    description = str(
        info.get("description") or f"阿里云 {clean_product.upper()} ({resolved_version}) OpenAPI 接口"
    ).strip()
    resolved_endpoint = str(
        endpoint or info.get("endpoint") or f"{clean_product.lower()}.aliyuncs.com"
    ).strip()
    doc_url = f"https://next.api.aliyun.com/api/{clean_product}/{resolved_version}"
    dir_lookup = _build_directory_lookup(meta_doc.get("directories"))

    endpoints: list[dict[str, Any]] = []
    high_risk_count = 0

    for action_key, op_raw in raw_apis.items():
        if not isinstance(op_raw, dict):
            continue
        action_name = str(op_raw.get("name") or action_key).strip()
        if not action_name:
            continue

        raw_style = str(op_raw.get("style") or info.get("style") or "").strip().lower()
        raw_path = str(op_raw.get("path") or "").strip()
        if not raw_style:
            raw_style = "roa" if raw_path and raw_path != "/" else "rpc"
        style = "roa" if raw_style == "roa" else "rpc"
        path_template = raw_path if (style == "roa" and raw_path) else "/"
        if not path_template.startswith("/"):
            path_template = "/" + path_template

        methods = op_raw.get("methods")
        if isinstance(methods, list) and methods:
            http_method = str(methods[0] or ("GET" if style == "roa" else "POST")).strip().upper()
        else:
            http_method = "GET" if style == "roa" else "POST"

        tree_path = list(dir_lookup.get(action_name) or ())
        if not tree_path:
            cat_fallback = str(op_raw.get("category") or clean_product.upper()).strip()
            tree_path = [cat_fallback]
        category = tree_path[0]
        subcategory = tree_path[1] if len(tree_path) > 1 else ""

        fields: list[dict[str, Any]] = []
        param_locations: dict[str, str] = {}
        sample_payload: dict[str, Any] = {}
        seen_field_keys: set[tuple[str, str]] = set()
        body_fields_sample: dict[str, Any] = {}
        body_schema_type = ""

        for raw_param in op_raw.get("parameters") or []:
            if not isinstance(raw_param, dict):
                continue
            p_name = str(raw_param.get("name") or "").strip()
            if not p_name:
                continue
            raw_in = str(raw_param.get("in") or "query").strip().lower()
            p_schema = _resolve_schema_ref(meta_doc, raw_param.get("schema") or {})
            if raw_in == "body":
                mapped_type = _map_aliyun_type(p_schema)
                if mapped_type == "json" and isinstance(p_schema.get("properties"), dict):
                    body_schema_type = "object"
                    extracted_body_fields = _schema_fields(meta_doc, p_schema, location="body")
                    for bf in extracted_body_fields:
                        bname = bf["name"]
                        if ("body", bname) not in seen_field_keys:
                            seen_field_keys.add(("body", bname))
                            fields.append(bf)
                            param_locations.setdefault(bname, "body")
                    s_val = _sample_from_schema(meta_doc, p_schema, p_name)
                    if isinstance(s_val, dict):
                        body_fields_sample.update(s_val)
                        for sk, sv in s_val.items():
                            sample_payload.setdefault(sk, sv)
                else:
                    if ("body", p_name) not in seen_field_keys:
                        seen_field_keys.add(("body", p_name))
                        fields.append(
                            {
                                "name": p_name,
                                "label": p_name,
                                "type": mapped_type,
                                "required": bool(p_schema.get("required", False)),
                                "default": p_schema.get("default"),
                                "placeholder": str(p_schema.get("example") or ""),
                                "help_text": str(p_schema.get("description") or "").strip(),
                                "aliases": [],
                                "location": "body",
                            }
                        )
                        param_locations.setdefault(p_name, "body")
                continue

            if raw_in == "formdata":
                p_loc = "query" if http_method in {"GET", "HEAD", "OPTIONS"} else "body"
            elif raw_in in {"path", "query", "header"}:
                p_loc = raw_in
            else:
                p_loc = "query"

            if (p_loc, p_name) in seen_field_keys:
                continue
            seen_field_keys.add((p_loc, p_name))
            required = True if p_loc == "path" else bool(p_schema.get("required", raw_param.get("required", False)))
            s_val = _sample_from_schema(meta_doc, p_schema, p_name)
            if required or p_schema.get("default") is not None or p_schema.get("example") is not None:
                sample_payload.setdefault(p_name, s_val)
            fields.append(
                {
                    "name": p_name,
                    "label": str(p_schema.get("title") or p_name),
                    "type": _map_aliyun_type(p_schema),
                    "required": required,
                    "default": p_schema.get("default"),
                    "placeholder": str(s_val) if s_val is not None else "",
                    "help_text": str(p_schema.get("description") or raw_param.get("description") or f"{p_loc} 参数").strip(),
                    "aliases": [],
                    "location": p_loc,
                    "enum": list(p_schema["enum"]) if isinstance(p_schema.get("enum"), list) else None,
                }
            )
            param_locations[p_name] = p_loc

        response_specs: list[dict[str, Any]] = []
        raw_responses = op_raw.get("responses")
        if isinstance(raw_responses, dict):
            for r_code, r_obj in list(raw_responses.items())[:8]:
                if not isinstance(r_obj, dict):
                    continue
                r_schema = _resolve_schema_ref(meta_doc, r_obj.get("schema") or {})
                r_fields = _schema_fields(meta_doc, r_schema, location="body") if r_schema else []
                r_sample = _sample_from_schema(meta_doc, r_schema, "response") if r_schema else None
                response_specs.append(
                    {
                        "status_code": str(r_code),
                        "description": str(r_obj.get("description") or "").strip(),
                        "media_types": ["application/json"],
                        "schema_type": _map_aliyun_type(r_schema) if r_schema else "",
                        "fields": r_fields,
                        "sample": r_sample,
                    }
                )

        has_body_fields = any(f.get("location") == "body" for f in fields)
        if http_method in {"GET", "HEAD", "OPTIONS"} or not has_body_fields:
            request_body_mode = "none"
            request_content_type = ""
        else:
            request_body_mode = "json"
            request_content_type = "application/json"

        risk_level, is_destructive, access_level = _classify_aliyun_action(action_name, http_method)
        if access_level == "high_risk":
            high_risk_count += 1

        summary = str(op_raw.get("summary") or op_raw.get("title") or action_name).strip()
        op_desc = str(op_raw.get("description") or summary).strip()

        endpoints.append(
            {
                "api_id": f"{clean_service_id}_{action_name}",
                "service_type": clean_service_id,
                "service_name": clean_product.lower(),
                "protocol": "aliyun_acs3",
                "protocol_id": "aliyun_acs3",
                "style": style,
                "name": summary,
                "category": category,
                "subcategory": subcategory,
                "path": tree_path,
                "command": action_name,
                "raw_command": action_name,
                "action": action_name,
                "version": resolved_version,
                "http_method": http_method,
                "path_template": path_template,
                "param_locations": param_locations,
                "request_content_type": request_content_type,
                "request_body_mode": request_body_mode,
                "request_body_schema_type": body_schema_type or ("object" if has_body_fields else ""),
                "request_body_sample": body_fields_sample or None,
                "response_specs": response_specs,
                "endpoint": resolved_endpoint,
                "doc_url": f"{doc_url}/{action_name}",
                "description": op_desc,
                "risk_level": risk_level,
                "is_destructive": is_destructive,
                "access_level": access_level,
                "fields": fields,
                "sample_payload": sample_payload,
            }
        )

    if not endpoints:
        raise ValueError("阿里云元数据中未解析到任何有效接口")

    spec_hash = hashlib.sha256(
        json.dumps(meta_doc, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return {
        "service_id": clean_service_id,
        "product": clean_product.lower(),
        "version": resolved_version,
        "name": resolved_name,
        "short_name": short_name,
        "description": description,
        "endpoint": resolved_endpoint,
        "doc_url": doc_url,
        "spec_hash": spec_hash,
        "endpoints": endpoints,
        "api_count": len(endpoints),
        "high_risk_count": high_risk_count,
    }
