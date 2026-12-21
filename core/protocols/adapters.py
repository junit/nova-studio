"""Transitional adapters mapping legacy BaseTimApi & request_options into core.protocols contracts."""

from __future__ import annotations

import time
from typing import Any

from .driver import extract_path_template_vars
from .models import (
    BodyVariantSpec,
    CanonicalRequest,
    ExecutionContext,
    OperationRef,
    OperationSpec,
    ParameterSpec,
    ResolvedCredentialProfile,
)
from .registry import protocol_registry
from .transport import GuardedHttpTransport, HttpTransport

_PROTO_ALIASES: dict[str, str] = {
    "openapi": "openapi_http",
    "openapi_http": "openapi_http",
    "aliyun": "aliyun_acs3",
    "aliyun_acs3": "aliyun_acs3",
    "acs3": "aliyun_acs3",
    "api3": "tc_api3",
    "tc_api3": "tc_api3",
    "rest": "tc_im_v4",
    "tc_im_v4": "tc_im_v4",
}

_BODYLESS_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "DELETE"})


def protocol_id_for_api(api_meta: Any) -> str:
    """Resolve canonical protocol_id from an OperationSpec, BaseTimApi, or service hint."""
    if isinstance(api_meta, OperationSpec):
        return api_meta.protocol_id

    raw_proto = str(getattr(api_meta, "protocol", "") or "").strip().lower()
    if raw_proto:
        if raw_proto in _PROTO_ALIASES:
            return _PROTO_ALIASES[raw_proto]
        if protocol_registry.get(raw_proto) is not None:
            return raw_proto

    from core.service_registry import is_openapi_protocol, is_rest_protocol

    if is_openapi_protocol(api_meta):
        return "openapi_http"
    service_type = str(getattr(api_meta, "service_type", "") or "im").strip().lower() or "im"
    if is_rest_protocol(service_type):
        return "tc_im_v4"
    return "tc_api3"


def _field_to_param_spec(field_obj: Any, location: str) -> ParameterSpec:
    name = str(getattr(field_obj, "name", "") or "")
    label = str(getattr(field_obj, "label", "") or "")
    help_text = str(getattr(field_obj, "help_text", "") or "")
    desc = help_text or label
    raw_enum = getattr(field_obj, "enum", None)
    enum_tuple = tuple(raw_enum) if isinstance(raw_enum, (list, tuple)) else ()
    raw_aliases = getattr(field_obj, "aliases", None)
    aliases_tuple = tuple(str(a) for a in raw_aliases) if isinstance(raw_aliases, (list, tuple)) else ()
    explode_val = getattr(field_obj, "explode", None)
    return ParameterSpec(
        name=name,
        location=location,  # type: ignore[arg-type]
        type=str(getattr(field_obj, "type", "string") or "string"),
        required=bool(getattr(field_obj, "required", False)) or location == "path",
        default=getattr(field_obj, "default", None),
        description=desc,
        enum=enum_tuple,
        format=str(getattr(field_obj, "format", "") or ""),
        style=str(getattr(field_obj, "style", "") or ""),
        explode=explode_val if isinstance(explode_val, bool) else None,
        aliases=aliases_tuple,
    )


