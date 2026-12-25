import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


def test_ollama_official_bypass_never_skips_local_port_validation():
    from apis.agent_runtime_routes import _is_official_model_base_url

    assert _is_official_model_base_url("ollama", "http://localhost:6379") is False
    assert _is_official_model_base_url("ollama", "http://localhost:11434") is False


def test_non_admin_can_probe_allowed_local_ollama_without_key():
    from unittest.mock import MagicMock, patch

    from apis.agent_schemas import FetchModelsPayload
    from apis.agent_runtime_routes import fetch_available_models
    from core.auth import CurrentUser

    response = MagicMock(status_code=200)
    response.json.return_value = {"models": [{"name": "llama3"}]}
    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.get.return_value = response
    with patch("core.agent.model_url_guard.create_guarded_httpx_client", return_value=fake_client):
        non_admin_res = fetch_available_models(
            FetchModelsPayload(provider="ollama", base_url="http://localhost:11434"),
            CurrentUser("user-1"),
        )
        assert non_admin_res["source"] == "preset"
        fake_client.get.assert_not_called()

        admin_res = fetch_available_models(
            FetchModelsPayload(provider="ollama", base_url="http://localhost:11434"),
            CurrentUser("admin-1", frozenset({"admin"})),
        )
    assert admin_res["source"] == "remote"
    assert admin_res["models"] == ["llama3"]


def test_official_model_probe_does_not_bypass_dns_ssrf_guard(monkeypatch):
    import pytest
    from fastapi import HTTPException
    from unittest.mock import patch

    from apis.agent_schemas import FetchModelsPayload
    from apis.agent_runtime_routes import fetch_available_models
    from core.auth import CurrentUser

    monkeypatch.setattr(
        "core.agent.model_url_guard.socket.getaddrinfo",
        lambda host, port=None, **_: [(2, 1, 6, "", ("127.0.0.1", port or 443))],
    )
    with patch("core.agent.model_url_guard.create_guarded_httpx_client") as make_client:
        with pytest.raises(HTTPException) as exc_info:
            fetch_available_models(
                FetchModelsPayload(
                    provider="deepseek",
                    base_url="https://api.deepseek.com",
                ),
                CurrentUser("user-1"),
            )
    assert exc_info.value.status_code == 422
    make_client.assert_not_called()


def test_persistence_rejects_private_model_base_url():
    """BOT 持久化层必须拦截内网模型地址，不得仅在 /models 探测时校验。"""
    import pytest
    from fastapi import HTTPException

    from apis.agent_runtime_routes import _validate_model_override_for_persistence
    from core.auth import CurrentUser

    override = {"provider": "custom", "base_url": "http://10.0.0.5:8000/v1", "api_key": "sk-user"}
    with pytest.raises(HTTPException) as exc_info:
        _validate_model_override_for_persistence(override, CurrentUser("user-1", frozenset({"operator"})))
    assert exc_info.value.status_code == 422


def _fake_public_getaddrinfo(host, port=None, **_kwargs):
    """沙箱内无真实 DNS；统一伪装解析到公网地址以测策略逻辑。"""
    return [(2, 1, 6, "", ("93.184.216.34", port or 443))]


def test_persistence_non_admin_custom_url_requires_own_api_key(monkeypatch):
    import pytest
    from fastapi import HTTPException

    from apis.agent_runtime_routes import _validate_model_override_for_persistence
    from core.auth import CurrentUser

    class _Cfg:
        provider = "deepseek"

    from apis import agent_dependencies

    monkeypatch.setattr("core.agent.model_url_guard.socket.getaddrinfo", _fake_public_getaddrinfo)
    monkeypatch.setattr(agent_dependencies.bot_manager, "get_llm_config", lambda: _Cfg())
    override = {"provider": "custom", "base_url": "https://relay.example.com/v1"}
    with pytest.raises(HTTPException) as exc_info:
        _validate_model_override_for_persistence(override, CurrentUser("user-1", frozenset({"operator"})))
    assert exc_info.value.status_code == 403

    override_with_key = {"provider": "custom", "base_url": "https://relay.example.com/v1", "api_key": "sk-user"}
    assert _validate_model_override_for_persistence(override_with_key, CurrentUser("user-1", frozenset({"operator"}))) is override_with_key


