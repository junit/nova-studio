# -*- coding: utf-8 -*-
"""
Universal multi-protocol batch helper engine.

Provides protocol-agnostic request option sanitization, template interpolation,
column mapping & parameter partitioning, response field extraction, dynamic CSV
template generation, and preflight validation/preview.
"""

from __future__ import annotations

import copy
import csv
import io
import json
import re
from typing import Any

from .protocols import protocol_id_for_api, protocol_registry
from .protocols.adapters import api_meta_to_operation_spec

SENSITIVE_HEADER_NAMES = frozenset(
    {
        "authorization",
        "cookie",
        "proxy-authorization",
        "x-api-key",
        "x-amz-security-token",
        "x-acs-security-token",
        "x-tc-token",
        "x-signature",
    }
)

_SENSITIVE_PARAM_RE = re.compile(
    r"(?:^|[_-])(token|secret|password|passwd|apikey|api_key|access_key|secret_key|private_key|signature|usersig|auth|cookie|credential)(?:$|[_-])",
    re.IGNORECASE,
)

MAX_EXTRACT_RULES = 10
MAX_EXTRACTED_VALUE_LEN = 256
MAX_TEMPLATE_OPTIONAL_FIELDS = 16
MAX_PREFLIGHT_ISSUES = 20

_TEMPLATE_VAR_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
_WHOLE_TEMPLATE_VAR_RE = re.compile(r"^\{\{\s*([^{}]+?)\s*\}\}$")
_PATH_TOKEN_RE = re.compile(r"([^.\[\]]+)|\[(\d+)\]")
_SAFE_IDENT_RE = re.compile(r"[^A-Za-z0-9_]+")
_SAFE_FILE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _is_empty(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    return False


def _filter_sensitive_headers(raw_headers: Any) -> Any:
    if isinstance(raw_headers, dict):
        cleaned: dict[str, Any] = {}
        for k, v in raw_headers.items():
            name = str(k or "").strip()
            if not name or name.lower() in SENSITIVE_HEADER_NAMES or _SENSITIVE_PARAM_RE.search(name):
                continue
            cleaned[name] = v
        return cleaned
    if isinstance(raw_headers, list):
        cleaned_list: list[Any] = []
        for entry in raw_headers:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("key") or entry.get("name") or "").strip()
            if not name or name.lower() in SENSITIVE_HEADER_NAMES or _SENSITIVE_PARAM_RE.search(name):
                continue
            cleaned_list.append(copy.deepcopy(entry))
        return cleaned_list
    return None


def _filter_sensitive_kv(raw_kv: Any) -> Any:
    if isinstance(raw_kv, dict):
        cleaned: dict[str, Any] = {}
        for k, v in raw_kv.items():
            name = str(k or "").strip()
            if not name or _SENSITIVE_PARAM_RE.search(name):
                continue
            cleaned[name] = v
        return cleaned
    if isinstance(raw_kv, list):
        cleaned_list: list[Any] = []
        for entry in raw_kv:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("key") or entry.get("name") or "").strip()
            if not name or _SENSITIVE_PARAM_RE.search(name):
                continue
            cleaned_list.append(copy.deepcopy(entry))
        return cleaned_list
    return None


def sanitize_base_request_options(options: dict[str, Any] | None) -> dict[str, Any] | None:
    """Strip auth overrides, cookies, sensitive headers, and sensitive query params."""
    if not isinstance(options, dict) or not options:
        return None
    sanitized: dict[str, Any] = {}
    for key, value in options.items():
        if key in {"auth_override", "cookies"}:
            continue
        if key == "headers":
            cleaned_headers = _filter_sensitive_headers(value)
            if cleaned_headers:
                sanitized["headers"] = cleaned_headers
            continue
        if key == "query_params":
            cleaned_query = _filter_sensitive_kv(value)
            if cleaned_query:
                sanitized["query_params"] = cleaned_query
            continue
        if value is None:
            continue
        if isinstance(value, dict) and not value:
            continue
        if isinstance(value, list) and not value:
            continue
        sanitized[key] = copy.deepcopy(value)
    return sanitized or None