def api_meta_to_operation_spec(api_meta: Any) -> OperationSpec:
    """Convert a legacy BaseTimApi/DynamicTimApi instance into an OperationSpec."""
    if isinstance(api_meta, OperationSpec):
        return api_meta

    protocol_id = protocol_id_for_api(api_meta)
    service_id = (
        str(
            getattr(api_meta, "service_type", "")
            or getattr(api_meta, "service_name", "")
            or "im"
        )
        .strip()
        .lower()
        or "im"
    )
    operation_id = (
        str(
            getattr(api_meta, "api_id", "")
            or getattr(api_meta, "command", "")
            or getattr(api_meta, "action", "")
            or "operation"
        ).strip()
    )

    http_method = str(getattr(api_meta, "http_method", "") or "POST").strip().upper() or "POST"
    path_template = str(getattr(api_meta, "path_template", "") or "").strip()
    if not path_template:
        if protocol_id == "tc_im_v4":
            svc_name = str(getattr(api_meta, "service_name", "") or "").strip()
            cmd = str(getattr(api_meta, "command", "") or "").strip()
            if cmd.startswith("v4/"):
                path_template = "/" + cmd
            elif svc_name and cmd:
                path_template = f"/v4/{svc_name}/{cmd}"
            else:
                path_template = "/"
        else:
            path_template = "/"

    param_locations: dict[str, str] = dict(getattr(api_meta, "param_locations", {}) or {})
    template_vars = set(extract_path_template_vars(path_template))

    path_params: list[ParameterSpec] = []
    query_params: list[ParameterSpec] = []
    header_params: list[ParameterSpec] = []
    cookie_params: list[ParameterSpec] = []
    body_params: list[ParameterSpec] = []

    for f in getattr(api_meta, "fields", None) or ():
        fname = str(getattr(f, "name", "") or "")
        if not fname:
            continue
        raw_loc = str(getattr(f, "location", "") or param_locations.get(fname) or "").strip().lower()
        if not raw_loc:
            if fname in template_vars:
                raw_loc = "path"
            elif protocol_id in {"openapi_http", "aliyun_acs3"} and http_method in _BODYLESS_METHODS:
                raw_loc = "query"
            else:
                raw_loc = "body"

        spec = _field_to_param_spec(f, raw_loc if raw_loc in {"path", "query", "header", "cookie", "body"} else "body")
        if spec.location == "path":
            path_params.append(spec)
        elif spec.location == "query":
            query_params.append(spec)
        elif spec.location == "header":
            header_params.append(spec)
        elif spec.location == "cookie":
            cookie_params.append(spec)
        else:
            body_params.append(spec)

    body_mode = str(getattr(api_meta, "request_body_mode", "") or "").strip().lower()
    content_type = str(getattr(api_meta, "request_content_type", "") or "").strip()
    if not body_mode:
        if protocol_id in {"tc_im_v4", "tc_api3"} or body_params:
            body_mode = "json"
        else:
            body_mode = "none"
    if not content_type and body_mode == "json":
        content_type = "application/json"

    body_variants: tuple[BodyVariantSpec, ...] = ()
    if body_mode != "none" or body_params:
        body_variants = (
            BodyVariantSpec(
                media_type=content_type or "application/json",
                body_mode=body_mode if body_mode in {"none", "json", "form-data", "urlencoded", "raw", "binary"} else "json",  # type: ignore[arg-type]
                schema_type=str(getattr(api_meta, "request_body_schema_type", "") or "object"),
                fields=tuple(body_params),
                sample=getattr(api_meta, "request_body_sample", None) or getattr(api_meta, "sample_payload", None),
            ),
        )

    protocol_meta: dict[str, Any] = {}
    if protocol_id == "tc_im_v4":
        protocol_meta = {
            "service_name": str(getattr(api_meta, "service_name", "") or ""),
            "command": str(getattr(api_meta, "command", "") or ""),
        }
    elif protocol_id == "tc_api3":
        from core.service_registry import default_version_for_service

        svc = str(getattr(api_meta, "service_name", "") or service_id).strip().lower()
        protocol_meta = {
            "service": svc,
            "action": str(getattr(api_meta, "action", "") or getattr(api_meta, "command", "") or operation_id),
            "version": str(getattr(api_meta, "version", "") or default_version_for_service(svc)),
        }
    elif protocol_id == "aliyun_acs3":
        protocol_meta = {
            "product": str(getattr(api_meta, "service_name", "") or service_id).strip().lower(),
            "action": str(getattr(api_meta, "action", "") or getattr(api_meta, "command", "") or operation_id),
            "version": str(getattr(api_meta, "version", "") or ""),
            "style": str(getattr(api_meta, "style", "") or ("roa" if path_template not in {"", "/"} else "rpc")).lower(),
        }
    elif protocol_id == "custom_http_rpc":
        raw_rpc = getattr(api_meta, "rpc_profile", None)
        if not isinstance(raw_rpc, dict):
            raw_data = getattr(api_meta, "_data", None)
            if isinstance(raw_data, dict) and isinstance(raw_data.get("rpc_profile"), dict):
                raw_rpc = raw_data.get("rpc_profile")
        protocol_meta = {
            "action": str(getattr(api_meta, "action", "") or getattr(api_meta, "command", "") or operation_id),
            "version": str(getattr(api_meta, "version", "") or ""),
            **({"rpc_profile": dict(raw_rpc)} if isinstance(raw_rpc, dict) and raw_rpc else {}),
        }

    summary_fields: tuple[tuple[str, str], ...] = ()
    raw_summary = getattr(api_meta, "summary_fields", None)
    if not raw_summary and isinstance(getattr(api_meta, "_data", None), dict):
        raw_summary = api_meta._data.get("summary_fields")
    if isinstance(raw_summary, (list, tuple)) and raw_summary:
        pairs: list[tuple[str, str]] = []
        for pair in raw_summary:
            if isinstance(pair, (list, tuple)) and len(pair) >= 2 and str(pair[0]).strip():
                pairs.append((str(pair[0]).strip(), str(pair[1] or pair[0]).strip()))
        summary_fields = tuple(pairs)
    if not summary_fields:
        try:
            from core.service_registry import SERVICE_DESCRIPTOR_MAP

            desc = SERVICE_DESCRIPTOR_MAP.get(service_id)
            if desc is not None:
                summary_fields = desc.summary_fields
        except Exception:
            pass

    raw_access = str(getattr(api_meta, "access_level", "") or "").strip().lower()
    if raw_access not in {"read", "write", "high_risk"}:
        raw_access = "high_risk" if getattr(api_meta, "is_destructive", False) else "write"

    raw_path = getattr(api_meta, "path", ()) or ()
    return OperationSpec(
        ref=OperationRef(service_id=service_id, operation_id=operation_id),
        protocol_id=protocol_id,
        name=str(getattr(api_meta, "name", "") or operation_id),
        description=str(getattr(api_meta, "description", "") or ""),
        category=str(getattr(api_meta, "category", "") or ""),
        subcategory=str(getattr(api_meta, "subcategory", "") or ""),
        path=tuple(str(p) for p in raw_path),
        http_method=http_method,
        path_template=path_template,
        path_params=tuple(path_params),
        query_params=tuple(query_params),
        header_params=tuple(header_params),
        cookie_params=tuple(cookie_params),
        body_variants=body_variants,
        access_level=raw_access,  # type: ignore[arg-type]
        is_destructive=bool(getattr(api_meta, "is_destructive", False)),
        doc_url=str(getattr(api_meta, "doc_url", "") or ""),
        summary_fields=summary_fields,
        protocol_meta=protocol_meta,
    )