def test_persistence_non_admin_official_or_local_url_without_key_allowed(monkeypatch):
    from apis.agent_runtime_routes import _validate_model_override_for_persistence
    from core.auth import CurrentUser

    monkeypatch.setattr("core.agent.model_url_guard.socket.getaddrinfo", _fake_public_getaddrinfo)

    official = {"provider": "deepseek", "base_url": "https://api.deepseek.com/v1"}
    assert _validate_model_override_for_persistence(official, CurrentUser("user-1", frozenset({"operator"}))) is official

    local = {"provider": "ollama", "base_url": "http://localhost:11434"}
    assert _validate_model_override_for_persistence(local, CurrentUser("user-1", frozenset({"operator"}))) is local


def test_engine_create_model_rejects_private_base_url():
    """实际出站构造路径（engine.create_model）也必须拦截内网地址。"""
    import pytest

    from core.agent.engine import agent_engine
    from core.agent.models import LLMConfig

    cfg = LLMConfig(provider="custom", model_name="m", base_url="http://169.254.169.254/v1", api_key="k")
    with pytest.raises(ValueError, match="安全策略拒绝"):
        agent_engine.create_model(cfg)


def test_engine_create_model_uses_sdk_transport_timeouts(monkeypatch):
    from core.agent.engine import agent_engine
    from core.agent.models import LLMConfig

    monkeypatch.setattr("core.agent.model_url_guard.socket.getaddrinfo", _fake_public_getaddrinfo)
    model = agent_engine.create_model(LLMConfig(
        provider="custom", model_name="test", base_url="https://model.example.com/v1", api_key="test-key",
    ))

    with model.client as client:
        assert client._client.timeout.as_dict() == {
            "connect": 5.0,
            "read": 60.0,
            "write": 60.0,
            "pool": 60.0,
        }
        assert client.max_retries == 0


def test_configured_private_ip_is_allowed_only_when_explicitly_allowlisted(monkeypatch):
    import pytest

    from core.agent.model_url_guard import UnsafeModelUrlError, validate_model_base_url

    url = "http://10.0.0.5:11434/v1"
    with pytest.raises(UnsafeModelUrlError):
        validate_model_base_url(url)

    monkeypatch.setenv("NOVA_STUDIO_ALLOW_PRIVATE_MODEL_HOSTS", "10.0.0.5")
    assert validate_model_base_url(url) == url


def test_configured_private_dns_host_requires_private_resolution(monkeypatch):
    import pytest

    from core.agent.model_url_guard import UnsafeModelUrlError, validate_model_base_url

    monkeypatch.setattr(
        "core.agent.model_url_guard.socket.getaddrinfo",
        lambda host, port=None, **_: [(2, 1, 6, "", ("192.168.20.10", port or 8000))],
    )
    url = "http://gpu.internal:8000/v1"
    with pytest.raises(UnsafeModelUrlError):
        validate_model_base_url(url)

    monkeypatch.setenv("NOVA_STUDIO_ALLOW_PRIVATE_MODEL_HOSTS", "gpu.internal")
    assert validate_model_base_url(url) == url


def test_private_host_allowlist_supports_cidr_without_allowing_public_dns(monkeypatch):
    import pytest

    from core.agent.model_url_guard import UnsafeModelUrlError, validate_model_base_url

    monkeypatch.setenv("NOVA_STUDIO_ALLOW_PRIVATE_MODEL_HOSTS", "192.168.20.0/24")
    assert validate_model_base_url("http://192.168.20.10:8000/v1").endswith("/v1")

    with pytest.raises(UnsafeModelUrlError):
        validate_model_base_url("http://192.168.21.10:8000/v1")

    monkeypatch.setattr(
        "core.agent.model_url_guard.socket.getaddrinfo",
        lambda host, port=None, **_: [(2, 1, 6, "", ("192.168.20.11", port or 8000))],
    )
    with pytest.raises(UnsafeModelUrlError):
        validate_model_base_url("http://unlisted.internal:8000/v1")