def _interpolate_value(value: Any, lookup: dict[str, Any]) -> Any:
    if isinstance(value, str):
        whole_match = _WHOLE_TEMPLATE_VAR_RE.match(value)
        if whole_match:
            var_name = whole_match.group(1).strip()
            if var_name in lookup and lookup[var_name] is not None:
                return copy.deepcopy(lookup[var_name])
            return value

        def _repl(match: re.Match[str]) -> str:
            var_name = match.group(1).strip()
            if var_name in lookup and lookup[var_name] is not None:
                raw = lookup[var_name]
                if isinstance(raw, (dict, list)):
                    return json.dumps(raw, ensure_ascii=False)
                return str(raw)
            return match.group(0)

        return _TEMPLATE_VAR_RE.sub(_repl, value)
    if isinstance(value, list):
        return [_interpolate_value(item, lookup) for item in value]
    if isinstance(value, dict):
        return {k: _interpolate_value(v, lookup) for k, v in value.items()}
    return copy.deepcopy(value)


def _field_location(field: Any, api_meta: Any, default_http_method: str) -> str:
    loc = str(getattr(field, "location", "") or "").strip().lower()
    if loc in {"path", "query", "header", "cookie", "body"}:
        return loc
    param_locations = getattr(api_meta, "param_locations", None) or {}
    mapped_loc = str(param_locations.get(getattr(field, "name", ""), "") or "").strip().lower()
    if mapped_loc in {"path", "query", "header", "cookie", "body"}:
        return mapped_loc
    if default_http_method in {"GET", "HEAD", "DELETE"}:
        return "query"
    return "body"


def _coerce_typed_value(value: Any, field_type: str) -> Any:
    if value is None or not isinstance(value, str):
        return value
    text = value.strip()
    if text == "":
        return value
    ft = str(field_type or "").lower()
    if ft in {"int", "integer"}:
        try:
            return int(text)
        except ValueError:
            return value
    if ft in {"number", "float", "double"}:
        try:
            num = float(text)
            return int(num) if num.is_integer() and "." not in text else num
        except ValueError:
            return value
    if ft in {"bool", "boolean"}:
        lower = text.lower()
        if lower in {"true", "1", "yes"}:
            return True
        if lower in {"false", "0", "no"}:
            return False
        return value
    if ft in {"json", "object", "dict", "list", "array"}:
        if text[0] in "{[":
            try:
                return json.loads(text)
            except (TypeError, ValueError):
                return value
    return value


