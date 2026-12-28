"""Standalone Nova Studio remote sandbox gateway entrypoint."""

from __future__ import annotations

import os

import uvicorn

from core.agent.sandbox.gateway import create_sandbox_gateway_app
from core.agent.sandbox.protocol import _non_negative_int, _parse_module_list, _positive_float

_DEFAULT_PREIMPORT = "numpy,pandas,matplotlib,openpyxl,PIL"


def main() -> None:
    host = os.getenv("NOVA_STUDIO_SANDBOX_GATEWAY_HOST", "127.0.0.1")
    port = int(os.getenv("NOVA_STUDIO_SANDBOX_GATEWAY_PORT", "8765"))
    token = os.getenv("NOVA_STUDIO_SANDBOX_GATEWAY_TOKEN") or None
    warm_pool_size = _non_negative_int(os.getenv("NOVA_STUDIO_SANDBOX_WARM_POOL_SIZE", "2"), 2)
    warm_pool_ttl = _positive_float(os.getenv("NOVA_STUDIO_SANDBOX_WARM_POOL_TTL_SECONDS", "600"), 600.0)
    raw_preimport = os.getenv("NOVA_STUDIO_SANDBOX_PREIMPORT")
    if raw_preimport is None:
        raw_preimport = _DEFAULT_PREIMPORT if warm_pool_size > 0 else ""
    preimport_modules = _parse_module_list(raw_preimport)
    max_sessions = max(1, _non_negative_int(os.getenv("NOVA_STUDIO_SANDBOX_MAX_SESSIONS", "16"), 16))
    advertise_url = (os.getenv("NOVA_STUDIO_SANDBOX_GATEWAY_ADVERTISE_URL") or "").strip() or None
    gateway_id = (os.getenv("NOVA_STUDIO_SANDBOX_GATEWAY_ID") or "").strip() or None
    raw_caps = (os.getenv("NOVA_STUDIO_SANDBOX_GATEWAY_CAPABILITIES") or "code,browser").strip()
    capabilities = tuple(part.strip().lower() for part in raw_caps.split(",") if part.strip()) or ("code", "browser")
    heartbeat_interval = _positive_float(
        os.getenv("NOVA_STUDIO_SANDBOX_GATEWAY_HEARTBEAT_INTERVAL", "5"),
        5.0,
    )
    app = create_sandbox_gateway_app(
        auth_token=token,
        warm_pool_size=warm_pool_size,
        warm_pool_ttl_seconds=warm_pool_ttl,
        preimport_modules=preimport_modules,
        bind_host=host,
        max_sessions=max_sessions,
        advertise_url=advertise_url,
        gateway_id=gateway_id,
        capabilities=capabilities,
        heartbeat_interval_seconds=heartbeat_interval,
    )
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