def test_malformed_model_url_is_rejected_as_policy_error():
    import pytest

    from core.agent.model_url_guard import UnsafeModelUrlError, validate_model_base_url

    with pytest.raises(UnsafeModelUrlError):
        validate_model_base_url("http://gpu.internal:not-a-port/v1")


def test_official_model_hosts_support_transparent_proxy_fake_ip_out_of_the_box(monkeypatch):
    """内置官方公共模型服务在被透明代理（Clash/Surge TUN 模式）映射为 198.18.0.0/15 Fake-IP 时应免配自动放行。"""
    import pytest

    from core.agent.model_url_guard import UnsafeModelUrlError, validate_model_base_url

    monkeypatch.delenv("NOVA_STUDIO_ALLOW_PRIVATE_MODEL_HOSTS", raising=False)

    # 1. 官方域名解析为 Clash/Surge 常见的 198.18.x.x -> 自动信任放行
    monkeypatch.setattr(
        "core.agent.model_url_guard.socket.getaddrinfo",
        lambda host, port=None, **_: [(2, 1, 6, "", ("198.18.2.185", port or 443))],
    )
    assert validate_model_base_url("https://api.deepseek.com/v1") == "https://api.deepseek.com/v1"
    assert validate_model_base_url("https://dashscope.aliyuncs.com/compatible-mode/v1").endswith("/v1")
    assert validate_model_base_url("https://api.openai.com/v1") == "https://api.openai.com/v1"

    # 2. 未列入官方名单的任意未知/内网域名哪怕解析到 198.18.x.x 也必须坚决拦截
    with pytest.raises(UnsafeModelUrlError):
        validate_model_base_url("https://unlisted-service.internal/v1")

    # 3. 官方域名若被恶意 DNS 劫持到内网 10.x / 192.168.x / 127.0.0.1，必须坚决拦截
    monkeypatch.setattr(
        "core.agent.model_url_guard.socket.getaddrinfo",
        lambda host, port=None, **_: [(2, 1, 6, "", ("127.0.0.1", port or 443))],
    )
    with pytest.raises(UnsafeModelUrlError):
        validate_model_base_url("https://api.deepseek.com/v1")

    monkeypatch.setattr(
        "core.agent.model_url_guard.socket.getaddrinfo",
        lambda host, port=None, **_: [(2, 1, 6, "", ("10.0.0.1", port or 443))],
    )
    with pytest.raises(UnsafeModelUrlError):
        validate_model_base_url("https://api.deepseek.com/v1")


def test_model_url_guard_blocks_cgnat_azure_wire_and_disables_redirects(monkeypatch):
    import pytest

    from core.agent.engine import agent_engine
    from core.agent.model_url_guard import (
        UnsafeModelUrlError,
        is_official_model_base_url,
        validate_model_base_url,
    )
    from core.agent.models import LLMConfig

    assert is_official_model_base_url("deepseek", "https://api.openai.com/v1") is False
    assert is_official_model_base_url("openai", "https://api.openai.com/v1") is True

    with pytest.raises(UnsafeModelUrlError):
        validate_model_base_url("http://100.64.0.1:8080/v1")
    with pytest.raises(UnsafeModelUrlError):
        validate_model_base_url("http://168.63.129.16/v1")

    monkeypatch.setattr("core.agent.model_url_guard.socket.getaddrinfo", _fake_public_getaddrinfo)
    model = agent_engine.create_model(
        LLMConfig(
            provider="custom",
            model_name="test",
            base_url="https://model.example.com/v1",
            api_key="test-key",
        )
    )
    try:
        assert model.client._client.follow_redirects is False
    finally:
        model.client.close()