def _format_query_list_values(
    key: str,
    values: list[Any],
    *,
    style: str = "",
    explode: bool | None = None,
) -> list[tuple[str, str]]:
    clean = [
        "true" if isinstance(sub, bool) and sub else ("false" if isinstance(sub, bool) else str(sub))
        for sub in values
        if sub is not None and str(sub) != ""
    ]
    if not clean:
        return []
    eff_style = str(style or "form").strip()
    if isinstance(explode, bool):
        eff_explode = explode
    else:
        eff_explode = eff_style not in {"spaceDelimited", "pipeDelimited"}
    if not eff_explode:
        if eff_style == "spaceDelimited":
            return [(key, " ".join(clean))]
        if eff_style == "pipeDelimited":
            return [(key, "|".join(clean))]
        return [(key, ",".join(clean))]
    return [(key, sub) for sub in clean]


def _extract_kv_pairs(
    raw: Any,
    *,
    param_specs: dict[str, ParameterSpec] | None = None,
) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                if item.get("enabled") is False:
                    continue
                k = str(item.get("key") or "").strip()
                v = item.get("value")
                if not k or v is None:
                    continue
                if isinstance(v, list):
                    spec = (param_specs or {}).get(k)
                    style = str(item.get("style") or (spec.style if spec else "") or "form")
                    raw_explode = item.get("explode")
                    explode = (
                        raw_explode
                        if isinstance(raw_explode, bool)
                        else (spec.explode if spec else None)
                    )
                    pairs.extend(_format_query_list_values(k, v, style=style, explode=explode))
                elif str(v) != "":
                    pairs.append((k, "true" if isinstance(v, bool) and v else ("false" if isinstance(v, bool) else str(v))))
            elif isinstance(item, (tuple, list)) and len(item) == 2:
                k = str(item[0] or "").strip()
                if k and item[1] is not None:
                    pairs.append((k, str(item[1])))
    elif isinstance(raw, dict):
        for k, v in raw.items():
            key_str = str(k or "").strip()
            if not key_str or v is None:
                continue
            if isinstance(v, list):
                spec = (param_specs or {}).get(key_str)
                pairs.extend(
                    _format_query_list_values(
                        key_str,
                        v,
                        style=(spec.style if spec else "") or "form",
                        explode=(spec.explode if spec else None),
                    )
                )
            elif str(v) != "":
                pairs.append((key_str, "true" if isinstance(v, bool) and v else ("false" if isinstance(v, bool) else str(v))))
    return pairs


