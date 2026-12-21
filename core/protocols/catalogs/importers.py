"""Multi-format API importers (OpenAPI 3.x / Swagger 2.0 / Postman v2.x / cURL) & Aliyun presets."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shlex
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import yaml

from core.openapi_importer import parse_spec_text, slugify_service_id, validate_base_url

ALIYUN_PRODUCT_PRESETS: list[dict[str, str]] = [
    {
        "product": "Ecs",
        "version": "2014-05-26",
        "service_id": "ecs",
        "name": "阿里云 ECS 云服务器",
        "description": "实例、磁盘、快照与安全组等弹性计算资源管理",
        "endpoint": "ecs.cn-hangzhou.aliyuncs.com",
        "style": "rpc",
    },
    {
        "product": "Cs",
        "version": "2015-12-15",
        "service_id": "cs",
        "name": "阿里云 ACK 容器服务",
        "description": "Kubernetes 集群、节点池与扩缩容管理（ROA）",
        "endpoint": "cs.cn-hangzhou.aliyuncs.com",
        "style": "roa",
    },
    {
        "product": "Rds",
        "version": "2014-08-15",
        "service_id": "rds",
        "name": "阿里云 RDS 云数据库",
        "description": "MySQL / PostgreSQL 实例、白名单与账号管理",
        "endpoint": "rds.aliyuncs.com",
        "style": "rpc",
    },
    {
        "product": "Sts",
        "version": "2015-04-01",
        "service_id": "sts",
        "name": "阿里云 STS 临时凭证",
        "description": "AssumeRole 与调用者身份识别（GetCallerIdentity）",
        "endpoint": "sts.aliyuncs.com",
        "style": "rpc",
    },
    {
        "product": "Slb",
        "version": "2014-05-15",
        "service_id": "slb",
        "name": "阿里云 SLB 负载均衡",
        "description": "传统型负载均衡实例、监听与后端服务器管理",
        "endpoint": "slb.aliyuncs.com",
        "style": "rpc",
    },
    {
        "product": "Vpc",
        "version": "2016-04-28",
        "service_id": "vpc",
        "name": "阿里云 VPC 专有网络",
        "description": "VPC、交换机、弹性公网 IP 与路由表管理",
        "endpoint": "vpc.cn-hangzhou.aliyuncs.com",
        "style": "rpc",
    },
    {
        "product": "Ram",
        "version": "2015-05-01",
        "service_id": "ram",
        "name": "阿里云 RAM 访问控制",
        "description": "RAM 用户、角色与权限策略管理",
        "endpoint": "ram.aliyuncs.com",
        "style": "rpc",
    },
]

_HTTP_METHODS_ORDER = ("get", "post", "put", "patch", "delete", "head", "options")
_POSTMAN_VAR_RE = re.compile(r"\{\{([^{}]+)\}\}")
_COLON_PATH_VAR_RE = re.compile(r"(?<=/):([A-Za-z_][A-Za-z0-9_]*)")
_HIGH_RISK_KW = ("delete", "remove", "destroy", "drop", "revoke", "terminate", "kill", "purge", "reset")


def _rewrite_refs(node: Any) -> Any:
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k == "$ref" and isinstance(v, str) and v.startswith("#/definitions/"):
                out[k] = "#/components/schemas/" + v[len("#/definitions/"):]
            else:
                out[k] = _rewrite_refs(v)
        return out
    if isinstance(node, list):
        return [_rewrite_refs(item) for item in node]
    return node


def _convert_swagger2_to_openapi3(doc: dict[str, Any], default_base_url: str = "") -> dict[str, Any]:
    info = doc.get("info") if isinstance(doc.get("info"), dict) else {}
    host = str(doc.get("host") or "").strip()
    schemes = doc.get("schemes") if isinstance(doc.get("schemes"), list) and doc.get("schemes") else ["https"]
    scheme = str(schemes[0] or "https").strip().lower()
    base_path = str(doc.get("basePath") or "").strip()
    if base_path and not base_path.startswith("/"):
        base_path = "/" + base_path
    servers: list[dict[str, str]] = []
    if host:
        servers.append({"url": f"{scheme}://{host}{base_path.rstrip('/')}"})
    elif default_base_url:
        servers.append({"url": default_base_url.rstrip("/")})

    components_schemas = _rewrite_refs(doc.get("definitions") or {})
    sec_defs = doc.get("securityDefinitions") if isinstance(doc.get("securityDefinitions"), dict) else {}
    security_schemes: dict[str, Any] = {}
    for s_name, s_obj in sec_defs.items():
        if not isinstance(s_obj, dict):
            continue
        s_type = str(s_obj.get("type") or "").lower()
        if s_type == "basic":
            security_schemes[s_name] = {"type": "http", "scheme": "basic"}
        elif s_type == "apikey":
            security_schemes[s_name] = {
                "type": "apiKey",
                "in": str(s_obj.get("in") or "header"),
                "name": str(s_obj.get("name") or "X-API-Key"),
            }
        elif s_type == "oauth2":
            security_schemes[s_name] = {"type": "http", "scheme": "bearer"}

    raw_paths = doc.get("paths") if isinstance(doc.get("paths"), dict) else {}
    converted_paths: dict[str, Any] = {}
    for path_key, path_item in raw_paths.items():
        if not isinstance(path_item, dict):
            continue
        path_level_params = path_item.get("parameters") if isinstance(path_item.get("parameters"), list) else []
        new_path_item: dict[str, Any] = {}
        for method in _HTTP_METHODS_ORDER:
            op = path_item.get(method)
            if not isinstance(op, dict):
                continue
            merged_params = [*path_level_params, *(op.get("parameters") or [])]
            new_params: list[dict[str, Any]] = []
            body_param: dict[str, Any] | None = None
            form_props: dict[str, Any] = {}
            form_required: list[str] = []
            has_file_form = False

            for p in merged_params:
                if not isinstance(p, dict):
                    continue
                p_in = str(p.get("in") or "query").lower()
                if p_in == "body":
                    body_param = p
                    continue
                if p_in == "formdata":
                    fname = str(p.get("name") or "").strip()
                    if not fname:
                        continue
                    ftype = str(p.get("type") or "string").lower()
                    if ftype == "file":
                        has_file_form = True
                        form_props[fname] = {"type": "string", "format": "binary", "description": str(p.get("description") or "")}
                    else:
                        form_props[fname] = {"type": ftype, "description": str(p.get("description") or "")}
                    if p.get("required"):
                        form_required.append(fname)
                    continue
                p_schema = p.get("schema") if isinstance(p.get("schema"), dict) else {
                    k: p[k]
                    for k in ("type", "format", "enum", "default", "items", "example")
                    if k in p
                } or {"type": "string"}
                new_params.append(
                    {
                        "name": p.get("name", ""),
                        "in": p_in,
                        "required": bool(p.get("required", p_in == "path")),
                        "description": str(p.get("description") or ""),
                        "schema": _rewrite_refs(p_schema),
                    }
                )

            request_body: dict[str, Any] | None = None
            consumes = op.get("consumes") or doc.get("consumes") or []
            if body_param is not None:
                body_ct = "application/xml" if "application/xml" in consumes else "application/json"
                request_body = {
                    "required": bool(body_param.get("required", False)),
                    "description": str(body_param.get("description") or ""),
                    "content": {body_ct: {"schema": _rewrite_refs(body_param.get("schema") or {"type": "object"})}},
                }
            elif form_props:
                ct = (
                    "multipart/form-data"
                    if (has_file_form or "multipart/form-data" in consumes)
                    else "application/x-www-form-urlencoded"
                )
                form_schema: dict[str, Any] = {"type": "object", "properties": form_props}
                if form_required:
                    form_schema["required"] = form_required
                request_body = {"content": {ct: {"schema": form_schema}}}

            new_responses: dict[str, Any] = {}
            for code, resp_obj in (op.get("responses") or {}).items():
                if not isinstance(resp_obj, dict):
                    continue
                entry: dict[str, Any] = {"description": str(resp_obj.get("description") or "")}
                if isinstance(resp_obj.get("schema"), dict):
                    entry["content"] = {"application/json": {"schema": _rewrite_refs(resp_obj["schema"])}}
                new_responses[str(code)] = entry

            new_op: dict[str, Any] = {
                **{k: v for k, v in op.items() if k not in {"parameters", "responses", "consumes", "produces"}},
                "parameters": new_params,
                "responses": new_responses or {"200": {"description": "OK"}},
            }
            if request_body is not None:
                new_op["requestBody"] = request_body
            new_path_item[method] = new_op
        if new_path_item:
            converted_paths[path_key] = new_path_item

    return {
        "openapi": "3.0.3",
        "info": {
            "title": str(info.get("title") or "Swagger Imported API"),
            "version": str(info.get("version") or "1.0.0"),
            "description": str(info.get("description") or ""),
        },
        **({"servers": servers} if servers else {}),
        "paths": converted_paths,
        "components": {
            "schemas": components_schemas,
            **({"securitySchemes": security_schemes} if security_schemes else {}),
        },
    }


def _postman_auth_to_hint(auth_obj: Any) -> dict[str, Any]:
    if not isinstance(auth_obj, dict):
        return {}
    atype = str(auth_obj.get("type") or "").strip().lower()
    if atype == "bearer":
        return {"auth_type": "bearer", "auth_config": {}}
    if atype == "basic":
        return {"auth_type": "basic", "auth_config": {}}
    if atype == "apikey":
        kv = {str(x.get("key") or ""): x.get("value") for x in (auth_obj.get("apikey") or []) if isinstance(x, dict)}
        return {
            "auth_type": "api_key",
            "auth_config": {
                "in": str(kv.get("in") or "header").lower(),
                "name": str(kv.get("key") or "X-API-Key"),
            },
        }
    return {}


def _infer_json_schema_and_sample(val: Any) -> dict[str, Any]:
    if isinstance(val, dict):
        props: dict[str, Any] = {}
        for k, v in val.items():
            props[str(k)] = _infer_json_schema_and_sample(v)
        return {"type": "object", "properties": props, "example": val}
    if isinstance(val, list):
        item_schema = _infer_json_schema_and_sample(val[0]) if val else {"type": "string"}
        return {"type": "array", "items": item_schema, "example": val}
    if isinstance(val, bool):
        return {"type": "boolean", "example": val}
    if isinstance(val, int):
        return {"type": "integer", "example": val}
    if isinstance(val, float):
        return {"type": "number", "example": val}
    return {"type": "string", "example": "" if val is None else str(val)}


def _parse_postman_url(raw_url: Any) -> tuple[str, str, list[dict[str, Any]]]:
    query_items: list[dict[str, Any]] = []
    if isinstance(raw_url, dict):
        protocol = str(raw_url.get("protocol") or "").strip()
        host_raw = raw_url.get("host")
        if isinstance(host_raw, list):
            host_str = ".".join(str(x) for x in host_raw if x)
        else:
            host_str = str(host_raw or "")
        path_raw = raw_url.get("path")
        if isinstance(path_raw, list):
            path_segs = [str(s) for s in path_raw if s is not None]
        else:
            path_segs = [s for s in str(path_raw or "").split("/") if s]
        for q in raw_url.get("query") or []:
            if isinstance(q, dict) and not q.get("disabled"):
                qname = str(q.get("key") or "").strip()
                if qname:
                    query_items.append(
                        {
                            "name": qname,
                            "in": "query",
                            "required": False,
                            "description": str(q.get("description") or ""),
                            "schema": {"type": "string", **({"example": str(q.get("value"))} if q.get("value") is not None else {})},
                        }
                    )
        raw_str = str(raw_url.get("raw") or "").strip()
        if not host_str and raw_str:
            return _parse_postman_url(raw_str)
        base_url = ""
        if host_str and not _POSTMAN_VAR_RE.search(host_str):
            scheme = protocol or "https"
            port = f":{raw_url['port']}" if raw_url.get("port") else ""
            base_url = f"{scheme}://{host_str}{port}"
        joined = "/" + "/".join(path_segs)
    else:
        raw_str = str(raw_url or "").strip()
        base_url = ""
        # Handle {{baseUrl}}/api/users cleanly
        m_var_prefix = re.match(r"^\{\{[A-Za-z0-9_.-]+\}\}(/.*)?$", raw_str)
        if m_var_prefix:
            joined = m_var_prefix.group(1) or "/"
            if "?" in joined:
                joined, qpart = joined.split("?", 1)
                for qk, qv in parse_qsl(qpart, keep_blank_values=True):
                    query_items.append({"name": qk, "in": "query", "required": False, "schema": {"type": "string", "example": qv}})
        else:
            with_scheme = raw_str if "://" in raw_str else f"https://{raw_str.lstrip('/')}"
            parsed = urlsplit(with_scheme)
            if parsed.netloc and not _POSTMAN_VAR_RE.search(parsed.netloc) and parsed.scheme in {"http", "https"}:
                base_url = f"{parsed.scheme}://{parsed.netloc}"
            joined = parsed.path or "/"
            for qk, qv in parse_qsl(parsed.query, keep_blank_values=True):
                query_items.append({"name": qk, "in": "query", "required": False, "schema": {"type": "string", "example": qv}})

    # Convert :id and {{id}} segments into OpenAPI {id}
    joined = _COLON_PATH_VAR_RE.sub(r"{\1}", joined)
    joined = _POSTMAN_VAR_RE.sub(r"{\1}", joined)
    if not joined.startswith("/"):
        joined = "/" + joined
    return base_url, joined, query_items


def _convert_postman_to_openapi3(doc: dict[str, Any], default_base_url: str = "") -> tuple[dict[str, Any], dict[str, Any]]:
    info = doc.get("info") if isinstance(doc.get("info"), dict) else {}
    suggested_auth = _postman_auth_to_hint(doc.get("auth"))
    paths: dict[str, Any] = {}
    detected_base_url = default_base_url.rstrip("/")

    def _walk(items: Any, folder_path: tuple[str, ...]) -> None:
        nonlocal detected_base_url
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            if isinstance(item.get("item"), list) and "request" not in item:
                sub_name = str(item.get("name") or "").strip()
                _walk(item["item"], (*folder_path, sub_name) if sub_name else folder_path)
                continue
            req = item.get("request")
            if isinstance(req, str):
                req = {"method": "GET", "url": req}
            if not isinstance(req, dict):
                continue

            if not suggested_auth and isinstance(req.get("auth"), dict):
                hint = _postman_auth_to_hint(req.get("auth"))
                if hint:
                    suggested_auth.update(hint)

            method = str(req.get("method") or "GET").strip().lower() or "get"
            if method not in _HTTP_METHODS_ORDER:
                method = "post"
            base_url, path_tmpl, params = _parse_postman_url(req.get("url"))
            if not detected_base_url and base_url:
                detected_base_url = base_url

            existing_path_vars = {p["name"] for p in params if p.get("in") == "path"}
            for pvar in re.findall(r"\{([^{}]+)\}", path_tmpl):
                if pvar not in existing_path_vars:
                    params.append({"name": pvar, "in": "path", "required": True, "schema": {"type": "string"}})
                    existing_path_vars.add(pvar)

            for hdr in req.get("header") or []:
                if not isinstance(hdr, dict) or hdr.get("disabled"):
                    continue
                hk = str(hdr.get("key") or "").strip()
                if not hk or hk.lower() in {"authorization", "content-type", "cookie"}:
                    continue
                params.append(
                    {
                        "name": hk,
                        "in": "header",
                        "required": False,
                        "schema": {"type": "string", **({"example": str(hdr.get("value"))} if hdr.get("value") else {})},
                    }
                )

            request_body: dict[str, Any] | None = None
            body = req.get("body")
            if isinstance(body, dict) and method not in {"get", "head", "options"}:
                mode = str(body.get("mode") or "").lower()
                if mode == "raw":
                    raw_text = str(body.get("raw") or "")
                    lang = str(((body.get("options") or {}).get("raw") or {}).get("language") or "").lower()
                    if lang == "json" or raw_text.lstrip().startswith(("{", "[")):
                        try:
                            parsed_json = json.loads(raw_text)
                            request_body = {"content": {"application/json": {"schema": _infer_json_schema_and_sample(parsed_json), "example": parsed_json}}}
                        except Exception:
                            request_body = {"content": {"text/plain": {"schema": {"type": "string", "example": raw_text}}}}
                    elif lang == "xml" or raw_text.lstrip().startswith("<"):
                        request_body = {"content": {"application/xml": {"schema": {"type": "string", "example": raw_text}}}}
                    elif raw_text:
                        request_body = {"content": {"text/plain": {"schema": {"type": "string", "example": raw_text}}}}
                elif mode == "urlencoded":
                    props = {}
                    for f in body.get("urlencoded") or []:
                        if isinstance(f, dict) and not f.get("disabled") and f.get("key"):
                            props[str(f["key"])] = {"type": "string", **({"example": str(f.get("value"))} if f.get("value") is not None else {})}
                    if props:
                        request_body = {"content": {"application/x-www-form-urlencoded": {"schema": {"type": "object", "properties": props}}}}
                elif mode == "formdata":
                    props = {}
                    for f in body.get("formdata") or []:
                        if not isinstance(f, dict) or f.get("disabled") or not f.get("key"):
                            continue
                        ftype = "binary" if f.get("type") == "file" else "string"
                        props[str(f["key"])] = {"type": "string", **({"format": "binary"} if ftype == "binary" else {})}
                    if props:
                        request_body = {"content": {"multipart/form-data": {"schema": {"type": "object", "properties": props}}}}

            op_name = str(item.get("name") or "").strip() or f"{method.upper()} {path_tmpl}"
            op_id = re.sub(r"[^A-Za-z0-9_]+", "_", op_name).strip("_") or f"{method}_{len(paths) + 1}"
            tag_label = "/".join(folder_path) if folder_path else str(info.get("name") or "default")
            op_obj: dict[str, Any] = {
                "operationId": op_id,
                "summary": op_name,
                "description": str(req.get("description") or item.get("description") or ""),
                "tags": [tag_label],
                "parameters": params,
                "responses": {"200": {"description": "OK"}},
            }
            if request_body is not None:
                op_obj["requestBody"] = request_body
            paths.setdefault(path_tmpl, {})[method] = op_obj

    _walk(doc.get("item"), ())
    openapi_doc: dict[str, Any] = {
        "openapi": "3.0.3",
        "info": {
            "title": str(info.get("name") or "Postman Imported API"),
            "version": "1.0.0",
            "description": str(info.get("description") or ""),
        },
        **({"servers": [{"url": detected_base_url}]} if detected_base_url else {}),
        "paths": paths,
    }
    return openapi_doc, suggested_auth


def parse_curl_to_spec(curl_text: str, *, default_base_url: str = "") -> dict[str, Any]:
    """Parse one cURL command into a normalized endpoint & auth description + OpenAPI 3.0 doc."""
    normalized = re.sub(r"\\\r?\n", " ", str(curl_text or "").strip())
    tokens = shlex.split(normalized)
    if not tokens or tokens[0].lower() != "curl":
        raise ValueError("不是有效的 cURL 命令（应以 curl 开头）")

    method = ""
    raw_url = ""
    headers: list[tuple[str, str]] = []
    data_chunks: list[str] = []
    form_fields: list[tuple[str, str]] = []
    basic_user = ""
    is_urlencoded = False

    idx = 1
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in {"-X", "--request"} and idx + 1 < len(tokens):
            method = tokens[idx + 1].upper()
            idx += 2
        elif tok.startswith("-X") and len(tok) > 2:
            method = tok[2:].upper()
            idx += 1
        elif tok in {"-H", "--header"} and idx + 1 < len(tokens):
            hdr = tokens[idx + 1]
            if ":" in hdr:
                hk, hv = hdr.split(":", 1)
                headers.append((hk.strip(), hv.strip()))
            idx += 2
        elif tok in {"-d", "--data", "--data-raw", "--data-binary", "--data-urlencode"} and idx + 1 < len(tokens):
            if tok == "--data-urlencode":
                is_urlencoded = True
            data_chunks.append(tokens[idx + 1])
            idx += 2
        elif tok in {"-F", "--form"} and idx + 1 < len(tokens):
            raw_f = tokens[idx + 1]
            if "=" in raw_f:
                fk, fv = raw_f.split("=", 1)
                form_fields.append((fk.strip(), fv.strip()))
            idx += 2
        elif tok in {"-u", "--user"} and idx + 1 < len(tokens):
            basic_user = tokens[idx + 1]
            idx += 2
        elif tok in {"--url"} and idx + 1 < len(tokens):
            raw_url = tokens[idx + 1]
            idx += 2
        elif not tok.startswith("-") and not raw_url:
            raw_url = tok
            idx += 1
        else:
            idx += 1

    if not raw_url:
        raise ValueError("cURL 命令中未找到目标 URL")
    if not method:
        method = "POST" if (data_chunks or form_fields) else "GET"

    parsed = urlsplit(raw_url if "://" in raw_url else f"https://{raw_url}")
    base_url = f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else default_base_url.rstrip("/")
    path_tmpl = parsed.path or "/"
    params: list[dict[str, Any]] = []
    for qk, qv in parse_qsl(parsed.query, keep_blank_values=True):
        params.append({"name": qk, "in": "query", "required": False, "schema": {"type": "string", "example": qv}})

    suggested_auth: dict[str, Any] = {}
    if basic_user:
        uname, _, pwd = basic_user.partition(":")
        suggested_auth = {
            "auth_type": "basic",
            "auth_config": {"username": uname},
            "auth_secrets": {"password": pwd} if pwd else {},
        }

    content_type = ""
    for hk, hv in headers:
        lk = hk.lower()
        if lk == "content-type":
            content_type = hv
            continue
        if lk == "authorization":
            if hv.lower().startswith("bearer "):
                suggested_auth = {"auth_type": "bearer", "auth_config": {}, "auth_secrets": {"token": hv[7:].strip()}}
            elif hv.lower().startswith("basic "):
                try:
                    decoded = base64.b64decode(hv[6:].strip()).decode("utf-8", errors="ignore")
                    uname, _, pwd = decoded.partition(":")
                    suggested_auth = {"auth_type": "basic", "auth_config": {"username": uname}, "auth_secrets": {"password": pwd} if pwd else {}}
                except Exception:
                    suggested_auth = {"auth_type": "basic", "auth_config": {}}
            continue
        if lk in {"x-api-key", "api-key", "x-token"}:
            suggested_auth = {"auth_type": "api_key", "auth_config": {"in": "header", "name": hk}, "auth_secrets": {"api_key": hv}}
            continue
        if lk in {"cookie", "host", "content-length"}:
            continue
        params.append({"name": hk, "in": "header", "required": False, "schema": {"type": "string", "example": hv}})

    request_body: dict[str, Any] | None = None
    body_text = "&".join(data_chunks) if is_urlencoded and len(data_chunks) > 1 else ("\n".join(data_chunks) if data_chunks else "")
    if form_fields:
        props = {
            k: ({"type": "string", "format": "binary"} if v.startswith("@") else {"type": "string", "example": v})
            for k, v in form_fields
        }
        request_body = {"content": {"multipart/form-data": {"schema": {"type": "object", "properties": props}}}}
    elif body_text:
        if "application/x-www-form-urlencoded" in content_type.lower() or is_urlencoded:
            props = {k: {"type": "string", "example": v} for k, v in parse_qsl(body_text, keep_blank_values=True)}
            request_body = {"content": {"application/x-www-form-urlencoded": {"schema": {"type": "object", "properties": props}}}}
        elif "xml" in content_type.lower() or body_text.lstrip().startswith("<"):
            request_body = {"content": {"application/xml": {"schema": {"type": "string", "example": body_text}}}}
        else:
            try:
                parsed_json = json.loads(body_text)
                request_body = {"content": {"application/json": {"schema": _infer_json_schema_and_sample(parsed_json), "example": parsed_json}}}
            except Exception:
                request_body = {"content": {"text/plain": {"schema": {"type": "string", "example": body_text}}}}

    op_name = f"{method} {path_tmpl}"
    op_id = re.sub(r"[^A-Za-z0-9_]+", "_", f"{method.lower()}_{path_tmpl.strip('/') or 'root'}").strip("_")
    op_obj: dict[str, Any] = {
        "operationId": op_id,
        "summary": op_name,
        "tags": ["cURL 导入"],
        "parameters": params,
        "responses": {"200": {"description": "OK"}},
    }
    if request_body is not None:
        op_obj["requestBody"] = request_body

    openapi_doc = {
        "openapi": "3.0.3",
        "info": {"title": f"cURL 导入 ({parsed.netloc or 'Custom API'})", "version": "1.0.0"},
        **({"servers": [{"url": base_url}]} if base_url else {}),
        "paths": {path_tmpl: {method.lower(): op_obj}},
    }
    return {"openapi_doc": openapi_doc, "base_url": base_url, "suggested_auth": suggested_auth}


def detect_and_convert_to_openapi_spec(
    raw_text: str,
    *,
    default_base_url: str = "",
    default_title: str = "",
) -> dict[str, Any]:
    """Auto-detect OpenAPI 3.x / Swagger 2.0 / Postman v2.x / cURL and convert to OpenAPI 3.0."""
    text = str(raw_text or "").strip()
    if not text:
        raise ValueError("导入内容不能为空")

    # 1. cURL command
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    cleaned_first = lines[0].lstrip() if lines else text.lstrip()
    if cleaned_first.lower().startswith("curl ") or cleaned_first.lower() == "curl":
        curl_res = parse_curl_to_spec("\n".join(lines), default_base_url=default_base_url)
        doc = curl_res["openapi_doc"]
        if default_title:
            doc["info"]["title"] = default_title
        return {
            "detected_format": "curl",
            "openapi_doc": doc,
            "base_url": curl_res["base_url"] or default_base_url,
            "suggested_name": str(doc["info"]["title"]),
            "suggested_auth": curl_res["suggested_auth"],
        }

    # 2. JSON / YAML structured formats
    parsed: Any = None
    if text.lstrip().startswith("{"):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
    if parsed is None:
        try:
            parsed = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ValueError(f"无法识别导入内容，既不是 cURL 也不是合法的 JSON/YAML: {exc}") from exc

    if not isinstance(parsed, dict):
        raise ValueError("导入的文档根节点必须是 JSON/YAML 对象或 cURL 命令")

    if str(parsed.get("openapi") or "").strip().startswith("3."):
        doc = parse_spec_text(text)
        servers = doc.get("servers") or []
        base_url = str(servers[0].get("url") or "").strip() if servers and isinstance(servers[0], dict) else default_base_url
        return {
            "detected_format": "openapi3",
            "openapi_doc": doc,
            "base_url": base_url,
            "suggested_name": str((doc.get("info") or {}).get("title") or default_title or "OpenAPI 服务"),
            "suggested_auth": {},
        }

    if str(parsed.get("swagger") or "").strip().startswith("2."):
        doc = _convert_swagger2_to_openapi3(parsed, default_base_url=default_base_url)
        servers = doc.get("servers") or []
        base_url = str(servers[0].get("url") or "").strip() if servers and isinstance(servers[0], dict) else default_base_url
        return {
            "detected_format": "swagger2",
            "openapi_doc": doc,
            "base_url": base_url,
            "suggested_name": str((doc.get("info") or {}).get("title") or default_title or "Swagger 2.0 服务"),
            "suggested_auth": {},
        }

    info = parsed.get("info") if isinstance(parsed.get("info"), dict) else {}
    schema_url = str(info.get("schema") or "")
    if "_postman_id" in info or "getpostman.com" in schema_url or (isinstance(parsed.get("item"), list) and "paths" not in parsed):
        doc, suggested_auth = _convert_postman_to_openapi3(parsed, default_base_url=default_base_url)
        servers = doc.get("servers") or []
        base_url = str(servers[0].get("url") or "").strip() if servers and isinstance(servers[0], dict) else default_base_url
        return {
            "detected_format": "postman",
            "openapi_doc": doc,
            "base_url": base_url,
            "suggested_name": str((doc.get("info") or {}).get("title") or default_title or "Postman 服务"),
            "suggested_auth": suggested_auth,
        }

    raise ValueError("未能识别文档格式，目前支持 OpenAPI 3.0/3.1、Swagger 2.0、Postman Collection 与 cURL")


def _normalize_summary_fields(raw: Any) -> list[list[str]]:
    out: list[list[str]] = []
    seen: set[str] = set()
    if not isinstance(raw, (list, tuple)):
        return out
    for item in raw:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            k = str(item[0] or "").strip()
            lbl = str(item[1] or k).strip() or k
        elif isinstance(item, dict):
            k = str(item.get("key") or item.get("field") or "").strip()
            lbl = str(item.get("label") or k).strip() or k
        elif isinstance(item, str):
            raw_s = item.strip()
            if ":" in raw_s:
                k, lbl = [p.strip() for p in raw_s.split(":", 1)]
                lbl = lbl or k
            else:
                k = lbl = raw_s
        else:
            continue
        if k and k not in seen:
            seen.add(k)
            out.append([k, lbl])
    return out


def build_custom_rpc_catalog(
    *,
    service_id: str,
    name: str,
    base_url: str,
    endpoints: list[dict[str, Any]],
    rpc_profile: dict[str, Any] | None = None,
    description: str = "",
    short_name: str = "",
    summary_fields: list[Any] | None = None,
) -> dict[str, Any]:
    """Normalize custom HTTP / RPC endpoints into a ProtocolCatalogStore payload."""
    clean_sid = slugify_service_id(service_id or name or "custom_svc")
    clean_base = validate_base_url(base_url)
    clean_name = str(name or clean_sid).strip()
    clean_short = str(short_name or clean_name)[:16].strip() or clean_sid.upper()[:16]
    clean_desc = str(description or f"{clean_name} 自定义 HTTP / RPC 业务接入").strip()
    merged_rpc_profile = dict(rpc_profile or {})
    service_summary_fields = _normalize_summary_fields(summary_fields)

    catalog: list[dict[str, Any]] = []
    high_risk_count = 0
    for idx, raw_ep in enumerate(endpoints or []):
        if not isinstance(raw_ep, dict):
            continue
        op_id = str(raw_ep.get("operation_id") or raw_ep.get("action") or raw_ep.get("name") or f"op_{idx + 1}").strip()
        op_id_clean = re.sub(r"[^A-Za-z0-9_.-]+", "_", op_id).strip("_") or f"op_{idx + 1}"
        action_val = str(raw_ep.get("action") or op_id_clean).strip()
        ep_name = str(raw_ep.get("name") or action_val or op_id_clean).strip()
        method = str(raw_ep.get("http_method") or raw_ep.get("method") or "POST").strip().upper() or "POST"
        path_tmpl = str(
            raw_ep.get("path_template")
            or raw_ep.get("path")
            or (merged_rpc_profile.get("rpc_path") if merged_rpc_profile.get("dispatch_mode") == "rpc" else "/")
        ).strip() or "/"
        if not path_tmpl.startswith("/"):
            path_tmpl = "/" + path_tmpl

        raw_fields = raw_ep.get("fields") if isinstance(raw_ep.get("fields"), list) else []
        fields: list[dict[str, Any]] = []
        param_locations: dict[str, str] = {}
        sample_payload: dict[str, Any] = dict(raw_ep.get("sample_payload") or {}) if isinstance(raw_ep.get("sample_payload"), dict) else {}

        for rf in raw_fields:
            if not isinstance(rf, dict):
                continue
            fname = str(rf.get("name") or "").strip()
            if not fname:
                continue
            loc = str(rf.get("location") or ("query" if method in {"GET", "HEAD", "OPTIONS"} else "body")).strip().lower()
            fields.append(
                {
                    "name": fname,
                    "label": str(rf.get("label") or fname),
                    "type": str(rf.get("type") or "string"),
                    "required": bool(rf.get("required", loc == "path")),
                    "default": rf.get("default"),
                    "placeholder": str(rf.get("placeholder") or rf.get("example") or ""),
                    "help_text": str(rf.get("help_text") or rf.get("description") or "").strip(),
                    "aliases": list(rf.get("aliases") or []),
                    "location": loc,
                }
            )
            param_locations[fname] = loc
            if rf.get("default") is not None:
                sample_payload.setdefault(fname, rf["default"])

        # Backfill template variables from path_template if omitted
        for var in re.findall(r"\{([^{}]+)\}", path_tmpl):
            if var not in param_locations:
                param_locations[var] = "path"
                fields.append(
                    {
                        "name": var,
                        "label": var,
                        "type": "string",
                        "required": True,
                        "default": None,
                        "placeholder": "",
                        "help_text": "路径参数",
                        "aliases": [],
                        "location": "path",
                    }
                )

        is_destructive = bool(
            raw_ep.get("is_destructive")
            or method == "DELETE"
            or any(kw in action_val.lower() for kw in _HIGH_RISK_KW)
        )
        access_level = str(raw_ep.get("access_level") or ("high_risk" if is_destructive else ("read" if method == "GET" else "write"))).lower()
        if access_level == "high_risk":
            high_risk_count += 1
        category = str(raw_ep.get("category") or "自定义接口").strip() or "自定义接口"
        ep_summary = _normalize_summary_fields(raw_ep.get("summary_fields")) or service_summary_fields

        catalog.append(
            {
                "api_id": f"{clean_sid}_{op_id_clean}",
                "service_type": clean_sid,
                "service_name": clean_sid,
                "protocol": "custom_http_rpc",
                "protocol_id": "custom_http_rpc",
                "name": ep_name,
                "category": category,
                "subcategory": "",
                "path": [category],
                "command": op_id_clean,
                "raw_command": action_val,
                "action": action_val,
                "version": str(raw_ep.get("version") or merged_rpc_profile.get("version") or ""),
                "http_method": method,
                "path_template": path_tmpl,
                "param_locations": param_locations,
                "endpoint": clean_base,
                "description": str(raw_ep.get("description") or ep_name).strip(),
                "risk_level": "high" if access_level == "high_risk" else ("low" if access_level == "read" else "medium"),
                "is_destructive": is_destructive,
                "access_level": access_level,
                "fields": fields,
                "sample_payload": sample_payload,
                **({"summary_fields": ep_summary} if ep_summary else {}),
                **({"rpc_profile": merged_rpc_profile} if merged_rpc_profile else {}),
            }
        )

    if not catalog:
        raise ValueError("请至少添加 1 个接口条目")

    spec_hash = hashlib.sha256(
        json.dumps({"sid": clean_sid, "catalog": catalog, "rpc": merged_rpc_profile}, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return {
        "service_id": clean_sid,
        "name": clean_name,
        "short_name": clean_short,
        "description": clean_desc,
        "base_url": clean_base,
        "spec_hash": spec_hash,
        "endpoints": catalog,
        "api_count": len(catalog),
        "high_risk_count": high_risk_count,
        "rpc_profile": merged_rpc_profile,
        "summary_fields": service_summary_fields,
    }