def test_non_admin_cannot_forward_global_api_key_via_models_probe_or_bot_override(tmp_path, monkeypatch):
    from unittest.mock import patch

    from apis import agent_dependencies
    from apis.agent_runtime_routes import fetch_available_models
    from apis.agent_schemas import FetchModelsPayload
    from core.agent.bot_manager import BotManager
    from core.agent.engine import AgentEngine
    from core.agent.models import LLMConfig
    from core.auth import CurrentUser

    manager = BotManager(data_dir=str(tmp_path / "data"))
    manager.save_llm_config(
        LLMConfig(
            provider="deepseek",
            model_name="deepseek-chat",
            base_url="https://api.deepseek.com",
            api_key="sk-global-admin-secret-key",
        )
    )
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)

    captured_headers = {}

    class _Resp:
        status_code = 200

        def json(self):
            return {"data": [{"id": "local-model"}]}

    def fake_get(url, headers=None, **_kwargs):
        captured_headers[url] = dict(headers or {})
        return _Resp()

    from unittest.mock import MagicMock
    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.get.side_effect = fake_get
    monkeypatch.setattr(
        "core.agent.model_url_guard.socket.getaddrinfo",
        lambda host, port=None, **_: [(2, 1, 6, "", ("93.184.216.34", port or 443))],
    )
    with patch("core.agent.model_url_guard.create_guarded_httpx_client", return_value=fake_client):
        local_probe = fetch_available_models(
            FetchModelsPayload(provider="deepseek", base_url="http://127.0.0.1:8080/v1"),
            CurrentUser("user-1", frozenset({"operator"})),
        )
        assert local_probe["source"] == "preset"
        assert captured_headers == {}

        fetch_available_models(
            FetchModelsPayload(
                provider="deepseek",
                base_url="https://custom.example.com/v1",
                api_key="sk-user-own-key",
            ),
            CurrentUser("user-1", frozenset({"operator"})),
        )
    assert captured_headers
    assert all(hdrs.get("Authorization") == "Bearer sk-user-own-key" for hdrs in captured_headers.values())
    assert all("sk-global-admin-secret-key" not in str(hdrs) for hdrs in captured_headers.values())

    engine = AgentEngine(manager=manager)
    bot = manager.create_bot(
        bot_id="custom_local_bot",
        name="Local Bot",
        description="D" * 1000,
        base_prompt="P" * 2000,
        model_override={
            "provider": "deepseek",
            "base_url": "http://127.0.0.1:8080/v1",
            "model_name": "local",
        },
        owner_id="user-1",
    )
    reloaded = manager.get_bot("custom_local_bot")
    assert reloaded is not None
    assert reloaded.base_prompt == "P" * 2000
    assert reloaded.description == "D" * 1000
    assert engine.get_effective_llm_config(reloaded).api_key == ""


def test_bot_model_override_api_key_is_stored_outside_sqlite_and_masked_on_read(tmp_path, monkeypatch):
    from apis import agent_bot_routes, agent_dependencies
    from core.agent.bot_manager import BotManager
    from core.agent.engine import AgentEngine

    manager = BotManager(data_dir=str(tmp_path / "data"))
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)
    engine = AgentEngine(manager=manager)
    monkeypatch.setattr(agent_dependencies, "agent_engine", engine)

    bot = manager.create_bot(
        bot_id="secret_override_bot",
        name="Secret Bot",
        model_override={
            "provider": "custom",
            "base_url": "https://relay.example.com/v1",
            "model_name": "m1",
            "api_key": "sk-user-owned-secret-9999",
        },
        owner_id="user-1",
    )
    # SQLite definition_json must not retain raw api_key.
    db_row = manager.metadata_store.get_bot("secret_override_bot")
    assert db_row is not None
    assert "sk-user-owned-secret-9999" not in str(db_row.get("model_override") or {})

    # API response must mask api_key.
    formatted = agent_bot_routes._format_bot_response(bot)
    assert formatted["model_override"]["api_key"] == ""
    assert formatted["model_override"]["has_api_key"] is True
    assert "sk-user-owned-secret-9999" not in str(formatted)

    # Runtime execution resolves the saved per-bot key.
    reloaded = manager.get_bot("secret_override_bot")
    assert reloaded is not None
    assert engine.get_effective_llm_config(reloaded).api_key == "sk-user-owned-secret-9999"


