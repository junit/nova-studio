"""Unit tests for the multi-protocol Phase 1 foundation (core/protocols/)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
import time

import pytest

from core.extensions.network import NetworkPolicyError
from core.protocols import (
    AliyunAcs3Driver,
    AliyunAcs3Signer,
    BodyVariantSpec,
    CanonicalRequest,
    ExecutionContext,
    InMemoryMockTransport,
    OpenApiHttpDriver,
    OperationRef,
    OperationSpec,
    ParameterSpec,
    REDACTED_VALUE,
    RawHttpResponse,
    ResolvedCredentialProfile,
    SignerRegistry,
    TencentApi3Driver,
    TencentCloudTc3Signer,
    TencentImUserSigSigner,
    TencentImV4Driver,
    default_signer_registry,
    protocol_registry,
)
from core.runtime_context import AuthScope, runtime_auth_scope, runtime_openapi_env_pins
from core.tc3_client import TencentCloudApi3Client


def _signer_registry_with(
    *,
    tc3_clock=None,
    acs3_clock=None,
    acs3_nonce=None,
    im_rand=None,
) -> SignerRegistry:
    reg = default_signer_registry()
    if tc3_clock is not None:
        reg.register(TencentCloudTc3Signer(clock=tc3_clock))
    if acs3_clock is not None or acs3_nonce is not None:
        reg.register(AliyunAcs3Signer(clock=acs3_clock, nonce_fn=acs3_nonce))
    if im_rand is not None:
        reg.register(TencentImUserSigSigner(rand_fn=im_rand))
    return reg


def test_protocol_registry_and_capabilities():
    ids = set(protocol_registry.list_protocol_ids())
    assert {"tc_im_v4", "tc_api3", "openapi_http", "aliyun_acs3"}.issubset(ids)

    caps_list = protocol_registry.list_capabilities()
    by_id = {item["protocol_id"]: item for item in caps_list}
    assert by_id["tc_api3"]["credential_scope_mode"] == "provider_shared"
    assert by_id["aliyun_acs3"]["credential_scope_mode"] == "provider_shared"
    assert by_id["aliyun_acs3"]["supports_path_params"] is True
    assert by_id["openapi_http"]["supports_binary_response"] is True
    assert by_id["tc_im_v4"]["body_modes"] == ["json"]

    # Must be cleanly JSON-serializable for frontend capability discovery
    encoded = json.dumps(caps_list, ensure_ascii=False)
    assert "aliyun_acs3" in encoded

    with pytest.raises(KeyError):
        protocol_registry.require("nonexistent_proto")


def test_aliyun_acs3_signer_canonical_request_and_sts_token():
    fixed_ts = 1734500000  # 2024-12-18T05:33:20Z
    fixed_nonce = "nonce-fixed-001"
    signers = _signer_registry_with(
        acs3_clock=lambda: fixed_ts,
        acs3_nonce=lambda: fixed_nonce,
    )
    driver = AliyunAcs3Driver(signers)

    op = OperationSpec(
        ref=OperationRef(service_id="ecs", operation_id="DescribeInstances"),
        protocol_id="aliyun_acs3",
        name="查询 ECS 实例",
        http_method="GET",
        path_template="/",
        protocol_meta={
            "product": "ecs",
            "action": "DescribeInstances",
            "version": "2014-05-26",
            "style": "rpc",
        },
    )
    profile = ResolvedCredentialProfile(
        env_id="ali-prod",
        env_name="阿里云生产",
        env_tag="PROD",
        endpoint="ecs.cn-hangzhou.aliyuncs.com",
        region="cn-hangzhou",
        auth_scheme="aliyun_acs3",
        auth_secrets={
            "access_key_id": "LTAI5tTestKeyId123",
            "access_key_secret": "SecretAliyunKeyValue999",
            "security_token": "STS.NUyTestSecurityTokenXYZ",
        },
    )
    req = CanonicalRequest(
        query_params=[
            ("Filter", "a b~c"),
            ("RegionId", "cn-hangzhou"),
            ("PageNumber", "1"),
        ],
        body_mode="none",
    )

    compiled = driver.compile_request(op, req, profile, include_secrets=True)
    # RFC 3986 encoding in wire URL (spaces as %20, ~ unescaped)
    full_url = compiled.full_url(redact=False)
    assert "Filter=a%20b~c" in full_url
    assert "+" not in full_url

    # Independent reference ACS3-HMAC-SHA256 verification
    expected_date = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(fixed_ts))
    empty_sha256 = hashlib.sha256(b"").hexdigest()
    assert compiled.headers["x-acs-date"] == expected_date
    assert compiled.headers["x-acs-signature-nonce"] == fixed_nonce
    assert compiled.headers["x-acs-content-sha256"] == empty_sha256
    assert compiled.headers["x-acs-security-token"] == "STS.NUyTestSecurityTokenXYZ"

    expected_query = "Filter=a%20b~c&PageNumber=1&RegionId=cn-hangzhou"
    expected_canonical_headers = (
        f"host:ecs.cn-hangzhou.aliyuncs.com\n"
        f"x-acs-action:DescribeInstances\n"
        f"x-acs-content-sha256:{empty_sha256}\n"
        f"x-acs-date:{expected_date}\n"
        f"x-acs-security-token:STS.NUyTestSecurityTokenXYZ\n"
        f"x-acs-signature-nonce:{fixed_nonce}\n"
        f"x-acs-version:2014-05-26\n"
    )
    expected_signed_headers = (
        "host;x-acs-action;x-acs-content-sha256;x-acs-date;"
        "x-acs-security-token;x-acs-signature-nonce;x-acs-version"
    )
    canonical_request = (
        f"GET\n/\n{expected_query}\n{expected_canonical_headers}\n"
        f"{expected_signed_headers}\n{empty_sha256}"
    )
    string_to_sign = (
        f"ACS3-HMAC-SHA256\n{hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()}"
    )
    expected_sig = hmac.new(
        b"SecretAliyunKeyValue999",
        string_to_sign.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    expected_auth = (
        f"ACS3-HMAC-SHA256 Credential=LTAI5tTestKeyId123,"
        f"SignedHeaders={expected_signed_headers},Signature={expected_sig}"
    )
    assert compiled.headers["Authorization"] == expected_auth
    assert "Authorization" in compiled.secret_header_names
    assert "x-acs-security-token" in compiled.secret_header_names


def test_tencent_tc3_signer_matches_legacy_client_byte_for_byte():
    fixed_ts = 1734500123
    signers = _signer_registry_with(tc3_clock=lambda: fixed_ts)
    driver = TencentApi3Driver(signers)

    payload = {"PageSize": 10, "PageNum": 1, "Domain": "live.example.com"}
    op = OperationSpec(
        ref=OperationRef(service_id="live", operation_id="DescribeLiveDomains"),
        protocol_id="tc_api3",
        name="查询域名列表",
        http_method="POST",
        protocol_meta={
            "service": "live",
            "action": "DescribeLiveDomains",
            "version": "2018-08-01",
        },
    )
    profile = ResolvedCredentialProfile(
        env_id="tc-prod",
        env_name="腾讯云生产",
        endpoint="live.tencentcloudapi.com",
        region="ap-guangzhou",
        auth_scheme="tc3_hmac_sha256",
        auth_secrets={
            "secret_id": "AKIDExactParitySecretId",
            "secret_key": "ExactParitySecretKey123",
        },
    )
    compiled = driver.compile_request(
        op,
        CanonicalRequest(body_mode="json", body_json=payload),
        profile,
        include_secrets=True,
    )

    legacy_headers = TencentCloudApi3Client().build_auth_headers(
        service="live",
        action="DescribeLiveDomains",
        version="2018-08-01",
        payload=payload,
        endpoint="live.tencentcloudapi.com",
        region="ap-guangzhou",
        secret_id="AKIDExactParitySecretId",
        secret_key="ExactParitySecretKey123",
        timestamp=fixed_ts,
    )
    assert compiled.headers["Authorization"] == legacy_headers["Authorization"]
    assert compiled.headers["X-TC-Action"] == legacy_headers["X-TC-Action"]
    assert compiled.headers["X-TC-Version"] == legacy_headers["X-TC-Version"]
    assert compiled.headers["X-TC-Timestamp"] == legacy_headers["X-TC-Timestamp"]
    assert compiled.headers["X-TC-Region"] == legacy_headers["X-TC-Region"]


def test_tencent_im_signer_and_path_traversal_guard():
    signers = _signer_registry_with(im_rand=lambda: 12345678)
    driver = TencentImV4Driver(signers)
    profile = ResolvedCredentialProfile(
        env_id="im-dev",
        env_name="IM 测试",
        endpoint="console.tim.qq.com",
        auth_scheme="tc_im_usersig",
        auth_config={"sdkappid": 1400000001, "admin_user": "administrator"},
        auth_secrets={"secret_key": "im-secret-key-xyz"},
    )
    op = OperationSpec(
        ref=OperationRef(service_id="im", operation_id="openim/sendmsg"),
        protocol_id="tc_im_v4",
        name="单发单聊消息",
        protocol_meta={"service_name": "openim", "command": "sendmsg"},
    )
    compiled = driver.compile_request(
        op,
        CanonicalRequest(body_mode="json", body_json={"To_Account": "alice"}),
        profile,
        include_secrets=True,
    )
    assert "usersig" in compiled.secret_query_names
    assert "usersig=" in compiled.full_url(redact=False)
    assert f"usersig={REDACTED_VALUE}" in compiled.full_url(redact=True)

    bad_op = OperationSpec(
        ref=OperationRef(service_id="im", operation_id="bad"),
        protocol_id="tc_im_v4",
        name="非法路径",
        protocol_meta={"service_name": "openim", "command": "../admin"},
    )
    with pytest.raises(ValueError):
        driver.compile_request(bad_op, CanonicalRequest(), profile, include_secrets=True)


def test_aliyun_rpc_and_roa_execution_and_error_classification():
    driver = AliyunAcs3Driver(
        _signer_registry_with(acs3_clock=lambda: 1734500000, acs3_nonce=lambda: "n-1")
    )
    profile = ResolvedCredentialProfile(
        env_id="ali-test",
        env_name="阿里云测试",
        env_tag="TEST",
        region="cn-hangzhou",
        auth_scheme="aliyun_acs3",
        auth_secrets={"access_key_id": "LTAI_KEY", "access_key_secret": "ALI_SECRET"},
    )

    # 1. RPC Success + Throttling + Auth error
    rpc_op = OperationSpec(
        ref=OperationRef(service_id="ecs", operation_id="DescribeInstances"),
        protocol_id="aliyun_acs3",
        name="查询实例",
        http_method="POST",
        path_template="/",
        protocol_meta={
            "product": "ecs",
            "action": "DescribeInstances",
            "version": "2014-05-26",
            "style": "rpc",
        },
    )
    transport = InMemoryMockTransport(
        responses=[
            RawHttpResponse(
                status_code=200,
                headers={"Content-Type": "application/json"},
                body=json.dumps({"RequestId": "REQ-ECS-1", "TotalCount": 2}).encode(),
                cost_ms=18,
            ),
            RawHttpResponse(
                status_code=400,
                headers={"Content-Type": "application/json"},
                body=json.dumps(
                    {
                        "RequestId": "REQ-ECS-2",
                        "Code": "Throttling.User",
                        "Message": "Request was denied due to user flow control.",
                    }
                ).encode(),
                cost_ms=9,
            ),
            RawHttpResponse(
                status_code=404,
                headers={"Content-Type": "application/json"},
                body=json.dumps(
                    {
                        "RequestId": "REQ-ECS-3",
                        "Code": "InvalidAccessKeyId.NotFound",
                        "Message": "Specified access key is not found.",
                    }
                ).encode(),
                cost_ms=7,
            ),
        ]
    )

    res_ok = driver.execute(
        rpc_op,
        CanonicalRequest(query_params=[("RegionId", "cn-hangzhou")], body_mode="none"),
        profile,
        transport,
    )
    assert res_ok.ok is True
    assert res_ok.status.category == "success"
    assert res_ok.protocol_meta["request_id"] == "REQ-ECS-1"
    assert transport.sent_requests[0].base_and_path == "https://ecs.cn-hangzhou.aliyuncs.com/"

    res_throttled = driver.execute(rpc_op, CanonicalRequest(), profile, transport)
    assert res_throttled.ok is False
    assert res_throttled.status.category == "rate_limited"
    assert res_throttled.error is not None and res_throttled.error.retryable is True

    res_auth = driver.execute(rpc_op, CanonicalRequest(), profile, transport)
    assert res_auth.ok is False
    assert res_auth.status.category == "auth_error"
    assert res_auth.error is not None and res_auth.error.retryable is False

    # 2. ROA RESTful path template substitution + query + x-acs-* signing
    roa_op = OperationSpec(
        ref=OperationRef(service_id="cs", operation_id="DescribeClusterDetail"),
        protocol_id="aliyun_acs3",
        name="查询 ACK 集群详情",
        http_method="GET",
        path_template="/clusters/{ClusterId}",
        path_params=(ParameterSpec(name="ClusterId", location="path", required=True),),
        protocol_meta={
            "product": "cs",
            "action": "DescribeClusterDetail",
            "version": "2015-12-15",
            "style": "roa",
        },
    )
    roa_transport = InMemoryMockTransport(
        responses=[
            RawHttpResponse(
                status_code=200,
                headers={"Content-Type": "application/json"},
                body=json.dumps({"cluster_id": "c-abc123", "RequestId": "REQ-CS-1"}).encode(),
            )
        ]
    )
    roa_res = driver.execute(
        roa_op,
        CanonicalRequest(path_params={"ClusterId": "c-abc123"}, body_mode="none"),
        profile,
        roa_transport,
    )
    assert roa_res.ok is True
    assert roa_transport.sent_requests[0].base_and_path == "https://cs.cn-hangzhou.aliyuncs.com/clusters/c-abc123"
    assert roa_transport.sent_requests[0].headers["x-acs-action"] == "DescribeClusterDetail"

    # 3. Aliyun health probe (STS GetCallerIdentity)
    health_transport = InMemoryMockTransport(
        responses=[
            RawHttpResponse(
                status_code=200,
                headers={"Content-Type": "application/json"},
                body=json.dumps({"AccountId": "123456", "RequestId": "REQ-STS-1"}).encode(),
            )
        ]
    )
    hc = driver.test_connection("ecs", profile, health_transport)
    assert hc.ok is True
    assert hc.endpoint == "sts.aliyuncs.com"


def test_openapi_partitioned_params_zero_collision_and_all_modes():
    driver = OpenApiHttpDriver()
    op = OperationSpec(
        ref=OperationRef(service_id="orders", operation_id="updateOrder"),
        protocol_id="openapi_http",
        name="更新订单",
        http_method="PUT",
        path_template="/v1/orders/{id}",
        path_params=(ParameterSpec(name="id", location="path", required=True),),
        query_params=(ParameterSpec(name="dryRun", location="query", type="boolean"),),
        body_variants=(
            BodyVariantSpec(
                media_type="application/json",
                body_mode="json",
                fields=(ParameterSpec(name="id", location="body", required=True),),
            ),
        ),
    )
    profile = ResolvedCredentialProfile(
        env_id="orders-staging",
        env_name="预发",
        env_tag="STAGING",
        endpoint="https://orders.internal.example.com/api",
        auth_scheme="api_key",
        auth_config={"in": "query", "name": "api_key"},
        auth_secrets={"api_key": "secret-q-key-999"},
    )

    # Path param `id` and body field `id` retain completely independent values!
    req = CanonicalRequest(
        path_params={"id": "usr-42"},
        query_params=[("dryRun", "true")],
        headers={"X-Trace": "trace-1"},
        cookies=[("session", "sess-abc")],
        body_mode="json",
        body_json={"id": "body-99", "amount": 120},
    )
    compiled = driver.compile_request(op, req, profile, include_secrets=True)
    assert compiled.base_and_path == "https://orders.internal.example.com/api/v1/orders/usr-42"
    assert json.loads(compiled.body_bytes.decode("utf-8")) == {"id": "body-99", "amount": 120}
    assert "api_key=secret-q-key-999" in compiled.full_url(redact=False)
    assert f"api_key={REDACTED_VALUE}" in compiled.full_url(redact=True)
    assert "Cookie" in compiled.secret_header_names

    # Multipart form-data upload + response cookies + binary response classification
    upload_op = OperationSpec(
        ref=OperationRef(service_id="files", operation_id="uploadAsset"),
        protocol_id="openapi_http",
        name="上传附件",
        http_method="POST",
        path_template="/assets",
    )
    file_b64 = base64.b64encode(b"hello-file-bytes").decode("ascii")
    mp_req = CanonicalRequest(
        body_mode="form-data",
        body_form_fields=[
            {"key": "folder", "kind": "text", "value": "docs"},
            {"key": "file", "kind": "file", "filename": "note.txt", "base64": file_b64, "content_type": "text/plain"},
        ],
        auth_override={"mode": "bearer", "token": "override-bearer-token-777"},
    )
    transport = InMemoryMockTransport(
        responses=[
            RawHttpResponse(
                status_code=201,
                headers={
                    "Content-Type": "image/png",
                    "Content-Disposition": 'attachment; filename="thumb.png"',
                    "Set-Cookie": "sid=xyz; Path=/; HttpOnly, theme=dark; Expires=Wed, 21 Oct 2026 07:28:00 GMT",
                },
                body=b"\x89PNG\r\n\x1a\nBINARY",
                cost_ms=14,
            )
        ]
    )
    res = driver.execute(upload_op, mp_req, profile, transport)
    assert res.ok is True
    assert res.http_status == 201
    assert res.payload.kind == "image"
    assert res.payload.filename == "thumb.png"
    assert res.payload.base64 is not None
    assert len(res.cookies) == 2
    assert res.cookies[0]["name"] == "sid"
    assert res.cookies[1]["name"] == "theme"
    assert transport.sent_requests[0].headers["Authorization"] == "Bearer override-bearer-token-777"

    # Urlencoded + raw + binary compilation
    urlenc_compiled = driver.compile_request(
        upload_op,
        CanonicalRequest(body_mode="urlencoded", body_json={"a": "1", "b": ["x", "y"]}),
        profile,
        include_secrets=True,
    )
    assert b"a=1&b=x&b=y" == urlenc_compiled.body_bytes

    raw_compiled = driver.compile_request(
        upload_op,
        CanonicalRequest(body_mode="raw", body_text="<xml>ok</xml>", content_type="application/xml"),
        profile,
        include_secrets=True,
    )
    assert raw_compiled.body_bytes == b"<xml>ok</xml>"
    assert raw_compiled.headers["Content-Type"] == "application/xml"

    bin_compiled = driver.compile_request(
        upload_op,
        CanonicalRequest(
            body_mode="binary",
            body_binary={"filename": "blob.bin", "base64": file_b64, "content_type": "application/octet-stream"},
        ),
        profile,
        include_secrets=True,
    )
    assert bin_compiled.body_bytes == b"hello-file-bytes"

    # Health probe HEAD 405 -> GET 200 fallback
    probe_transport = InMemoryMockTransport(
        responses=[
            RawHttpResponse(status_code=405),
            RawHttpResponse(status_code=200),
        ]
    )
    hc = driver.test_connection("orders", profile, probe_transport)
    assert hc.ok is True
    assert [r.method for r in probe_transport.sent_requests] == ["HEAD", "GET"]


def test_preview_redacts_secrets_across_all_four_protocols():
    raw_im_secret = "im-super-secret-key-0001"
    im_driver = TencentImV4Driver(_signer_registry_with(im_rand=lambda: 99))
    im_preview = im_driver.build_preview(
        OperationSpec(
            ref=OperationRef("im", "openim/sendmsg"),
            protocol_id="tc_im_v4",
            name="发消息",
            protocol_meta={"service_name": "openim", "command": "sendmsg"},
        ),
        CanonicalRequest(body_mode="json", body_json={"To_Account": "bob"}),
        ResolvedCredentialProfile(
            env_id="e1",
            env_name="dev",
            endpoint="console.tim.qq.com",
            auth_scheme="tc_im_usersig",
            auth_config={"sdkappid": 1400000001, "admin_user": "admin"},
            auth_secrets={"secret_key": raw_im_secret},
        ),
        redact_secrets=True,
    )
    assert raw_im_secret not in im_preview.url
    assert raw_im_secret not in im_preview.curl_command
    assert f"usersig={REDACTED_VALUE}" in im_preview.url

    tc3_secret = "TC3_SECRET_KEY_VALUE_888"
    tc3_driver = TencentApi3Driver(_signer_registry_with(tc3_clock=lambda: 1734500000))
    tc3_preview = tc3_driver.build_preview(
        OperationSpec(
            ref=OperationRef("live", "DescribeLiveDomains"),
            protocol_id="tc_api3",
            name="域名列表",
            protocol_meta={"service": "live", "action": "DescribeLiveDomains", "version": "2018-08-01"},
        ),
        CanonicalRequest(body_mode="json", body_json={}),
        ResolvedCredentialProfile(
            env_id="e2",
            env_name="prod",
            endpoint="live.tencentcloudapi.com",
            region="ap-guangzhou",
            auth_scheme="tc3_hmac_sha256",
            auth_secrets={"secret_id": "AKID_RAW_ID", "secret_key": tc3_secret},
        ),
        redact_secrets=True,
    )
    assert tc3_preview.headers["Authorization"] == REDACTED_VALUE
    assert tc3_secret not in tc3_preview.curl_command
    assert "Signature=" not in tc3_preview.curl_command

    ali_secret = "ALI_SECRET_999"
    sts_secret = "STS_TOKEN_SECRET_999"
    ali_driver = AliyunAcs3Driver(
        _signer_registry_with(acs3_clock=lambda: 1734500000, acs3_nonce=lambda: "n-2")
    )
    ali_preview = ali_driver.build_preview(
        OperationSpec(
            ref=OperationRef("ecs", "DescribeInstances"),
            protocol_id="aliyun_acs3",
            name="查实例",
            protocol_meta={"product": "ecs", "action": "DescribeInstances", "version": "2014-05-26"},
        ),
        CanonicalRequest(body_mode="none"),
        ResolvedCredentialProfile(
            env_id="e3",
            env_name="ali",
            region="cn-hangzhou",
            auth_scheme="aliyun_acs3",
            auth_secrets={
                "access_key_id": "LTAI_RAW_ID",
                "access_key_secret": ali_secret,
                "security_token": sts_secret,
            },
        ),
        redact_secrets=True,
    )
    assert ali_preview.headers["Authorization"] == REDACTED_VALUE
    assert ali_preview.headers["x-acs-security-token"] == REDACTED_VALUE
    assert ali_secret not in ali_preview.curl_command
    assert sts_secret not in ali_preview.curl_command

    oa_driver = OpenApiHttpDriver()
    oa_secret_hdr = "custom-header-secret-555"
    oa_preview = oa_driver.build_preview(
        OperationSpec(
            ref=OperationRef("svc", "getItems"),
            protocol_id="openapi_http",
            name="列表",
            http_method="GET",
            path_template="/items",
        ),
        CanonicalRequest(body_mode="none"),
        ResolvedCredentialProfile(
            env_id="e4",
            env_name="oa",
            endpoint="https://api.example.com",
            auth_scheme="headers",
            auth_secrets={"headers": {"X-Service-Token": oa_secret_hdr}},
        ),
        redact_secrets=True,
    )
    assert oa_preview.headers["X-Service-Token"] == REDACTED_VALUE
    assert oa_secret_hdr not in oa_preview.curl_command


def test_tencent_normalization_policy_error_and_legacy_bridge():
    im_driver = TencentImV4Driver(_signer_registry_with(im_rand=lambda: 1))
    im_op = OperationSpec(
        ref=OperationRef("im", "openim/sendmsg"),
        protocol_id="tc_im_v4",
        name="发消息",
        protocol_meta={"service_name": "openim", "command": "sendmsg"},
    )
    im_profile = ResolvedCredentialProfile(
        env_id="im1",
        env_name="IM",
        endpoint="console.tim.qq.com",
        auth_scheme="tc_im_usersig",
        auth_config={"sdkappid": 1400000001, "admin_user": "admin"},
        auth_secrets={"secret_key": "k"},
    )
    im_transport = InMemoryMockTransport(
        responses=[
            RawHttpResponse(
                status_code=200,
                headers={"Content-Type": "application/json"},
                body=json.dumps({"ActionStatus": "FAIL", "ErrorCode": 90001, "ErrorInfo": "rate limit"}).encode(),
            )
        ]
    )
    im_res = im_driver.execute(im_op, CanonicalRequest(body_json={}), im_profile, im_transport)
    assert im_res.ok is False
    assert im_res.status.category == "rate_limited"
    assert im_res.error is not None and im_res.error.retryable is True
    legacy_im = im_res.to_legacy_dict()
    assert legacy_im["ActionStatus"] == "FAIL"
    assert legacy_im["ErrorCode"] == 90001
    assert legacy_im["_retryable"] is True

    tc3_driver = TencentApi3Driver(_signer_registry_with(tc3_clock=lambda: 1734500000))
    tc3_op = OperationSpec(
        ref=OperationRef("live", "DescribeLiveDomains"),
        protocol_id="tc_api3",
        name="查域名",
        protocol_meta={"service": "live", "action": "DescribeLiveDomains", "version": "2018-08-01"},
    )
    tc3_profile = ResolvedCredentialProfile(
        env_id="tc1",
        env_name="TC",
        endpoint="live.tencentcloudapi.com",
        region="ap-guangzhou",
        auth_scheme="tc3_hmac_sha256",
        auth_secrets={"secret_id": "id", "secret_key": "key"},
    )
    tc3_transport = InMemoryMockTransport(
        responses=[
            RawHttpResponse(
                status_code=200,
                headers={"Content-Type": "application/json"},
                body=json.dumps(
                    {
                        "Response": {
                            "Error": {"Code": "RequestLimitExceeded", "Message": "too many requests"},
                            "RequestId": "req-tc3-99",
                        }
                    }
                ).encode(),
            )
        ]
    )
    tc3_res = tc3_driver.execute(tc3_op, CanonicalRequest(body_json={}), tc3_profile, tc3_transport)
    assert tc3_res.ok is False
    assert tc3_res.status.category == "rate_limited"
    assert tc3_res.error is not None and tc3_res.error.retryable is True
    assert tc3_res.protocol_meta["request_id"] == "req-tc3-99"
    legacy_tc3 = tc3_res.to_legacy_dict()
    assert legacy_tc3["ActionStatus"] == "FAIL"
    assert legacy_tc3["ErrorCode"] == "RequestLimitExceeded"
    assert legacy_tc3["Response"]["RequestId"] == "req-tc3-99"

    # NetworkPolicyError from transport maps cleanly to policy_blocked
    class _PolicyBlockTransport(InMemoryMockTransport):
        def send(self, compiled, *, timeout=15.0, ctx=None, max_response_bytes=4 * 1024 * 1024):
            raise NetworkPolicyError("blocked private origin")

    blocked = OpenApiHttpDriver().execute(
        OperationSpec(
            ref=OperationRef("svc", "ping"),
            protocol_id="openapi_http",
            name="ping",
            http_method="GET",
            path_template="/ping",
        ),
        CanonicalRequest(body_mode="none"),
        ResolvedCredentialProfile(env_id="e", env_name="e", endpoint="https://127.0.0.1"),
        _PolicyBlockTransport(),
    )
    assert blocked.ok is False
    assert blocked.status.category == "policy_blocked"
    assert blocked.error is not None and blocked.error.retryable is False


def test_execution_context_cross_thread_isolation():
    before_scope = runtime_auth_scope.get()
    before_pins = runtime_openapi_env_pins.get()

    ctx = ExecutionContext(
        auth_scope=AuthScope(issuer="https://idp.example.com", tenant_id="tenant-alpha", subject="u-1"),
        actor_subject="u-1",
        is_operator=True,
        is_admin=False,
        service_env_bindings={"orders": "staging"},
        credential_profiles={
            "orders": ResolvedCredentialProfile(
                env_id="staging",
                env_name="预发环境",
                env_tag="STAGING",
                endpoint="https://staging.orders.internal",
            )
        },
    )

    observed: dict[str, object] = {}

    def _worker():
        # Fresh thread has default contextvars until ctx.activate() runs
        observed["outside_tenant"] = runtime_auth_scope.get().tenant_id
        with ctx.activate():
            observed["inside_scope"] = runtime_auth_scope.get()
            observed["inside_pins"] = runtime_openapi_env_pins.get()
            observed["profile"] = ctx.get_profile("ORDERS")
        observed["after_tenant"] = runtime_auth_scope.get().tenant_id
        observed["after_pins"] = runtime_openapi_env_pins.get()

    thread = threading.Thread(target=_worker)
    thread.start()
    thread.join(timeout=5.0)

    assert observed["outside_tenant"] == ""
    assert observed["inside_scope"] == ctx.auth_scope
    assert observed["inside_pins"] == {"orders": "staging"}
    assert isinstance(observed["profile"], ResolvedCredentialProfile)
    assert observed["profile"].env_id == "staging"
    assert observed["after_tenant"] == ""
    assert observed["after_pins"] is None
    assert runtime_auth_scope.get() == before_scope
    assert runtime_openapi_env_pins.get() == before_pins