def _extract_headers_dict(raw: Any) -> dict[str, str]:
    headers: dict[str, str] = {}
    if isinstance(raw, list):
        for row in raw:
            if not isinstance(row, dict) or row.get("enabled") is False:
                continue
            k = str(row.get("key") or "").strip()
            v = row.get("value")
            if k and v is not None and str(v).strip():
                headers[k] = str(v)
    elif isinstance(raw, dict):
        for k, v in raw.items():
            ks = str(k or "").strip()
            if ks and v is not None and str(v).strip():
                headers[ks] = str(v)
    return headers


def request_options_to_canonical_request(
    op: OperationSpec,
    payload: dict[str, Any] | None = None,
    request_options: dict[str, Any] | None = None,
) -> CanonicalRequest:
    """Convert Workbench ``request_options`` or legacy flat ``payload`` to CanonicalRequest."""
    if not isinstance(request_options, dict) or not request_options:
        return CanonicalRequest.from_flat_dict(op, payload or {})

    path_params: dict[str, Any] = {}
    if isinstance(request_options.get("path_params"), dict):
        for k, v in request_options["path_params"].items():
            if v is not None and str(v).strip() != "":
                path_params[str(k)] = v

    query_spec_map = {p.name: p for p in op.query_params}
    query_params = _extract_kv_pairs(request_options.get("query_params"), param_specs=query_spec_map)
    headers = _extract_headers_dict(request_options.get("headers"))
    cookies = _extract_kv_pairs(request_options.get("cookies"))

    body_mode = str(request_options.get("body_mode") or "auto").strip().lower()
    body_json = request_options.get("body_json")
    body_text = (
        request_options.get("body_text")
        if request_options.get("body_text") is not None
        else request_options.get("body_raw")
    )
    raw_form = (
        request_options.get("body_form_fields")
        if request_options.get("body_form_fields") is not None
        else (
            request_options.get("form_fields")
            if request_options.get("form_fields") is not None
            else (
                request_options.get("body_form_data")
                if request_options.get("body_form_data") is not None
                else request_options.get("body_urlencoded")
            )
        )
    )
    body_form_fields = list(raw_form) if isinstance(raw_form, list) else []
    body_binary = (
        dict(request_options["body_binary"])
        if isinstance(request_options.get("body_binary"), dict)
        else None
    )
    content_type = str(request_options.get("content_type") or "").strip()
    auth_override = (
        dict(request_options["auth_override"])
        if isinstance(request_options.get("auth_override"), dict)
        else None
    )

    timeout: float | None = None
    if request_options.get("timeout") is not None:
        try:
            timeout = max(1.0, min(120.0, float(request_options["timeout"])))
        except (TypeError, ValueError):
            timeout = None

    return CanonicalRequest(
        path_params=path_params,
        query_params=query_params,
        headers=headers,
        cookies=cookies,
        body_mode=body_mode,
        body_json=body_json,
        body_text=str(body_text) if body_text is not None else None,
        body_form_fields=body_form_fields,
        body_binary=body_binary,
        content_type=content_type,
        auth_override=auth_override,
        timeout=timeout,
    )