def test_layered_local_model_port_policy(tmp_path, monkeypatch):
    import pytest

    from core.agent.model_url_guard import UnsafeModelUrlError, validate_model_base_url
    from core.network_settings import PrivateOrigins, save_deployment_network
    from core.persistence import SqliteAppSettingsStore

    store = SqliteAppSettingsStore(str(tmp_path / "net.sqlite3"))
    monkeypatch.delenv("NOVA_STUDIO_LOCAL_MODEL_ALLOWED_PORTS", raising=False)
    monkeypatch.delenv("NOVA_STUDIO_NETWORK_CONFIG", raising=False)

    # 1. Local dev unauthenticated mode: popular unprivileged ports work, infra/privileged stay blocked.
    monkeypatch.setenv("NOVA_STUDIO_APP_ENV", "development")
    monkeypatch.setenv("NOVA_STUDIO_AUTH_ENABLED", "false")
    for port in (1234, 3000, 3245, 4000, 8000, 8080, 8317, 11434, 30000):
        assert validate_model_base_url(f"http://localhost:{port}/v1", db_path=store.path) == f"http://localhost:{port}/v1"
    for blocked in (22, 80, 3306, 5432, 6379, 27017):
        with pytest.raises(UnsafeModelUrlError, match="允许列表"):
            validate_model_base_url(f"http://localhost:{blocked}/v1", db_path=store.path)

    # 2. Production or auth-enabled mode: curated default allowlist enforced.
    for env_mode, auth_flag in (("production", "false"), ("development", "true")):
        monkeypatch.setenv("NOVA_STUDIO_APP_ENV", env_mode)
        monkeypatch.setenv("NOVA_STUDIO_AUTH_ENABLED", auth_flag)
        for allowed in (1234, 3000, 4000, 8000, 8080, 8317, 11434, 30000):
            assert validate_model_base_url(f"http://127.0.0.1:{allowed}/v1", db_path=store.path).endswith(f":{allowed}/v1")
        for unlisted in (3245, 9999):
            with pytest.raises(UnsafeModelUrlError, match="允许列表"):
                validate_model_base_url(f"http://127.0.0.1:{unlisted}/v1", db_path=store.path)

    # 3. Online SQLite deployment setting expands production ports without restart.
    monkeypatch.setenv("NOVA_STUDIO_APP_ENV", "production")
    monkeypatch.setenv("NOVA_STUDIO_AUTH_ENABLED", "true")
    save_deployment_network(
        store,
        PrivateOrigins(local_model_allowed_ports="3245, 8317"),
        expected_version=0,
        updated_by="network-admin",
    )
    assert validate_model_base_url("http://localhost:3245/v1", db_path=store.path) == "http://localhost:3245/v1"
    with pytest.raises(UnsafeModelUrlError, match="允许列表"):
        validate_model_base_url("http://localhost:9999/v1", db_path=store.path)

    # 4. Env wildcard "*" permits unprivileged ports even in production while still blocking infra/privileged.
    monkeypatch.setenv("NOVA_STUDIO_LOCAL_MODEL_ALLOWED_PORTS", "*")
    assert validate_model_base_url("http://localhost:9999/v1", db_path=store.path) == "http://localhost:9999/v1"
    for blocked in (22, 6379, 5432, 443):
        with pytest.raises(UnsafeModelUrlError, match="允许列表"):
            validate_model_base_url(f"http://localhost:{blocked}/v1", db_path=store.path)

    # 5. Explicit env list overrides SQLite setting.
    monkeypatch.setenv("NOVA_STUDIO_LOCAL_MODEL_ALLOWED_PORTS", "8080")
    assert validate_model_base_url("http://localhost:8080/v1", db_path=store.path) == "http://localhost:8080/v1"
    with pytest.raises(UnsafeModelUrlError, match="端口"):
        validate_model_base_url("http://localhost:3245/v1", db_path=store.path)

    # 6. Invalid env fails closed.
    monkeypatch.setenv("NOVA_STUDIO_LOCAL_MODEL_ALLOWED_PORTS", "not-a-port")
    with pytest.raises(UnsafeModelUrlError, match="NOVA_STUDIO_LOCAL_MODEL_ALLOWED_PORTS"):
        validate_model_base_url("http://localhost:8080/v1", db_path=store.path)