def _kv_to_dict(raw: Any, *, case_insensitive: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            ks = str(k or "").strip()
            if ks and not _is_empty(v):
                out[ks.lower() if case_insensitive else ks] = v
    elif isinstance(raw, list):
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            if entry.get("enabled") is False:
                continue
            ks = str(entry.get("key") or entry.get("name") or "").strip()
            v = entry.get("value")
            if ks and not _is_empty(v):
                out[ks.lower() if case_insensitive else ks] = v
    return out


def _merge_kv_container(existing: Any, patch: dict[str, Any], *, case_insensitive: bool = False) -> Any:
    if not patch:
        return existing
    if isinstance(existing, list):
        result = copy.deepcopy(existing)
        index_by_key: dict[str, int] = {}
        for idx, entry in enumerate(result):
            if not isinstance(entry, dict):
                continue
            key_str = str(entry.get("key") or entry.get("name") or "").strip()
            if key_str:
                index_by_key[key_str.lower() if case_insensitive else key_str] = idx
        for pk, pv in patch.items():
            lookup_k = pk.lower() if case_insensitive else pk
            if lookup_k in index_by_key:
                entry = result[index_by_key[lookup_k]]
                entry["value"] = pv
                entry["enabled"] = True
            else:
                result.append({"key": pk, "value": pv, "enabled": True})
        return result
    merged = copy.deepcopy(existing) if isinstance(existing, dict) else {}
    if case_insensitive:
        existing_lower = {str(k).lower(): k for k in list(merged.keys())}
        for pk, pv in patch.items():
            lk = pk.lower()
            if lk in existing_lower and existing_lower[lk] != pk:
                merged.pop(existing_lower[lk], None)
            merged[pk] = pv
    else:
        merged.update(patch)
    return merged


def _deep_merge_dict(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge_dict(merged[k], v)
        else:
            merged[k] = copy.deepcopy(v)
    return merged


def _apply_field_mapping(
    row: dict[str, Any],
    api_meta: Any,
    field_mapping: dict[str, Any] | None,
) -> dict[str, Any]:
    if not isinstance(field_mapping, dict) or not field_mapping:
        return dict(row)

    mapped: dict[str, Any] = {}
    mapped_targets: set[str] = set()
    for target_field, source_spec in field_mapping.items():
        target = str(target_field or "").strip()
        if not target:
            continue
        if isinstance(source_spec, dict) and "__const__" in source_spec:
            mapped[target] = copy.deepcopy(source_spec["__const__"])
            mapped_targets.add(target)
        elif isinstance(source_spec, str) and source_spec.strip():
            col_name = source_spec.strip()
            if col_name in row:
                mapped[target] = row[col_name]
                mapped_targets.add(target)

    # Carry over direct field/alias matches that were not explicitly overridden.
    fields = getattr(api_meta, "fields", None) or []
    for f in fields:
        fname = str(getattr(f, "name", "") or "")
        if not fname or fname in mapped_targets:
            continue
        if fname in row:
            mapped[fname] = row[fname]
            continue
        for alias in getattr(f, "aliases", None) or []:
            if alias in row:
                mapped[fname] = row[alias]
                break

    return mapped


def _extract_body_dict(options: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(options, dict):
        return {}
    body_json = options.get("body_json")
    if isinstance(body_json, dict):
        return body_json
    raw = options.get("body_raw") if options.get("body_raw") is not None else options.get("body_text")
    if isinstance(raw, str) and raw.strip().startswith("{"):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except (TypeError, ValueError):
            pass
    return {}


def _has_normalized_key(data: dict[str, Any], names: list[str]) -> bool:
    if not isinstance(data, dict) or not data:
        return False
    norm_keys = {re.sub(r"[^a-z0-9]", "", str(k).lower()): v for k, v in data.items()}
    for name in names:
        if name in data and not _is_empty(data[name]):
            return True
        nk = re.sub(r"[^a-z0-9]", "", str(name).lower())
        if nk in norm_keys and not _is_empty(norm_keys[nk]):
            return True
    return False


def _merge_form_fields(existing: Any, patch: dict[str, Any]) -> list[dict[str, Any]]:
    result = copy.deepcopy(existing) if isinstance(existing, list) else []
    index_by_key: dict[str, int] = {}
    for idx, entry in enumerate(result):
        if not isinstance(entry, dict):
            continue
        ks = str(entry.get("key") or entry.get("name") or "").strip()
        if ks:
            index_by_key[ks] = idx
    for pk, pv in patch.items():
        val_str = json.dumps(pv, ensure_ascii=False) if isinstance(pv, (dict, list)) else str(pv)
        if pk in index_by_key:
            result[index_by_key[pk]]["value"] = val_str
            result[index_by_key[pk]]["enabled"] = True
        else:
            result.append({"key": pk, "value": val_str, "type": "text", "enabled": True})
    return result


def merge_row_into_request(
    api_meta: Any,
    row: dict[str, Any],
    *,
    base_request_options: dict[str, Any] | None = None,
    field_mapping: dict[str, Any] | None = None,
    default_params: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None, list[str]]:
    """Map one CSV row into payload + request_options using OperationSpec & ProtocolCapabilities.

    Returns ``(payload, request_options, validation_errors)``.
    """
    safe_row = dict(row) if isinstance(row, dict) else {}
    mapped_row = _apply_field_mapping(safe_row, api_meta, field_mapping)
    lookup = {**mapped_row, **safe_row}

    sanitized_base = sanitize_base_request_options(base_request_options)
    merged_opts: dict[str, Any] = (
        _interpolate_value(sanitized_base, lookup) if sanitized_base else {}
    )

    op = api_meta_to_operation_spec(api_meta) if api_meta is not None else None
    proto_id = op.protocol_id if op is not None else (protocol_id_for_api(api_meta) if api_meta is not None else "tc_im_v4")
    driver = protocol_registry.get(proto_id)
    caps = driver.capabilities if driver is not None else None
    uses_partitioned = (
        bool(caps.supports_path_params or caps.supports_query_params or caps.supports_custom_headers)
        if caps is not None
        else proto_id not in {"tc_im_v4", "tc_api3"}
    )

    fields = list(getattr(api_meta, "fields", None) or [])
    env_defaults = default_params if isinstance(default_params, dict) else {}
    errors: list[str] = []

    if not uses_partitioned:
        payload = api_meta.build_payload(mapped_row) if api_meta is not None else dict(mapped_row)
        base_body = _extract_body_dict(merged_opts)
        if base_body:
            if isinstance(payload, dict):
                payload = _deep_merge_dict(base_body, payload)
            else:
                payload = copy.deepcopy(base_body)

        for f in fields:
            if not getattr(f, "required", False) or getattr(f, "read_only", False):
                continue
            if getattr(f, "default", None) is not None:
                continue
            candidates = [f.name, *(getattr(f, "aliases", None) or [])]
            if _has_normalized_key(mapped_row, candidates):
                continue
            if isinstance(payload, dict) and _has_normalized_key(payload, candidates):
                continue
            if env_defaults and _has_normalized_key(env_defaults, candidates):
                continue
            # Also tolerate nested payload keys when a struct field built them.
            if _is_empty(payload):
                errors.append(f"缺少必填参数: {f.name}")
            elif not any(not _is_empty(mapped_row.get(c)) for c in candidates):
                if isinstance(payload, dict):
                    flat_str = json.dumps(payload, ensure_ascii=False, default=str).lower()
                    if f.name.lower() not in flat_str and not any(
                        str(a).lower() in flat_str for a in (getattr(f, "aliases", None) or [])
                    ):
                        errors.append(f"缺少必填参数: {f.name}")
        return payload, (merged_opts or None), errors

    # Capability-driven partitioned HTTP protocols (OpenAPI / Aliyun ACS3 / Custom HTTP RPC / future plugins)
    http_method = (
        op.http_method
        if op is not None and op.http_method
        else str(getattr(api_meta, "http_method", "") or "POST")
    ).strip().upper()
    primary_body = op.primary_body_variant() if op is not None else None
    effective_body_mode = str(
        merged_opts.get("body_mode")
        or (primary_body.body_mode if primary_body is not None else "")
        or getattr(api_meta, "request_body_mode", "")
        or ""
    ).strip().lower()

    field_by_key: dict[str, Any] = {}
    for f in fields:
        fname = str(getattr(f, "name", "") or "")
        if fname:
            field_by_key[fname] = f
        for alias in getattr(f, "aliases", None) or []:
            if alias and alias not in field_by_key:
                field_by_key[str(alias)] = f

    path_patch: dict[str, Any] = {}
    query_patch: dict[str, Any] = {}
    header_patch: dict[str, Any] = {}
    cookie_patch: dict[str, Any] = {}
    body_patch: dict[str, Any] = {}

    for rk, rv in mapped_row.items():
        if _is_empty(rv):
            continue
        f_spec = field_by_key.get(rk)
        if f_spec is not None:
            target_name = str(f_spec.name)
            loc = _field_location(f_spec, api_meta, http_method)
            val = _coerce_typed_value(rv, getattr(f_spec, "type", "string"))
        else:
            target_name = str(rk)
            loc = "query" if http_method in {"GET", "HEAD", "DELETE"} else "body"
            val = rv

        if loc == "path":
            path_patch[target_name] = val
        elif loc == "query":
            query_patch[target_name] = val
        elif loc == "header":
            if target_name.lower() not in SENSITIVE_HEADER_NAMES and not _SENSITIVE_PARAM_RE.search(target_name):
                header_patch[target_name] = str(val)
        elif loc == "cookie":
            cookie_patch[target_name] = str(val)
        else:
            body_patch[target_name] = val

    if path_patch:
        merged_opts["path_params"] = {
            **(merged_opts.get("path_params") if isinstance(merged_opts.get("path_params"), dict) else {}),
            **path_patch,
        }
    if query_patch:
        merged_opts["query_params"] = _merge_kv_container(merged_opts.get("query_params"), query_patch)
    if header_patch:
        merged_opts["headers"] = _merge_kv_container(
            merged_opts.get("headers"), header_patch, case_insensitive=True
        )
    if cookie_patch:
        merged_opts["cookies"] = _merge_kv_container(merged_opts.get("cookies"), cookie_patch)

    if body_patch:
        if effective_body_mode in {"form-data", "urlencoded"}:
            existing_form = (
                merged_opts.get("body_form_fields")
                if merged_opts.get("body_form_fields") is not None
                else merged_opts.get("form_fields")
            )
            merged_opts["body_form_fields"] = _merge_form_fields(existing_form, body_patch)
            merged_opts["body_mode"] = effective_body_mode
        else:
            existing_body_json = merged_opts.get("body_json")
            if isinstance(existing_body_json, dict):
                merged_opts["body_json"] = _deep_merge_dict(existing_body_json, body_patch)
            elif merged_opts.get("body_raw") is not None or merged_opts.get("body_text") is not None:
                parsed_raw = _extract_body_dict(merged_opts)
                if parsed_raw:
                    merged_opts["body_json"] = _deep_merge_dict(parsed_raw, body_patch)
                    merged_opts["body_mode"] = "json"
                else:
                    merged_opts["body_json"] = copy.deepcopy(body_patch)
            else:
                merged_opts["body_json"] = copy.deepcopy(body_patch)
                if not merged_opts.get("body_mode"):
                    merged_opts["body_mode"] = "json"

    # Re-sanitize headers after merging row values.
    if "headers" in merged_opts:
        cleaned_headers = _filter_sensitive_headers(merged_opts["headers"])
        if cleaned_headers:
            merged_opts["headers"] = cleaned_headers
        else:
            merged_opts.pop("headers", None)

    resolved_path = merged_opts.get("path_params") if isinstance(merged_opts.get("path_params"), dict) else {}
    resolved_query = _kv_to_dict(merged_opts.get("query_params"))
    resolved_headers = _kv_to_dict(merged_opts.get("headers"), case_insensitive=True)
    resolved_cookies = _kv_to_dict(merged_opts.get("cookies"))
    resolved_body = _extract_body_dict(merged_opts)
    resolved_form = _kv_to_dict(merged_opts.get("body_form_fields") or merged_opts.get("form_fields"))
    has_raw_body = not _is_empty(merged_opts.get("body_raw")) or not _is_empty(merged_opts.get("body_text"))

    for f in fields:
        if not getattr(f, "required", False) or getattr(f, "read_only", False):
            continue
        if getattr(f, "default", None) is not None:
            continue
        loc = _field_location(f, api_meta, http_method)
        fname = str(f.name)
        if loc == "path":
            if _is_empty(resolved_path.get(fname)) and _is_empty(env_defaults.get(fname)):
                errors.append(f"缺少必填 Path 参数: {fname}")
        elif loc == "query":
            if _is_empty(resolved_query.get(fname)) and _is_empty(env_defaults.get(fname)):
                errors.append(f"缺少必填 Query 参数: {fname}")
        elif loc == "header":
            if _is_empty(resolved_headers.get(fname.lower())):
                errors.append(f"缺少必填 Header 参数: {fname}")
        elif loc == "cookie":
            if _is_empty(resolved_cookies.get(fname)):
                errors.append(f"缺少必填 Cookie 参数: {fname}")
        else:
            in_json = fname in resolved_body and not _is_empty(resolved_body.get(fname))
            in_form = fname in resolved_form and not _is_empty(resolved_form.get(fname))
            if not in_json and not in_form and not has_raw_body:
                errors.append(f"缺少必填 Body 参数: {fname}")

    payload = (
        copy.deepcopy(resolved_body)
        if resolved_body
        else (copy.deepcopy(resolved_form) if resolved_form else copy.deepcopy(body_patch))
    )
    return payload, (merged_opts or None), errors


def _resolve_json_path(data: Any, path_expr: str) -> Any:
    expr = str(path_expr or "").strip()
    if not expr:
        return None
    if expr == "$":
        return data
    if expr.startswith("$."):
        expr = expr[2:]
    elif expr.startswith("$"):
        expr = expr[1:]
    if expr.startswith("."):
        expr = expr[1:]

    cur: Any = data
    for match in _PATH_TOKEN_RE.finditer(expr):
        key_tok, idx_tok = match.group(1), match.group(2)
        if idx_tok is not None:
            idx = int(idx_tok)
            if isinstance(cur, list) and 0 <= idx < len(cur):
                cur = cur[idx]
            else:
                return None
        else:
            if isinstance(cur, dict) and key_tok in cur:
                cur = cur[key_tok]
            elif isinstance(cur, list) and key_tok.isdigit():
                idx = int(key_tok)
                if 0 <= idx < len(cur):
                    cur = cur[idx]
                else:
                    return None
            else:
                return None
    return cur


def _format_extracted_value(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:MAX_EXTRACTED_VALUE_LEN]
    try:
        rendered = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    except Exception:
        rendered = str(value)
    return rendered[:MAX_EXTRACTED_VALUE_LEN]


def normalize_extract_fields(extract_fields: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    """Normalize and cap user-supplied response extraction rules."""
    if not isinstance(extract_fields, list):
        return []
    normalized: list[dict[str, str]] = []
    seen_aliases: set[str] = set()
    for rule in extract_fields:
        if not isinstance(rule, dict):
            continue
        raw_alias = str(rule.get("alias") or rule.get("name") or "").strip()
        raw_path = str(rule.get("path") or "").strip()
        if not raw_alias or not raw_path:
            continue
        safe_alias = _SAFE_IDENT_RE.sub("_", raw_alias).strip("_")[:48]
        if not safe_alias or safe_alias in seen_aliases:
            continue
        seen_aliases.add(safe_alias)
        normalized.append({"alias": safe_alias, "path": raw_path})
        if len(normalized) >= MAX_EXTRACT_RULES:
            break
    return normalized


def extract_response_fields(
    response: dict[str, Any] | None,
    extract_fields: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Extract up to 10 response fields via dot/index JSONPath expressions.

    Transparently falls back into ``response['Response']`` so callers can write
    either ``$.data.id`` (matching the Workbench response pane) or
    ``$.Response.RequestId`` (matching legacy wrapped responses).
    """
    rules = normalize_extract_fields(extract_fields)
    if not rules:
        return {}
    source = response if isinstance(response, dict) else {}
    unwrapped = source.get("Response") if isinstance(source.get("Response"), dict) else None
    extracted: dict[str, Any] = {}
    for rule in rules:
        value = _resolve_json_path(source, rule["path"])
        if value is None and unwrapped is not None:
            value = _resolve_json_path(unwrapped, rule["path"])
        extracted[f"_ext_{rule['alias']}"] = _format_extracted_value(value)
    return extracted


def _sample_value_for_field(field: Any, row_idx: int) -> Any:
    enum = getattr(field, "enum", None)
    if isinstance(enum, list) and enum:
        return enum[row_idx % len(enum)]
    default = getattr(field, "default", None)
    if default is not None and row_idx == 0:
        return json.dumps(default, ensure_ascii=False) if isinstance(default, (dict, list)) else default
    placeholder = str(getattr(field, "placeholder", "") or "").strip()
    ft = str(getattr(field, "type", "string") or "string").lower()
    fmt = str(getattr(field, "format", "") or "").lower()
    name = str(getattr(field, "name", "") or "value").lower()

    if ft in {"int", "integer"}:
        if "limit" in name or "size" in name:
            return 20
        if "page" in name:
            return row_idx + 1
        return 100 + row_idx
    if ft in {"number", "float", "double"}:
        return round(1.5 + row_idx, 2)
    if ft in {"bool", "boolean"}:
        return "true" if row_idx == 0 else "false"
    if ft in {"list", "array"}:
        return json.dumps([f"item_{row_idx + 1}"], ensure_ascii=False)
    if ft in {"json", "object", "dict"}:
        return json.dumps({"key": f"val_{row_idx + 1}"}, ensure_ascii=False)

    if fmt == "email" or "email" in name:
        return f"demo{row_idx + 1}@example.com"
    if fmt in {"uri", "url"} or "url" in name:
        return f"https://example.com/resource/{row_idx + 1}"
    if fmt == "date-time":
        return f"2026-01-0{row_idx + 1}T00:00:00Z"
    if fmt == "date":
        return f"2026-01-0{row_idx + 1}"
    if fmt == "uuid":
        return f"00000000-0000-4000-8000-00000000000{row_idx + 1}"
    if "domain" in name:
        return f"live{row_idx + 1}.example.com"
    if "account" in name or "user" in name:
        return f"user_demo_0{row_idx + 1}"
    if "id" in name:
        return f"demo_id_00{row_idx + 1}"
    if placeholder and len(placeholder) <= 48 and "{" not in placeholder:
        return placeholder if row_idx == 0 else f"{placeholder}_{row_idx + 1}"
    return f"sample_{name}_{row_idx + 1}"


def generate_dynamic_sample_rows(
    api_meta: Any,
    count: int = 2,
) -> tuple[str, list[str], list[dict[str, Any]]]:
    """Generate template filename, ordered columns, and realistic sample rows for any API."""
    service_id = str(getattr(api_meta, "service_type", "") or "api").strip().lower()
    api_id = str(getattr(api_meta, "api_id", "") or "template").strip()
    safe_service = _SAFE_FILE_RE.sub("_", service_id).strip("_") or "api"
    safe_api_id = _SAFE_FILE_RE.sub("_", api_id).strip("_") or "template"
    filename = f"{safe_service}_{safe_api_id}_template.csv"

    raw_fields = [
        f
        for f in (getattr(api_meta, "fields", None) or [])
        if getattr(f, "name", None) and not getattr(f, "read_only", False)
    ]
    required_fields = [f for f in raw_fields if getattr(f, "required", False)]
    optional_fields = [f for f in raw_fields if not getattr(f, "required", False)]
    selected_fields = [*required_fields, *optional_fields[:MAX_TEMPLATE_OPTIONAL_FIELDS]]

    n_rows = max(1, min(10, int(count or 2)))
    if selected_fields:
        columns = [str(f.name) for f in selected_fields]
        rows = [
            {str(f.name): _sample_value_for_field(f, row_idx) for f in selected_fields}
            for row_idx in range(n_rows)
        ]
    else:
        columns = ["remark"]
        rows = [
            {"remark": f"示例行 {row_idx + 1}（该接口无必填字段）"}
            for row_idx in range(n_rows)
        ]
    return filename, columns, rows


def generate_dynamic_csv_template(api_meta: Any) -> tuple[str, str]:
    """Generate a UTF-8 BOM CSV template with 2 realistic sample rows for any API."""
    filename, columns, rows = generate_dynamic_sample_rows(api_meta, count=2)
    output = io.StringIO()
    output.write("\ufeff")
    writer = csv.DictWriter(output, fieldnames=columns)
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return filename, output.getvalue()


def preflight_batch_items(
    api_meta: Any,
    items: list[dict[str, Any]],
    *,
    base_request_options: dict[str, Any] | None = None,
    field_mapping: dict[str, Any] | None = None,
    default_params: dict[str, Any] | None = None,
    client: Any | None = None,
    max_preview_rows: int = 5,
) -> dict[str, Any]:
    """Validate batch rows and build a redacted compiled preview of the first valid row."""
    valid_count = 0
    invalid_count = 0
    issues: list[dict[str, Any]] = []
    first_valid: tuple[dict[str, Any], dict[str, Any] | None] | None = None
    sample_rows: list[dict[str, Any]] = []

    for idx, row in enumerate(items, start=1):
        payload, row_opts, errors = merge_row_into_request(
            api_meta,
            row if isinstance(row, dict) else {},
            base_request_options=base_request_options,
            field_mapping=field_mapping,
            default_params=default_params,
        )
        if errors:
            invalid_count += 1
            if len(issues) < MAX_PREFLIGHT_ISSUES:
                issues.append({"row_index": idx, "errors": errors})
        else:
            valid_count += 1
            if first_valid is None:
                first_valid = (payload, row_opts)
        if len(sample_rows) < max_preview_rows:
            sample_rows.append(
                {
                    "row_index": idx,
                    "valid": not errors,
                    "errors": errors,
                    "payload_preview": payload,
                }
            )

    first_preview: dict[str, Any] | None = None
    preview_error: str | None = None
    if first_valid is not None and client is not None:
        payload, row_opts = first_valid
        try:
            first_preview = client.generate_preview(
                api_meta,
                payload,
                request_options=row_opts,
                redact_secrets=True,
            )
        except Exception as exc:
            preview_error = f"编译预览失败: {exc}"

    return {
        "api_id": getattr(api_meta, "api_id", ""),
        "service_type": getattr(api_meta, "service_type", ""),
        "protocol_id": protocol_id_for_api(api_meta),
        "http_method": str(getattr(api_meta, "http_method", "") or "POST").upper(),
        "total": len(items),
        "valid_count": valid_count,
        "invalid_count": invalid_count,
        "issues": issues,
        "sample_rows": sample_rows,
        "first_preview": first_preview,
        "preview_error": preview_error,
    }
