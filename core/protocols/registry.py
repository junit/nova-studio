"""ProtocolDriver registry and default protocol bundle."""

from __future__ import annotations

from typing import Any

from .driver import ProtocolDriver
from .drivers import (
    AliyunAcs3Driver,
    CustomHttpRpcDriver,
    OpenApiHttpDriver,
    TencentApi3Driver,
    TencentImV4Driver,
)
from .signers import SignerRegistry, default_signer_registry


class ProtocolRegistry:
    """Thread-safe lookup registry mapping protocol_id -> ProtocolDriver."""

    def __init__(self) -> None:
        self._drivers: dict[str, ProtocolDriver] = {}

    def register(self, driver: ProtocolDriver) -> None:
        key = str(driver.protocol_id or "").strip().lower()
        if not key:
            raise ValueError("protocol_id 不能为空")
        self._drivers[key] = driver

    def get(self, protocol_id: str) -> ProtocolDriver | None:
        return self._drivers.get(str(protocol_id or "").strip().lower())

    def require(self, protocol_id: str) -> ProtocolDriver:
        driver = self.get(protocol_id)
        if driver is None:
            raise KeyError(f"未注册的协议驱动: {protocol_id}")
        return driver

    def list_protocol_ids(self) -> list[str]:
        return list(self._drivers.keys())

    def list_capabilities(self) -> list[dict[str, Any]]:
        return [driver.capabilities.to_dict() for driver in self._drivers.values()]


def build_default_protocol_registry(
    signers: SignerRegistry | None = None,
) -> ProtocolRegistry:
    reg = ProtocolRegistry()
    shared_signers = signers or default_signer_registry()
    for driver in (
        TencentImV4Driver(shared_signers),
        TencentApi3Driver(shared_signers),
        OpenApiHttpDriver(shared_signers),
        AliyunAcs3Driver(shared_signers),
        CustomHttpRpcDriver(shared_signers),
    ):
        reg.register(driver)
    return reg


protocol_registry = build_default_protocol_registry()