def test_multi_provider_profiles_preserve_keys_and_live_test_is_guarded(tmp_path, monkeypatch):
    from unittest.mock import MagicMock

    import pytest
    from fastapi import HTTPException

    from apis import agent_dependencies
    from apis.agent_runtime_routes import save_llm_config, test_llm_connection
    from apis.agent_schemas import LLMConfigPayload, TestLLMConfigPayload
    from core.agent.bot_manager import BotManager
    from core.auth import CurrentUser

    manager = BotManager(data_dir=str(tmp_path / "data"))
    monkeypatch.setattr(agent_dependencies, "bot_manager", manager)
    admin = CurrentUser("admin-1", frozenset({"admin"}))

    # 1. Save active default provider: deepseek
    save_llm_config(
        LLMConfigPayload(
            provider="deepseek",
            model_name="deepseek-chat",
            base_url="https://api.deepseek.com",
            api_key="sk-deepseek-secret-1111",
            activate=True,
        ),
        admin,
    )

    # 2. Save standby provider profile (custom) with activate=False -> active remains deepseek
    save_llm_config(
        LLMConfigPayload(
            provider="custom",
            model_name="my-proxy-model",
            base_url="http://localhost:8317/v1",
            api_key="sk-custom-secret-2222",
            activate=False,
        ),
        admin,
    )
    masked = manager.get_masked_llm_config()
    assert masked["provider"] == "deepseek"
    assert masked["api_key"] == ""
    assert masked["has_api_key"] is True
    assert masked["provider_profiles"]["deepseek"]["has_api_key"] is True
    assert masked["provider_profiles"]["deepseek"]["api_key"] == ""
    assert masked["provider_profiles"]["custom"]["has_api_key"] is True
    assert masked["provider_profiles"]["custom"]["api_key"] == ""
    assert "sk-deepseek-secret-1111" not in str(masked)
    assert "sk-custom-secret-2222" not in str(masked)

    # 3. Promote custom to active default with blank api_key -> reuses saved custom key, keeps deepseek key
    save_llm_config(
        LLMConfigPayload(
            provider="custom",
            model_name="my-proxy-model",
            base_url="http://localhost:8317/v1",
            api_key="",
            activate=True,
        ),
        admin,
    )
    active = manager.get_llm_config()
    assert active.provider == "custom"
    assert active.api_key == "sk-custom-secret-2222"
    assert active.provider_profiles["deepseek"].api_key == "sk-deepseek-secret-1111"

    # 4. Switch back to deepseek with blank api_key -> deepseek key intact
    save_llm_config(
        LLMConfigPayload(
            provider="deepseek",
            model_name="deepseek-reasoner",
            base_url="https://api.deepseek.com",
            api_key="",
            activate=True,
        ),
        admin,
    )
    restored = manager.get_llm_config()
    assert restored.provider == "deepseek"
    assert restored.model_name == "deepseek-reasoner"
    assert restored.api_key == "sk-deepseek-secret-1111"
    assert restored.provider_profiles["custom"].api_key == "sk-custom-secret-2222"

    # 5. Live test standby provider directly: rejects blocked infra port, reuses saved key only when URL matches
    with pytest.raises(HTTPException) as exc_info:
        test_llm_connection(
            TestLLMConfigPayload(
                provider="custom",
                model_name="my-proxy-model",
                base_url="http://localhost:6379/v1",
            ),
            admin,
        )
    assert exc_info.value.status_code == 422

    captured_cfgs = []

    def fake_create_model(cfg):
        captured_cfgs.append(cfg)
        m = MagicMock(return_value="pong")
        m._owns_client = False
        return m

    monkeypatch.setattr(agent_dependencies.agent_engine, "create_model", fake_create_model)
    result = test_llm_connection(
        TestLLMConfigPayload(
            provider="custom",
            model_name="my-proxy-model",
            base_url="http://localhost:8317/v1",
        ),
        admin,
    )
    assert result["success"] is True
    assert captured_cfgs[-1].api_key == "sk-custom-secret-2222"

    # Different URL without explicit api_key must NOT leak saved custom key
    test_llm_connection(
        TestLLMConfigPayload(
            provider="custom",
            model_name="other-model",
            base_url="http://localhost:3245/v1",
        ),
        admin,
    )
    assert captured_cfgs[-1].api_key == ""


