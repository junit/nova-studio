"""Tests for Track 1 compatibility cleanup & Track 2 multi-cloud foundation hardening."""

from __future__ import annotations

import base64
from contextlib import contextmanager
import json
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient
import pytest

from app import app
from core import config as config_module
from core.cloud_client import UniversalCloudClient
from core.openapi_importer import build_openapi_catalog, parse_spec_text
from core.openapi_store import OpenApiServiceStore, reset_openapi_schema_cache
from core.protocols import (
    AwsSigV4Signer,
    CanonicalRequest,
    CompiledHttpRequest,
    ExecutionContext,
    GcpServiceAccountSigner,
    InMemoryMockTransport,
    JwtAssertionTokenProvider,
    OAuth2ClientCredentialsSigner,
    OAuth2ClientCredentialsTokenProvider,
    OperationRef,
    OperationSpec,
    ParameterSpec,
    REDACTED_VALUE,
    RawHttpResponse,
    ResolvedCredentialProfile,
    TokenCache,
    UnifiedCredentialVault,
    classify_response_payload,
    default_signer_registry,
    encode_dict_to_xml,
    extract_xml_cloud_error,
    join_http_url,
    parse_xml_to_dict,
    protocol_registry,
    reset_unified_vault_schema_cache,
)
from core.protocols.catalogs import reset_protocol_catalog_schema_cache
from core.registry import registry
from core.runtime_context import AuthScope, runtime_auth_scope, runtime_is_operator


@contextmanager
def _scoped(issuer: str, tenant_id: str, subject: str):
    t1 = runtime_auth_scope.set(AuthScope(issuer=issuer, tenant_id=tenant_id, subject=subject))
    t2 = runtime_is_operator.set(True)
    try:
        yield
    finally:
        runtime_is_operator.reset(t2)
        runtime_auth_scope.reset(t1)


def _setup_isolated_db(monkeypatch, tmp_path: Path) -> Path:
    db_file = tmp_path / "cleanup_multicloud.sqlite3"
    legacy_cfg = tmp_path / "legacy_config.json"
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv("NOVA_STUDIO_ENV_STORE", "vault")
    encoded_key = base64.urlsafe_b64encode(b"M" * 32).decode("ascii")
    monkeypatch.setenv("NOVA_STUDIO_CREDENTIAL_MASTER_KEY", encoded_key)
    monkeypatch.delenv("NOVA_STUDIO_CREDENTIAL_PREVIOUS_KEYS", raising=False)
    monkeypatch.setattr(config_module, "CONFIG_PATH", str(legacy_cfg))
    reset_unified_vault_schema_cache()
    reset_openapi_schema_cache()
    reset_protocol_catalog_schema_cache()
    registry.reload()
    return db_file


