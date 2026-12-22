"""Phase C verification: Tier-1 cloud probes, /readyz, and unified deployment checks."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from fastapi.responses import JSONResponse
import pytest

import app as app_module
from apis.protocol_routes import test_provider_profile_route as _route_test_provider_profile
from core import config as config_module
from core.auth import CurrentUser
from core.db_backend import check_database_health, close_postgres_pools
from core.persistence import SqliteAuditStore, initialize_database
from core.protocols import (
    InMemoryMockTransport,
    RawHttpResponse,
    UnifiedCredentialVault,
    reset_unified_vault_schema_cache,
    test_provider_profile as _probe_provider_profile,
)
from scripts.check_deployment import check_deployment, main as check_deployment_main


def _rsa_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")


def test_provider_profile_live_probes_all_five_clouds():
    """Verify Tier-1 STS/token probes across Alibaba Cloud, Tencent Cloud, AWS, GCP, and Azure."""
    # 1. Alibaba Cloud STS success & 403 error
    ali_prof = {
        "profile_id": "p_ali",
        "name": "Aliyun Prod",
        "provider": "alibaba_cloud",
        "region": "cn-hangzhou",
        "endpoint": "",
        "auth_scheme": "acs3_hmac_sha256",
        "auth_config": {"access_key_id": "LTAI_DEMO"},
        "auth_secrets": {"access_key_secret": "ali-top-secret"},
    }
    ali_ok_tp = InMemoryMockTransport(
        responses=[
            RawHttpResponse(
                status_code=200,
                headers={"Content-Type": "application/json"},
                body=json.dumps(
                    {
                        "RequestId": "req-ali-1",
                        "AccountId": "123456789012",
                        "Arn": "acs:ram::123456789012:root",
                        "UserId": "123456789012",
                    }
                ).encode("utf-8"),
            )
        ]
    )
    res_ali_ok = _probe_provider_profile(ali_prof, transport=ali_ok_tp)
    assert res_ali_ok["ok"] is True
    assert res_ali_ok["identity"]["AccountId"] == "123456789012"
    assert "ali-top-secret" not in json.dumps(res_ali_ok)

    ali_fail_tp = InMemoryMockTransport(
        responses=[
            RawHttpResponse(
                status_code=403,
                headers={"Content-Type": "application/json"},
                body=b'{"Code":"InvalidAccessKeyId.NotFound","Message":"Specified access key is not found."}',
            )
        ]
    )
    res_ali_fail = _probe_provider_profile(ali_prof, transport=ali_fail_tp)
    assert res_ali_fail["ok"] is False
    assert res_ali_fail["http_status"] == 403

    # 2. Tencent Cloud STS success & error
    tc_prof = {
        "profile_id": "p_tc",
        "name": "Tencent Prod",
        "provider": "tencent_cloud",
        "region": "ap-guangzhou",
        "endpoint": "",
        "auth_scheme": "tc3_hmac_sha256",
        "auth_config": {"secret_id": "AKID_DEMO"},
        "auth_secrets": {"secret_key": "tc-top-secret"},
    }
    tc_ok_tp = InMemoryMockTransport(
        responses=[
            RawHttpResponse(
                status_code=200,
                headers={"Content-Type": "application/json"},
                body=json.dumps(
                    {
                        "Response": {
                            "AccountId": "100012345678",
                            "Arn": "qcs::cam::uin/100012345678:root",
                            "UserId": "100012345678",
                            "RequestId": "tc-req-1",
                        }
                    }
                ).encode("utf-8"),
            )
        ]
    )
    res_tc_ok = _probe_provider_profile(tc_prof, transport=tc_ok_tp)
    assert res_tc_ok["ok"] is True
    assert res_tc_ok["identity"]["AccountId"] == "100012345678"
    assert "tc-top-secret" not in json.dumps(res_tc_ok)

    tc_fail_tp = InMemoryMockTransport(
        responses=[
            RawHttpResponse(
                status_code=401,
                headers={"Content-Type": "application/json"},
                body=b'{"Response":{"Error":{"Code":"AuthFailure.SignatureFailure","Message":"Signature invalid"}}}',
            )
        ]
    )
    res_tc_fail = _probe_provider_profile(tc_prof, transport=tc_fail_tp)
    assert res_tc_fail["ok"] is False

    # 3. AWS STS XML success & 403 XML failure
    aws_prof = {
        "profile_id": "p_aws",
        "name": "AWS Prod",
        "provider": "aws",
        "region": "us-west-2",
        "endpoint": "",
        "auth_scheme": "aws_sigv4",
        "auth_config": {"access_key_id": "AKIA_DEMO", "service": "s3"},
        "auth_secrets": {"secret_access_key": "aws-top-secret"},
    }
    aws_xml_ok = (
        "<GetCallerIdentityResponse xmlns='https://sts.amazonaws.com/doc/2011-06-15/'>"
        "<GetCallerIdentityResult>"
        "<Arn>arn:aws:iam::999888777666:user/ops</Arn>"
        "<UserId>AIDA999</UserId>"
        "<Account>999888777666</Account>"
        "</GetCallerIdentityResult>"
        "</GetCallerIdentityResponse>"
    ).encode("utf-8")
    aws_ok_tp = InMemoryMockTransport(
        responses=[
            RawHttpResponse(status_code=200, headers={"Content-Type": "text/xml"}, body=aws_xml_ok)
        ]
    )
    res_aws_ok = _probe_provider_profile(aws_prof, transport=aws_ok_tp)
    assert res_aws_ok["ok"] is True
    assert res_aws_ok["identity"]["Account"] == "999888777666"
    assert aws_ok_tp.sent_requests[0].base_and_path.startswith("https://sts.us-west-2.amazonaws.com")
    assert "aws-top-secret" not in json.dumps(res_aws_ok)

    aws_fail_tp = InMemoryMockTransport(
        responses=[
            RawHttpResponse(
                status_code=403,
                headers={"Content-Type": "text/xml"},
                body=b"<ErrorResponse><Error><Code>InvalidClientTokenId</Code><Message>bad token</Message></Error></ErrorResponse>",
            )
        ]
    )
    res_aws_fail = _probe_provider_profile(aws_prof, transport=aws_fail_tp)
    assert res_aws_fail["ok"] is False
    assert res_aws_fail["http_status"] == 403

    # 4. GCP Service Account JWT exchange (never exposes private key or access_token)
    gcp_pem = _rsa_pem()
    gcp_prof = {
        "profile_id": "p_gcp",
        "name": "GCP Prod",
        "provider": "gcp",
        "region": "global",
        "endpoint": "",
        "auth_scheme": "gcp_service_account",
        "auth_config": {
            "client_email": "ops@demo-proj.iam.gserviceaccount.com",
            "token_uri": "https://oauth2.googleapis.com/token",
            "scope": "https://www.googleapis.com/auth/cloud-platform",
        },
        "auth_secrets": {"private_key": gcp_pem},
    }
    gcp_ok_tp = InMemoryMockTransport(
        responses=[
            RawHttpResponse(
                status_code=200,
                headers={"Content-Type": "application/json"},
                body=b'{"access_token":"ya29.super_secret_gcp_tok","token_type":"Bearer","expires_in":3600}',
            )
        ]
    )
    res_gcp_ok = _probe_provider_profile(gcp_prof, transport=gcp_ok_tp)
    assert res_gcp_ok["ok"] is True
    assert res_gcp_ok["identity"]["client_email"] == "ops@demo-proj.iam.gserviceaccount.com"
    assert "ya29.super_secret_gcp_tok" not in json.dumps(res_gcp_ok)
    assert "BEGIN PRIVATE KEY" not in json.dumps(res_gcp_ok)

    gcp_fail_tp = InMemoryMockTransport(
        responses=[RawHttpResponse(status_code=401, body=b'{"error":"invalid_grant"}')]
    )
    res_gcp_fail = _probe_provider_profile(gcp_prof, transport=gcp_fail_tp)
    assert res_gcp_fail["ok"] is False

    # 5. Azure Entra ID OAuth2 exchange (never exposes client_secret or access_token)
    az_prof = {
        "profile_id": "p_az",
        "name": "Azure Prod",
        "provider": "azure",
        "region": "global",
        "endpoint": "",
        "auth_scheme": "oauth2_client_credentials",
        "auth_config": {
            "tenant_id": "tid-1234",
            "scope": "https://management.azure.com/.default",
        },
        "auth_secrets": {"client_id": "cid-1", "client_secret": "az-super-secret"},
    }
    az_ok_tp = InMemoryMockTransport(
        responses=[
            RawHttpResponse(
                status_code=200,
                headers={"Content-Type": "application/json"},
                body=b'{"access_token":"eyJ_secret_azure_tok","token_type":"Bearer","expires_in":1800}',
            )
        ]
    )
    res_az_ok = _probe_provider_profile(az_prof, transport=az_ok_tp)
    assert res_az_ok["ok"] is True
    assert res_az_ok["identity"]["tenant_id"] == "tid-1234"
    assert "eyJ_secret_azure_tok" not in json.dumps(res_az_ok)
    assert "az-super-secret" not in json.dumps(res_az_ok)

    az_fail_tp = InMemoryMockTransport(
        responses=[RawHttpResponse(status_code=401, body=b'{"error":"invalid_client"}')]
    )
    res_az_fail = _probe_provider_profile(az_prof, transport=az_fail_tp)
    assert res_az_fail["ok"] is False

    # 6. Unsupported scheme returns ok=False cleanly
    res_unsup = _probe_provider_profile(
        {
            "profile_id": "p_other",
            "name": "Other",
            "provider": "custom",
            "region": "",
            "endpoint": "",
            "auth_scheme": "bearer",
            "auth_config": {},
            "auth_secrets": {"token": "t"},
        }
    )
    assert res_unsup["ok"] is False
    assert res_unsup["error_code"] == "UNSUPPORTED_PROVIDER"


def test_provider_profile_test_route_and_404(tmp_path, monkeypatch):
    """Verify POST /api/protocols/provider-profiles/{profile_id}/test route, audit event, and 404."""
    db_file = tmp_path / "phasec_routes.sqlite3"
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv(
        "NOVA_STUDIO_CREDENTIAL_MASTER_KEY",
        base64.urlsafe_b64encode(b"c" * 32).decode("ascii"),
    )
    monkeypatch.setattr(config_module, "CONFIG_PATH", str(tmp_path / "missing_config.json"))
    initialize_database(str(db_file))
    reset_unified_vault_schema_cache()

    op_user = CurrentUser("alice", frozenset({"operator"}), {"iss": "https://idp", "tenant_id": "t1"})
    with pytest.raises(HTTPException) as exc_404:
        _route_test_provider_profile("nonexistent_prof", user=op_user)
    assert exc_404.value.status_code == 404

    vault = UnifiedCredentialVault(db_path=str(db_file))
    vault.upsert_provider_profile(
        profile_id="prof_ali_route",
        provider="alibaba_cloud",
        name="Ali Route",
        auth_scheme="acs3_hmac_sha256",
        auth_config={"access_key_id": "LTAI_ROUTE"},
        auth_secrets={"access_key_secret": "route-secret"},
        activate=True,
        scope=op_user.auth_scope,
    )

    monkeypatch.setattr(
        "apis.protocol_routes.test_provider_profile",
        lambda profile, ctx=None: {
            "ok": True,
            "provider": profile["provider"],
            "auth_scheme": profile["auth_scheme"],
            "http_status": 200,
            "cost_ms": 12,
            "identity": {"AccountId": "111222333"},
            "error_code": "",
            "error_message": "",
        },
    )
    resp = _route_test_provider_profile("prof_ali_route", user=op_user)
    assert resp["status"] == "success"
    assert resp["is_ok"] is True
    assert resp["data"]["identity"]["AccountId"] == "111222333"

    events = SqliteAuditStore(str(db_file)).list_recent(
        issuer="https://idp",
        tenant_id="t1",
        limit=10,
    )
    assert any(
        ev["action"] == "protocol.provider_profile.test" and ev["resource_id"] == "prof_ali_route"
        for ev in events
    )


def test_readyz_healthy_and_unhealthy_503(tmp_path, monkeypatch):
    """Verify /healthz and /readyz return 200 when DB is reachable and 503 without leaking secrets when down."""
    db_file = tmp_path / "readyz.sqlite3"
    initialize_database(str(db_file))
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", str(db_file))
    monkeypatch.setenv(
        "NOVA_STUDIO_CREDENTIAL_MASTER_KEY",
        base64.urlsafe_b64encode(b"r" * 32).decode("ascii"),
    )

    hz = app_module.healthz()
    assert hz["status"] == "ok"
    assert hz["storage_backend"] == "sqlite"

    rz_ok = app_module.readyz()
    assert isinstance(rz_ok, dict)
    assert rz_ok["status"] == "ready"
    assert rz_ok["vault_master_key_configured"] is True
    assert rz_ok["registered_protocols"] >= 5
    assert rz_ok["database"]["ok"] is True

    # Simulate unreachable PostgreSQL target and verify 503 fails closed without credential leak
    bad_dsn = "postgresql://tim:super_secret_pw@127.0.0.1:59999/timdb?connect_timeout=1"
    monkeypatch.setenv("NOVA_STUDIO_DATABASE_URL", bad_dsn)
    monkeypatch.setenv("NOVA_STUDIO_SQLITE_PATH", "")
    try:
        rz_fail = app_module.readyz()
        assert isinstance(rz_fail, JSONResponse)
        assert rz_fail.status_code == 503
        raw_body = rz_fail.body.decode("utf-8")
        parsed = json.loads(raw_body)
        assert parsed["status"] == "not_ready"
        assert parsed["storage_backend"] == "postgresql"
        assert parsed["database"]["ok"] is False
        assert "super_secret_pw" not in raw_body
    finally:
        close_postgres_pools()


def test_check_deployment_sqlite_and_pg_fail_closed(tmp_path, monkeypatch):
    """Verify scripts/check_deployment.py covers SQLite & PG fail-closed checks (plus live PG if configured)."""
    # 1. PostgreSQL without explicit master key MUST fail closed & redact DSN password
    monkeypatch.delenv("NOVA_STUDIO_CREDENTIAL_MASTER_KEY", raising=False)
    monkeypatch.delenv("NOVA_STUDIO_EXTENSION_MASTER_KEY", raising=False)
    fake_pg = "postgresql://mig:pg_secret_pwd@127.0.0.1:59998/tc?connect_timeout=1"
    res_pg_fail = check_deployment(fake_pg, require_master_key=True)
    assert res_pg_fail["passed"] is False
    assert res_pg_fail["backend"] == "postgresql"
    assert "pg_secret_pwd" not in json.dumps(res_pg_fail)
    assert res_pg_fail["checks"]["master_key"]["ok"] is False

    # 2. SQLite check delegates cleanly
    sqlite_file = tmp_path / "deploy_ok.sqlite3"
    initialize_database(str(sqlite_file))
    sqlite_res = check_deployment(str(sqlite_file))
    assert sqlite_res["backend"] == "sqlite"
    assert isinstance(sqlite_res["checks"], dict)

    # 3. Live PostgreSQL 16 verification when NOVA_STUDIO_TEST_POSTGRES_URL is supplied
    live_dsn = os.environ.get("NOVA_STUDIO_TEST_POSTGRES_URL", "").strip()
    if live_dsn:
        monkeypatch.setenv(
            "NOVA_STUDIO_CREDENTIAL_MASTER_KEY",
            base64.urlsafe_b64encode(b"k" * 32).decode("ascii"),
        )
        try:
            exit_code = check_deployment_main(["--database", live_dsn, "--bootstrap"])
            assert exit_code == 0

            health = check_database_health(live_dsn)
            assert health["ok"] is True
            assert health["backend"] == "postgresql"

            monkeypatch.setenv("NOVA_STUDIO_DATABASE_URL", live_dsn)
            rz_pg = app_module.readyz()
            assert isinstance(rz_pg, dict)
            assert rz_pg["status"] == "ready"
            assert rz_pg["storage_backend"] == "postgresql"
            assert rz_pg["stateless_cluster_ready"] is True
            assert rz_pg["blob_store_mode"] == "db"
            assert rz_pg["database"]["ok"] is True
        finally:
            close_postgres_pools()