def test_llm_config_encrypted_in_db_and_auto_migrates_legacy_file(tmp_path):
    import json
    import sqlite3

    from core.agent.bot_manager import BotManager
    from core.agent.models import LLMConfig, ProviderProfile

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    legacy_path = data_dir / "llm_config.json"
    legacy_path.write_text(
        json.dumps(
            {
                "provider": "deepseek",
                "model_name": "deepseek-chat",
                "base_url": "https://api.deepseek.com",
                "api_key": "sk-legacy-deepseek-7777",
                "provider_profiles": {
                    "custom": {
                        "model_name": "proxy-m",
                        "base_url": "http://localhost:8317/v1",
                        "api_key": "sk-legacy-custom-8888",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    # Instantiating BotManager auto-migrates legacy plaintext JSON into encrypted DB storage and removes the file.
    manager = BotManager(data_dir=str(data_dir))
    assert not legacy_path.exists()

    conn = sqlite3.connect(data_dir / "nova_studio.sqlite3")
    try:
        row = conn.execute(
            "SELECT value_json FROM app_settings WHERE setting_key = 'agent.llm_config.v1'"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    raw_db_json = row[0]
    assert "sk-legacy-deepseek-7777" not in raw_db_json
    assert "sk-legacy-custom-8888" not in raw_db_json
    assert json.loads(raw_db_json)["secrets"]["ciphertext_b64"]

    loaded = manager.get_llm_config()
    assert loaded.api_key == "sk-legacy-deepseek-7777"
    assert loaded.provider_profiles["custom"].api_key == "sk-legacy-custom-8888"
    masked = manager.get_masked_llm_config()
    assert "sk-legacy-deepseek-7777" not in str(masked)
    assert "sk-legacy-custom-8888" not in str(masked)

    # Subsequent saves stay encrypted in DB and do not recreate llm_config.json.
    manager.save_llm_config(
        LLMConfig(
            provider="custom",
            model_name="proxy-m2",
            base_url="http://localhost:8317/v1",
            api_key="sk-new-custom-9999",
            provider_profiles={
                "deepseek": ProviderProfile(
                    model_name="deepseek-chat",
                    base_url="https://api.deepseek.com",
                    api_key="sk-legacy-deepseek-7777",
                )
            },
        )
    )
    assert not legacy_path.exists()
    reloaded = BotManager(data_dir=str(data_dir)).get_llm_config()
    assert reloaded.api_key == "sk-new-custom-9999"
    assert reloaded.provider_profiles["deepseek"].api_key == "sk-legacy-deepseek-7777"