def test_universal_cloud_client_uses_openapi_driver_directly_and_emits_canonical_invocation(tmp_path, monkeypatch):
    db_file = _setup_isolated_db(monkeypatch, tmp_path)
    scope = AuthScope()

    spec = {
        "openapi": "3.0.3",
        "info": {"title": "Direct Driver API", "version": "1.0.0"},
        "servers": [{"url": "https://api.clean.internal"}],
        "paths": {
            "/projects/{projectId}/items": {
                "get": {
                    "operationId": "listItems",
                    "summary": "列出项目条目",
                    "parameters": [
                        {"name": "projectId", "in": "path", "required": True, "schema": {"type": "string"}},
                    ],
                }
            }
        },
    }
    built = build_openapi_catalog(parse_spec_text(json.dumps(spec)), service_id="clean_oa")
    OpenApiServiceStore(db_path=str(db_file)).upsert_service(
        service_id="clean_oa",
        name="Clean OA",
        short_name="CleanOA",
        description="Direct OpenAPI driver test",
        base_url="https://api.clean.internal",
        auth_type="bearer",
        auth_secrets={"token": "direct-secret-token"},
        spec_hash=built["spec_hash"],
        catalog=built["endpoints"],
        scope=scope,
    )
    registry.reload()

    # Path traversal rejected strictly at join_http_url boundary
    with pytest.raises(ValueError, match="非法路径参数"):
        join_http_url("https://api.clean.internal", "/projects/{projectId}/items", {"projectId": "../admin"})

    observed: list[dict] = []

    def _fake_send(self_transport, compiled, **kwargs):
        observed.append({"url": compiled.full_url(redact=False), "auth": compiled.headers.get("Authorization")})
        return RawHttpResponse(
            status_code=200,
            headers={"Content-Type": "application/json", "X-Request-Id": "req-clean-1"},
            body=b'{"items":[{"id":"i1"}]}',
            cost_ms=7,
        )

    monkeypatch.setattr("core.protocols.transport.GuardedHttpTransport.send", _fake_send)

    # 1. UniversalCloudClient executes OpenAPI directly via OpenApiHttpDriver (no OpenApiClient)
    assert not hasattr(UniversalCloudClient(), "openapi_client")
    with _scoped(scope.issuer, scope.tenant_id, scope.subject):
        api_meta = registry.get_api("clean_oa_listItems", service_type="clean_oa")
        assert api_meta is not None
        direct_client = UniversalCloudClient(execution_context=ExecutionContext(auth_scope=scope))
        res = direct_client.invoke_api(api_meta, {"projectId": "proj-42"})
        assert res["ActionStatus"] == "OK"
        assert res["Response"]["items"][0]["id"] == "i1"
        assert observed[-1] == {
            "url": "https://api.clean.internal/projects/proj-42/items",
            "auth": "Bearer direct-secret-token",
        }

    # 2. HTTP route emits canonical `invocation` envelope alongside `response`
    http_client = TestClient(app)
    r = http_client.post(
        "/api/apis/clean_oa/clean_oa_listItems/invoke",
        json={"payload": {"projectId": "proj-99"}, "dry_run": False},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["protocol_id"] == "openapi_http"
    assert "invocation" in body
    assert body["invocation"]["ok"] is True
    assert body["invocation"]["status"]["category"] == "success"
    assert body["invocation"]["payload"]["kind"] == "json"
    assert body["invocation"]["payload"]["data"] == {"items": [{"id": "i1"}]}


def test_unified_vault_auto_migrates_legacy_on_resolve_and_merges_default_params(tmp_path, monkeypatch):
    db_file = _setup_isolated_db(monkeypatch, tmp_path)
    scope = AuthScope(issuer="https://idp.test", tenant_id="tenant-def", subject="u1")

    with _scoped(scope.issuer, scope.tenant_id, scope.subject):
        config_module.save_environment(
            {
                "id": "env_auto",
                "name": "自动迁移环境",
                "tag": "PROD",
                "sdkappid": 1400009999,
                "secret_key": "im-auto-secret",
                "domain": "console.tim.qq.com",
                "tc_secret_id": "AKID_AUTO",
                "tc_secret_key": "TC3_AUTO_SEC",
                "tc_region": "ap-shanghai",
            }
        )
        config_module.switch_environment("env_auto")

    vault = UnifiedCredentialVault(db_path=str(db_file))
    # First resolve auto-migrates legacy stores seamlessly without explicit migrate call
    tc3_prof = vault.resolve_credential_profile("cvm", "tc_api3", scope=scope, include_secrets=True)
    assert tc3_prof.auth_secrets["secret_id"] == "AKID_AUTO"
    assert tc3_prof.region == "ap-shanghai"
    # Second call via migrate reports skipped because auto-migration already persisted it idempotently
    counts = vault.migrate_legacy_stores(scope=scope)
    assert counts["provider_profiles"] == 0
    assert counts["skipped"] >= 2

    # Tier 1 + Tier 2 default_params merge & automatic path/query backfill
    vault.upsert_provider_profile(
        profile_id="azure-prod",
        provider="azure",
        name="Azure Subscription A",
        auth_scheme="none",
        endpoint="https://management.azure.com",
        extra={"default_params": {"subscriptionId": "sub-tier1", "api-version": "2023-07-01"}},
        scope=scope,
    )
    vault.upsert_service_environment(
        service_id="azure_rm",
        env_id="prod",
        protocol_id="openapi_http",
        name="Azure RM Override",
        provider_profile_id="azure-prod",
        extra={"default_params": {"subscriptionId": "sub-tier2-override"}},
        activate=True,
        scope=scope,
    )
    resolved = vault.resolve_credential_profile("azure_rm", "openapi_http", scope=scope, include_secrets=False)
    assert resolved.default_params == {
        "subscriptionId": "sub-tier2-override",
        "api-version": "2023-07-01",
    }

    op = OperationSpec(
        ref=OperationRef(service_id="azure_rm", operation_id="listVms"),
        protocol_id="openapi_http",
        name="List Azure VMs",
        http_method="GET",
        path_template="/subscriptions/{subscriptionId}/providers/Microsoft.Compute/virtualMachines",
        path_params=(ParameterSpec(name="subscriptionId", location="path", required=True),),
        query_params=(ParameterSpec(name="api-version", location="query", required=True),),
    )
    driver = protocol_registry.require("openapi_http")
    compiled = driver.compile_request(op, CanonicalRequest(body_mode="none"), resolved, include_secrets=False)
    assert (
        compiled.full_url()
        == "https://management.azure.com/subscriptions/sub-tier2-override/providers/Microsoft.Compute/virtualMachines?api-version=2023-07-01"
    )


def test_oauth2_client_credentials_signer_caching_tenant_isolation_expiry_and_preview():
    now_box = [1_700_000_000.0]
    cache = TokenCache(clock=lambda: now_box[0])
    provider = OAuth2ClientCredentialsTokenProvider(cache=cache, clock=lambda: now_box[0])
    signer = OAuth2ClientCredentialsSigner(provider=provider)
    assert default_signer_registry().get("oauth2_client_credentials") is not None

    token_calls: list[dict] = []

    def _handler(req: CompiledHttpRequest, _timeout: float = 15.0) -> RawHttpResponse:
        token_calls.append({"url": req.base_and_path, "body": req.body_bytes.decode("utf-8")})
        return RawHttpResponse(
            status_code=200,
            headers={"Content-Type": "application/json"},
            body=json.dumps(
                {"access_token": f"az-tok-{len(token_calls)}", "token_type": "Bearer", "expires_in": 300}
            ).encode("utf-8"),
        )

    transport = InMemoryMockTransport(_handler)
    profile = ResolvedCredentialProfile(
        env_id="azure-prod",
        env_name="Azure Prod",
        endpoint="https://management.azure.com",
        auth_scheme="oauth2_client_credentials",
        auth_config={"tenant_id": "contoso-tid", "scope": "https://management.azure.com/.default"},
        auth_secrets={"client_id": "az-cid", "client_secret": "az-sec"},
    )

    # Preview never calls network and injects <redacted>
    prev_compiled = CompiledHttpRequest(method="GET", base_and_path="https://management.azure.com/tenants")
    signer.apply(prev_compiled, profile, include_secrets=False, transport=transport)
    assert prev_compiled.headers["Authorization"] == f"Bearer {REDACTED_VALUE}"
    assert "Authorization" in prev_compiled.secret_header_names
    assert len(token_calls) == 0

    ctx_a = ExecutionContext(auth_scope=AuthScope(issuer="idp", tenant_id="tenant-a", subject="alice"))
    ctx_b = ExecutionContext(auth_scope=AuthScope(issuer="idp", tenant_id="tenant-b", subject="bob"))

    # 1st live call for tenant A exchanges token
    c1 = CompiledHttpRequest(method="GET", base_and_path="https://management.azure.com/tenants")
    signer.apply(c1, profile, include_secrets=True, transport=transport, ctx=ctx_a)
    assert c1.headers["Authorization"] == "Bearer az-tok-1"
    assert len(token_calls) == 1
    assert token_calls[0]["url"] == "https://login.microsoftonline.com/contoso-tid/oauth2/v2.0/token"

    # 2nd live call for tenant A hits cache
    c2 = CompiledHttpRequest(method="GET", base_and_path="https://management.azure.com/tenants")
    signer.apply(c2, profile, include_secrets=True, transport=transport, ctx=ctx_a)
    assert c2.headers["Authorization"] == "Bearer az-tok-1"
    assert len(token_calls) == 1

    # Different tenant B cannot reuse tenant A's token
    c3 = CompiledHttpRequest(method="GET", base_and_path="https://management.azure.com/tenants")
    signer.apply(c3, profile, include_secrets=True, transport=transport, ctx=ctx_b)
    assert c3.headers["Authorization"] == "Bearer az-tok-2"
    assert len(token_calls) == 2

    # Advance clock past expiry minus skew (250s >= 300 - 60 = 240s) -> refreshes for tenant A
    now_box[0] += 250.0
    c4 = CompiledHttpRequest(method="GET", base_and_path="https://management.azure.com/tenants")
    signer.apply(c4, profile, include_secrets=True, transport=transport, ctx=ctx_a)
    assert c4.headers["Authorization"] == "Bearer az-tok-3"
    assert len(token_calls) == 3


def test_gcp_service_account_signer_verifiable_rs256_jwt_cache_and_preview():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem_str = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    pub_key = private_key.public_key()

    now_box = [1_700_001_000.0]
    cache = TokenCache(clock=lambda: now_box[0])
    provider = JwtAssertionTokenProvider(cache=cache, clock=lambda: now_box[0])
    signer = GcpServiceAccountSigner(provider=provider)
    assert default_signer_registry().get("gcp_service_account") is not None

    captured_assertions: list[str] = []

    def _handler(req: CompiledHttpRequest, _timeout: float = 15.0) -> RawHttpResponse:
        from urllib.parse import parse_qs

        params = parse_qs(req.body_bytes.decode("utf-8"))
        assert params["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
        captured_assertions.append(params["assertion"][0])
        return RawHttpResponse(
            status_code=200,
            headers={"Content-Type": "application/json"},
            body=json.dumps({"access_token": "ya29.gcp-real-token", "expires_in": 3600}).encode("utf-8"),
        )

    transport = InMemoryMockTransport(_handler)
    profile = ResolvedCredentialProfile(
        env_id="gcp-main",
        env_name="GCP Main",
        endpoint="https://compute.googleapis.com",
        auth_scheme="gcp_service_account",
        auth_config={
            "token_uri": "https://oauth2.googleapis.com/token",
            "private_key_id": "key-id-99",
            "scope": "https://www.googleapis.com/auth/compute",
        },
        auth_secrets={
            "client_email": "svc-runner@demo-proj.iam.gserviceaccount.com",
            "private_key": pem_str,
        },
    )

    # Preview skips network exchange
    prev = CompiledHttpRequest(method="GET", base_and_path="https://compute.googleapis.com/compute/v1/projects/demo")
    signer.apply(prev, profile, include_secrets=False, transport=transport)
    assert prev.headers["Authorization"] == f"Bearer {REDACTED_VALUE}"
    assert len(captured_assertions) == 0

    ctx = ExecutionContext(auth_scope=AuthScope(issuer="idp", tenant_id="t-gcp", subject="u1"))
    live = CompiledHttpRequest(method="GET", base_and_path="https://compute.googleapis.com/compute/v1/projects/demo")
    signer.apply(live, profile, include_secrets=True, transport=transport, ctx=ctx)
    assert live.headers["Authorization"] == "Bearer ya29.gcp-real-token"
    assert len(captured_assertions) == 1

    # Verify RS256 signature and claims using the public key
    header_b64, claims_b64, sig_b64 = captured_assertions[0].split(".")
    pad = lambda s: s + "=" * (-len(s) % 4)
    header_obj = json.loads(base64.urlsafe_b64decode(pad(header_b64)))
    claims_obj = json.loads(base64.urlsafe_b64decode(pad(claims_b64)))
    assert header_obj == {"alg": "RS256", "typ": "JWT", "kid": "key-id-99"}
    assert claims_obj["iss"] == "svc-runner@demo-proj.iam.gserviceaccount.com"
    assert claims_obj["scope"] == "https://www.googleapis.com/auth/compute"
    pub_key.verify(
        base64.urlsafe_b64decode(pad(sig_b64)),
        f"{header_b64}.{claims_b64}".encode("ascii"),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )

    # Cached call hits 0 extra token requests
    live2 = CompiledHttpRequest(method="GET", base_and_path="https://compute.googleapis.com/compute/v1/projects/demo")
    signer.apply(live2, profile, include_secrets=True, transport=transport, ctx=ctx)
    assert len(captured_assertions) == 1


def test_aws_sigv4_signer_sts_s3_unsigned_and_redaction():
    signer = AwsSigV4Signer(clock=lambda: 1700000000)
    assert default_signer_registry().get("aws_sigv4") is not None

    profile = ResolvedCredentialProfile(
        env_id="aws-prod",
        env_name="AWS Prod",
        region="us-east-1",
        endpoint="https://ec2.us-east-1.amazonaws.com",
        auth_scheme="aws_sigv4",
        auth_config={"access_key_id": "AKIA_TEST_KEY", "service": "ec2"},
        auth_secrets={"secret_access_key": "AWS_SECRET_VAL", "session_token": "STS_TOK_99"},
    )
    compiled = CompiledHttpRequest(
        method="POST",
        base_and_path="https://ec2.us-east-1.amazonaws.com/",
        query_params=[("Action", "DescribeInstances"), ("Version", "2016-11-15")],
        body_bytes=b"",
    )
    signer.apply(compiled, profile, include_secrets=True)
    auth = compiled.headers["Authorization"]
    assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKIA_TEST_KEY/20231114/us-east-1/ec2/aws4_request, ")
    assert "SignedHeaders=host;x-amz-content-sha256;x-amz-date;x-amz-security-token" in auth
    assert compiled.headers["x-amz-date"] == "20231114T221320Z"
    assert compiled.headers["x-amz-security-token"] == "STS_TOK_99"
    assert {"Authorization", "x-amz-security-token"}.issubset(compiled.secret_header_names)

    # S3 uses UNSIGNED-PAYLOAD
    s3_profile = ResolvedCredentialProfile(
        env_id="aws-s3",
        env_name="AWS S3",
        region="us-west-2",
        endpoint="https://my-bucket.s3.us-west-2.amazonaws.com",
        auth_scheme="aws_sigv4",
        auth_config={"access_key_id": "AKIA_S3", "service": "s3"},
        auth_secrets={"secret_access_key": "S3_SEC"},
    )
    s3_req = CompiledHttpRequest(method="GET", base_and_path="https://my-bucket.s3.us-west-2.amazonaws.com/path/a file.txt")
    signer.apply(s3_req, s3_profile, include_secrets=True)
    assert s3_req.headers["x-amz-content-sha256"] == "UNSIGNED-PAYLOAD"

    # Preview redacts secrets
    prev_req = CompiledHttpRequest(method="GET", base_and_path="https://ec2.us-east-1.amazonaws.com/")
    signer.apply(prev_req, profile, include_secrets=False)
    assert prev_req.headers["x-amz-security-token"] == REDACTED_VALUE
    assert "AWS_SECRET_VAL" not in prev_req.headers["Authorization"]


def test_xml_codec_anti_xxe_roundtrip_and_openapi_xml_error_normalization():
    # XXE / DOCTYPE rejected cleanly
    with pytest.raises(ValueError, match="DOCTYPE"):
        parse_xml_to_dict(b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><foo/>')

    # Dict <-> XML roundtrip
    xml_bytes = encode_dict_to_xml("CreateBucketConfiguration", {"LocationConstraint": "cn-north-1"})
    parsed = parse_xml_to_dict(xml_bytes)
    assert parsed == {"CreateBucketConfiguration": {"LocationConstraint": "cn-north-1"}}

    # Error extraction covers AWS Query/IAM/STS, S3, and EC2 formats
    query_err = (
        b'<ErrorResponse xmlns="https://iam.amazonaws.com/doc/2010-05-08/">'
        b"<Error><Code>NoSuchEntity</Code><Message>Role missing</Message></Error>"
        b"<RequestId>req-iam-1</RequestId></ErrorResponse>"
    )
    assert extract_xml_cloud_error(query_err) == ("NoSuchEntity", "Role missing", "req-iam-1")

    s3_err = b"<Error><Code>AccessDenied</Code><Message>Access Denied</Message><RequestId>req-s3-2</RequestId></Error>"
    assert extract_xml_cloud_error(s3_err) == ("AccessDenied", "Access Denied", "req-s3-2")

    # classify_response_payload keeps raw XML text in `data` and structured dict in `parsed_data`
    inv_payload = classify_response_payload(query_err, {"Content-Type": "application/xml; charset=utf-8"})
    assert inv_payload.kind == "xml"
    assert isinstance(inv_payload.data, str)
    assert inv_payload.parsed_data["ErrorResponse"]["RequestId"] == "req-iam-1"

    # OpenApiHttpDriver surfaces XML cloud error code/message/request_id in InvocationResult
    driver = protocol_registry.require("openapi_http")
    op = OperationSpec(
        ref=OperationRef(service_id="aws_iam", operation_id="GetRole"),
        protocol_id="openapi_http",
        name="GetRole",
        http_method="POST",
        path_template="/",
    )
    profile = ResolvedCredentialProfile(env_id="p1", env_name="AWS", endpoint="https://iam.amazonaws.com")
    transport = InMemoryMockTransport(
        lambda _req, _t=15.0: RawHttpResponse(status_code=404, headers={"Content-Type": "text/xml"}, body=query_err)
    )
    res = driver.execute(op, CanonicalRequest(body_mode="none"), profile, transport)
    assert res.ok is False
    assert res.error is not None
    assert res.error.code == "NoSuchEntity"
    assert res.error.message == "Role missing"
    assert res.protocol_meta["request_id"] == "req-iam-1"