def _extract_identity_fields(data: Any, keys: tuple[str, ...]) -> dict[str, Any]:
    """Recursively pull safe non-secret caller-identity fields from STS response objects."""
    found: dict[str, Any] = {}
    if not isinstance(data, dict):
        return found
    for k in keys:
        if k in data and data[k] not in (None, ""):
            found[k] = data[k]
    for nested_key in ("Response", "GetCallerIdentityResponse", "GetCallerIdentityResult", "data", "result"):
        sub = data.get(nested_key)
        if isinstance(sub, dict):
            sub_found = _extract_identity_fields(sub, keys)
            for k, v in sub_found.items():
                found.setdefault(k, v)
    return found


def test_provider_profile(
    profile: dict[str, Any],
    *,
    transport: HttpTransport | None = None,
    ctx: ExecutionContext | None = None,
) -> dict[str, Any]:
    """Verify a Tier-1 cloud provider profile via live STS caller identity or token exchange."""
    from .drivers import AliyunAcs3Driver, OpenApiHttpDriver, TencentApi3Driver
    from .tokens import JwtAssertionTokenProvider, OAuth2ClientCredentialsTokenProvider

    t0 = time.monotonic()
    provider = str(profile.get("provider") or "").strip().lower()
    auth_scheme = str(profile.get("auth_scheme") or "").strip().lower()
    region = str(profile.get("region") or "").strip()
    endpoint = str(profile.get("endpoint") or "").strip()
    auth_config = dict(profile.get("auth_config") or {})
    auth_secrets = dict(profile.get("auth_secrets") or {})
    extra = dict(profile.get("extra") or {})

    eff_transport = transport or GuardedHttpTransport()

    def _finish(
        *,
        ok: bool,
        http_status: int | None = None,
        identity: dict[str, Any] | None = None,
        error_code: str = "",
        error_message: str = "",
    ) -> dict[str, Any]:
        return {
            "ok": bool(ok),
            "provider": provider,
            "auth_scheme": auth_scheme,
            "http_status": http_status,
            "cost_ms": max(1, int((time.monotonic() - t0) * 1000)),
            "identity": dict(identity or {}),
            "error_code": str(error_code or ""),
            "error_message": str(error_message or ""),
        }

    # Normalize endpoint / auth_config without mutating caller dict.
    # STS probes always target the provider's STS endpoint unless explicitly overridden via extra.sts_endpoint.
    probe_auth_config = dict(auth_config)
    extra_sts_endpoint = str(extra.get("sts_endpoint") or "").strip()
    probe_endpoint = ""
    probe_region = region
    if provider == "alibaba_cloud" or auth_scheme in {"acs3_hmac_sha256", "aliyun_acs3"}:
        if extra_sts_endpoint:
            probe_endpoint = extra_sts_endpoint
        elif endpoint and "sts." in endpoint.lower():
            probe_endpoint = endpoint
        else:
            probe_endpoint = "https://sts.aliyuncs.com"
        probe_region = region or "cn-hangzhou"
    elif provider == "tencent_cloud" or auth_scheme == "tc3_hmac_sha256":
        if extra_sts_endpoint:
            probe_endpoint = extra_sts_endpoint
        elif endpoint and "sts." in endpoint.lower():
            probe_endpoint = endpoint
        else:
            probe_endpoint = "https://sts.tencentcloudapi.com"
        probe_region = region or "ap-guangzhou"
    elif provider == "aws" or auth_scheme == "aws_sigv4":
        probe_region = region or str(auth_config.get("region") or "us-east-1").strip() or "us-east-1"
        if extra_sts_endpoint:
            probe_endpoint = extra_sts_endpoint
        elif endpoint and "sts." in endpoint.lower():
            probe_endpoint = endpoint
        else:
            probe_endpoint = f"https://sts.{probe_region}.amazonaws.com"
        if probe_endpoint and not probe_endpoint.lower().startswith(("http://", "https://")):
            probe_endpoint = f"https://{probe_endpoint}"
        probe_auth_config["service"] = "sts"
        probe_auth_config["region"] = probe_region
    else:
        probe_endpoint = endpoint

    resolved_profile = ResolvedCredentialProfile(
        env_id=str(profile.get("profile_id") or "default"),
        env_name=str(profile.get("name") or profile.get("profile_id") or "default"),
        env_tag=str(profile.get("tag") or "PROD"),
        region=probe_region,
        endpoint=probe_endpoint,
        auth_scheme=auth_scheme,
        auth_config=probe_auth_config,
        auth_secrets=auth_secrets,
        extra=extra,
    )

    try:
        if provider == "alibaba_cloud" or auth_scheme in {"acs3_hmac_sha256", "aliyun_acs3"}:
            op = OperationSpec(
                ref=OperationRef(service_id="sts", operation_id="GetCallerIdentity"),
                protocol_id="aliyun_acs3",
                name="GetCallerIdentity",
                http_method="POST",
                path_template="/",
                access_level="read",
                protocol_meta={
                    "style": "rpc",
                    "product": "Sts",
                    "action": "GetCallerIdentity",
                    "version": "2015-04-01",
                },
            )
            res = AliyunAcs3Driver().execute(
                op, CanonicalRequest(), resolved_profile, eff_transport, ctx=ctx
            )
            identity = _extract_identity_fields(
                res.payload.data, ("AccountId", "Arn", "UserId", "IdentityType")
            )
            return _finish(
                ok=res.ok,
                http_status=res.http_status,
                identity=identity,
                error_code=res.error.code if res.error else "",
                error_message=res.error.message if res.error else "",
            )

        if provider == "tencent_cloud" or auth_scheme == "tc3_hmac_sha256":
            op = OperationSpec(
                ref=OperationRef(service_id="sts", operation_id="GetCallerIdentity"),
                protocol_id="tc_api3",
                name="GetCallerIdentity",
                http_method="POST",
                path_template="/",
                access_level="read",
                protocol_meta={
                    "service": "sts",
                    "action": "GetCallerIdentity",
                    "version": "2018-08-13",
                },
            )
            res = TencentApi3Driver().execute(
                op, CanonicalRequest(), resolved_profile, eff_transport, ctx=ctx
            )
            identity = _extract_identity_fields(
                res.payload.data, ("AccountId", "Arn", "UserId", "Type")
            )
            return _finish(
                ok=res.ok,
                http_status=res.http_status,
                identity=identity,
                error_code=res.error.code if res.error else "",
                error_message=res.error.message if res.error else "",
            )

        if provider == "aws" or auth_scheme == "aws_sigv4":
            op = OperationSpec(
                ref=OperationRef(service_id="sts", operation_id="GetCallerIdentity"),
                protocol_id="openapi_http",
                name="GetCallerIdentity",
                http_method="GET",
                path_template="/",
                query_params=(
                    ParameterSpec(name="Action", location="query", required=True),
                    ParameterSpec(name="Version", location="query", required=True),
                ),
                access_level="read",
            )
            req = CanonicalRequest(
                query_params=[
                    ("Action", "GetCallerIdentity"),
                    ("Version", "2011-06-15"),
                ]
            )
            res = OpenApiHttpDriver().execute(
                op, req, resolved_profile, eff_transport, ctx=ctx
            )
            aws_data = (
                res.payload.parsed_data
                if isinstance(res.payload.parsed_data, dict)
                else res.payload.data
            )
            identity = _extract_identity_fields(
                aws_data, ("Account", "Arn", "UserId")
            )
            return _finish(
                ok=res.ok,
                http_status=res.http_status,
                identity=identity,
                error_code=res.error.code if res.error else "",
                error_message=res.error.message if res.error else "",
            )

        if provider == "gcp" or auth_scheme == "gcp_service_account":
            cached = JwtAssertionTokenProvider().acquire(
                resolved_profile, eff_transport, ctx=ctx, force_refresh=True
            )
            client_email = str(
                auth_secrets.get("client_email") or auth_config.get("client_email") or ""
            ).strip()
            expires_in = max(0, int(cached.expires_at - time.time()))
            return _finish(
                ok=True,
                http_status=200,
                identity={
                    "client_email": client_email,
                    "token_type": cached.token_type,
                    "expires_in": expires_in,
                },
            )

        if provider == "azure" or auth_scheme == "oauth2_client_credentials":
            cached = OAuth2ClientCredentialsTokenProvider().acquire(
                resolved_profile, eff_transport, ctx=ctx, force_refresh=True
            )
            tenant_id = str(
                auth_config.get("tenant_id") or auth_secrets.get("tenant_id") or ""
            ).strip()
            expires_in = max(0, int(cached.expires_at - time.time()))
            return _finish(
                ok=True,
                http_status=200,
                identity={
                    **({"tenant_id": tenant_id} if tenant_id else {}),
                    "token_type": cached.token_type,
                    "expires_in": expires_in,
                },
            )

        return _finish(
            ok=False,
            error_code="UNSUPPORTED_PROVIDER",
            error_message="该账号类型暂不支持直接探活，请绑定服务后通过服务测试连接验证",
        )
    except Exception as exc:
        return _finish(
            ok=False,
            error_code="PROBE_FAILED",
            error_message=str(exc) or type(exc).__name__,
        )


def test_auth_configuration(
    *,
    auth_scheme: str,
    auth_config: dict[str, Any] | None = None,
    auth_secrets: dict[str, Any] | None = None,
    endpoint: str = "",
    provider: str = "",
    region: str = "",
    transport: HttpTransport | None = None,
    ctx: ExecutionContext | None = None,
) -> dict[str, Any]:
    """Verify service-level authentication configuration (login exchange, OAuth2, HMAC dry-run, cloud STS)."""
    from .models import CompiledHttpRequest
    from .signers import HmacTemplateSigner, default_signer_registry
    from .tokens import JwtAssertionTokenProvider, OAuth2ClientCredentialsTokenProvider

    t0 = time.monotonic()
    clean_scheme = str(auth_scheme or "none").strip().lower() or "none"
    cfg = dict(auth_config or {})
    sec = dict(auth_secrets or {})
    eff_transport = transport or GuardedHttpTransport()

    def _result(
        *,
        ok: bool,
        message: str,
        error_code: str = "",
        http_status: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {
            "ok": bool(ok),
            "auth_scheme": clean_scheme,
            "http_status": http_status,
            "cost_ms": max(1, int((time.monotonic() - t0) * 1000)),
            "message": str(message or ""),
            "error_code": str(error_code or ""),
            "details": dict(details or {}),
        }

    if clean_scheme in {"aws_sigv4", "acs3_hmac_sha256", "aliyun_acs3", "tc3_hmac_sha256"}:
        res = test_provider_profile(
            {
                "profile_id": "auth_probe",
                "name": "auth_probe",
                "provider": provider,
                "region": region,
                "endpoint": endpoint,
                "auth_scheme": clean_scheme,
                "auth_config": cfg,
                "auth_secrets": sec,
            },
            transport=eff_transport,
            ctx=ctx,
        )
        ident = res.get("identity") or {}
        if res.get("ok"):
            ident_hint = next(
                (
                    f"{k}={v}"
                    for k, v in ident.items()
                    if v and k in ("AccountId", "Account", "Arn", "UserId")
                ),
                "",
            )
            msg = f"云账号验签通过{f'（{ident_hint}）' if ident_hint else ''}"
        else:
            msg = str(res.get("error_message") or "云账号验签失败")
        return _result(
            ok=bool(res.get("ok")),
            message=msg,
            error_code=str(res.get("error_code") or ""),
            http_status=res.get("http_status"),
            details={"identity": ident},
        )

    profile = ResolvedCredentialProfile(
        env_id=f"auth_test_{clean_scheme}",
        env_name="Auth Test",
        env_tag="PROD",
        endpoint=str(endpoint or "").strip(),
        region=str(region or "").strip(),
        auth_scheme=clean_scheme,
        auth_config=cfg,
        auth_secrets=sec,
    )

    try:
        if clean_scheme in {"endpoint_login", "oauth2_client_credentials"}:
            cached = OAuth2ClientCredentialsTokenProvider().acquire(
                profile, eff_transport, ctx=ctx, force_refresh=True
            )
            expires_in = max(0, int(cached.expires_at - time.time()))
            verb = "登录成功" if clean_scheme == "endpoint_login" else "换票成功"
            return _result(
                ok=True,
                http_status=200,
                message=f"{verb}，已拿到 Token（有效 {expires_in} 秒）",
                details={
                    "token_type": cached.token_type,
                    "expires_in": expires_in,
                    "token_source": str(cfg.get("token_source") or "json"),
                    "token_in": str(cfg.get("token_in") or "header"),
                },
            )

        if clean_scheme == "gcp_service_account":
            cached = JwtAssertionTokenProvider().acquire(
                profile, eff_transport, ctx=ctx, force_refresh=True
            )
            expires_in = max(0, int(cached.expires_at - time.time()))
            return _result(
                ok=True,
                http_status=200,
                message=f"换票成功，已拿到 Token（有效 {expires_in} 秒）",
                details={
                    "token_type": cached.token_type,
                    "expires_in": expires_in,
                    "client_email": str(sec.get("client_email") or cfg.get("client_email") or ""),
                },
            )

        if clean_scheme == "hmac_template":
            signer = HmacTemplateSigner()
            compiled_live = CompiledHttpRequest(
                method="POST",
                base_and_path=(str(endpoint or "").strip() or "https://api.example.com") + "/ping",
                body_bytes=b'{"ping":true}',
            )
            signer.apply(compiled_live, profile, include_secrets=True)
            compiled_preview = CompiledHttpRequest(
                method="POST",
                base_and_path=(str(endpoint or "").strip() or "https://api.example.com") + "/ping",
                body_bytes=b'{"ping":true}',
            )
            signer.apply(compiled_preview, profile, include_secrets=False)
            return _result(
                ok=True,
                message="签名模板验签通过（已验证密钥及签名头生成）",
                details={
                    "algorithm": str(cfg.get("algorithm") or "sha256"),
                    "encoding": str(cfg.get("encoding") or "hex"),
                    "signed_headers": list(compiled_preview.headers.keys()),
                },
            )

        signer = default_signer_registry().get(clean_scheme)
        if signer is None:
            return _result(
                ok=False,
                error_code="UNSUPPORTED_AUTH_SCHEME",
                message=f"未知鉴权类型: {clean_scheme}",
            )
        sample_req = CompiledHttpRequest(
            method="GET",
            base_and_path=(str(endpoint or "").strip() or "https://api.example.com") + "/health",
        )
        signer.apply(sample_req, profile, include_secrets=True, transport=eff_transport, ctx=ctx)
        return _result(
            ok=True,
            message="静态凭据字段完整，请求头/参数组装校验通过",
            details={"auth_scheme": clean_scheme},
        )
    except Exception as exc:
        return _result(
            ok=False,
            error_code="AUTH_TEST_FAILED",
            message=str(exc) or type(exc).__name__,
        )
