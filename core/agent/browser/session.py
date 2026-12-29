"""Per-run isolated browser session manager coordinating container, egress proxy, and quarantine."""

from __future__ import annotations

import atexit
import base64
from collections import deque
import logging
import os
import queue
import secrets
import shutil
import struct
import subprocess
import threading
import time
import uuid
from contextlib import suppress
from typing import Any, Callable

from core.agent.executor_transport import decode_message, encode_message
from core.agent.sandbox.container_runtime import (
    BrowserContainerConfig,
    build_browser_docker_run_command,
    load_browser_container_config,
    remove_container_best_effort,
    resolve_container_novnc_endpoint,
    safe_docker_env,
    validate_docker_runtime_policy,
    verify_docker_image,
    verify_internal_docker_network,
)
from core.agent.sandbox.protocol import SandboxUnavailableError
from core.runtime_context import (
    mark_untrusted_web_tainted,
    runtime_auth_scope,
    runtime_capability_cancelled,
    runtime_user_id,
)
from .egress_proxy import BrowserEgressProxy
from .live_registry import BrowserLiveRegistry, LiveBrowserSession, browser_live_registry
from .policy import (
    BrowserAccessError,
    BrowserPolicy,
    validate_browser_url,
    wrap_untrusted_browser_content,
)
from .quarantine import QuarantineStore

logger = logging.getLogger("tim.agent.browser.session")

MAX_BROWSER_IPC_BYTES = 16 * 1024 * 1024
DEFAULT_BROWSER_IDLE_TTL_SECONDS = 600
DEFAULT_BROWSER_MAX_ACTIVE_SESSIONS = 8
_EOF = object()


def _resolve_max_active_sessions() -> int:
    raw = os.environ.get("NOVA_STUDIO_BROWSER_MAX_ACTIVE_SESSIONS", "").strip()
    try:
        val = int(raw) if raw else DEFAULT_BROWSER_MAX_ACTIVE_SESSIONS
    except ValueError:
        val = DEFAULT_BROWSER_MAX_ACTIVE_SESSIONS
    return max(1, min(64, val))


def _resolve_idle_ttl_seconds() -> int:
    raw = os.environ.get("NOVA_STUDIO_BROWSER_IDLE_TTL_SECONDS", "").strip()
    try:
        val = int(raw) if raw else DEFAULT_BROWSER_IDLE_TTL_SECONDS
    except ValueError:
        val = DEFAULT_BROWSER_IDLE_TTL_SECONDS
    return max(60, min(1800, val))


def _read_exact(stream: Any, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            raise EOFError("browser container stdout closed")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


class _DockerBrowserRpcClient:
    def __init__(self, config: BrowserContainerConfig, proxy_url: str, policy: BrowserPolicy) -> None:
        self.config = config
        self.proxy_url = proxy_url
        self.policy = policy
        self._env = safe_docker_env()
        self._docker_bin: str | None = None
        self._container_name: str | None = None
        self._process: subprocess.Popen[bytes] | None = None
        self._inbox: queue.Queue[Any] = queue.Queue()
        self._lock = threading.Lock()

    def is_alive(self) -> bool:
        proc = self._process
        return proc is not None and proc.poll() is None

    def boot_container(self) -> None:
        validate_docker_runtime_policy(
            self.config.docker_runtime,
            allow_runc_in_production=self.config.allow_runc_in_production,
            docker_network=self.config.docker_network,
            allow_bridge_in_production=self.config.allow_bridge_in_production,
            label="浏览器沙箱",
        )
        docker_bin = shutil.which("docker")
        if not docker_bin:
            raise SandboxUnavailableError("未安装 Docker 客户端，无法启动隔离浏览器沙箱")
        verify_docker_image(
            docker_bin,
            self.config.image,
            self._env,
            dockerfile_hint="Dockerfile.browser",
        )
        if self.config.require_internal_network:
            if not self.config.docker_network:
                raise SandboxUnavailableError(
                    "已启用 NOVA_STUDIO_BROWSER_REQUIRE_INTERNAL_NETWORK，但未配置 NOVA_STUDIO_BROWSER_DOCKER_NETWORK。"
                )
            if not verify_internal_docker_network(docker_bin, self.config.docker_network, self._env):
                raise SandboxUnavailableError(
                    f"Docker 网络 '{self.config.docker_network}' 不是 --internal 隔离网络，已拒绝启动浏览器沙箱。"
                )
        container_name = f"nova-studio-browser-{uuid.uuid4().hex[:12]}"
        use_host_gateway = (
            not self.config.external_proxy_url
            and self.config.proxy_advertised_host == "host.docker.internal"
        )
        extra_hosts = (f"{self.config.proxy_advertised_host}:host-gateway",) if use_host_gateway else ()
        cmd = build_browser_docker_run_command(
            docker_bin,
            self.config,
            container_name,
            proxy_url=self.proxy_url,
            extra_hosts=extra_hosts,
            publish_novnc_port=bool(self.config.enable_live_desktop),
        )
        try:
            proc = subprocess.Popen(
                cmd,
                env=self._env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except OSError as exc:
            raise SandboxUnavailableError(f"启动浏览器沙箱容器失败: {exc}") from exc

        self._docker_bin = docker_bin
        self._container_name = container_name
        self._process = proc
        self._inbox = queue.Queue()

        def _reader() -> None:
            stdout = proc.stdout
            try:
                if stdout is None:
                    self._inbox.put(EOFError("browser stdout missing"))
                    return
                while True:
                    header = _read_exact(stdout, 4)
                    size = struct.unpack("!I", header)[0]
                    if size > MAX_BROWSER_IPC_BYTES:
                        self._inbox.put(RuntimeError("浏览器 IPC 消息超出上限"))
                        return
                    payload = _read_exact(stdout, size)
                    self._inbox.put(decode_message(payload, MAX_BROWSER_IPC_BYTES))
            except EOFError:
                self._inbox.put(_EOF)
            except Exception as exc:
                self._inbox.put(exc)

        threading.Thread(target=_reader, daemon=True, name=f"BrowserReader-{container_name[-8:]}").start()
        ready = self._recv(timeout=25.0)
        if not ready or ready.get("kind") != "ready":
            raise BrowserAccessError("浏览器沙箱启动超时或未返回 ready")

    def resolve_novnc_endpoint(self) -> tuple[str, int] | None:
        if not self._docker_bin or not self._container_name:
            return None
        return resolve_container_novnc_endpoint(self._docker_bin, self._container_name, self._env)

    def initialize_session(
        self,
        policy: BrowserPolicy,
        proxy_url: str,
        *,
        live_desktop: bool = False,
        vnc_password: str = "",
    ) -> dict[str, Any]:
        self.policy = policy
        self.proxy_url = proxy_url
        init_res = self.call(
            "init",
            {
                "policy": policy.model_dump(mode="json"),
                "proxy_url": proxy_url,
                "live_desktop": bool(live_desktop),
                "vnc_password": str(vnc_password or ""),
            },
            timeout=30.0,
        )
        if not init_res.get("ok"):
            raise BrowserAccessError(init_res.get("error") or "浏览器沙箱初始化失败")
        return dict(init_res.get("data") or {})

    def start(self, *, live_desktop: bool = False, vnc_password: str = "") -> dict[str, Any]:
        self.boot_container()
        return self.initialize_session(
            self.policy,
            self.proxy_url,
            live_desktop=live_desktop,
            vnc_password=vnc_password,
        )

    def _recv(self, timeout: float = 30.0) -> dict[str, Any]:
        item = self._inbox.get(timeout=max(0.1, float(timeout)))
        if item is _EOF:
            raise EOFError("浏览器沙箱已退出")
        if isinstance(item, BaseException):
            raise item
        return item

    def call(self, kind: str, payload: dict[str, Any] | None = None, *, timeout: float = 30.0) -> dict[str, Any]:
        with self._lock:
            proc = self._process
            if proc is None or proc.stdin is None:
                raise EOFError("浏览器沙箱未运行")
            msg = {"kind": kind, **(payload or {})}
            raw = encode_message(msg, MAX_BROWSER_IPC_BYTES)
            proc.stdin.write(struct.pack("!I", len(raw)) + raw)
            proc.stdin.flush()
            return self._recv(timeout=timeout)

    def close(self, *, force: bool = False) -> None:
        proc = self._process
        container = self._container_name
        docker_bin = self._docker_bin
        self._process = None
        self._container_name = None
        if proc is not None:
            if not force:
                with suppress(Exception):
                    if proc.stdin is not None:
                        raw = encode_message({"kind": "close"}, MAX_BROWSER_IPC_BYTES)
                        proc.stdin.write(struct.pack("!I", len(raw)) + raw)
                        proc.stdin.flush()
            with suppress(Exception):
                if proc.stdin is not None:
                    proc.stdin.close()
            if proc.poll() is None:
                with suppress(Exception):
                    proc.kill()
                with suppress(Exception):
                    proc.wait(timeout=1.5 if not force else 0.5)
            for stream in (proc.stdout, proc.stderr):
                with suppress(Exception):
                    if stream is not None:
                        stream.close()
        if docker_bin and container:
            if force:
                t = threading.Thread(
                    target=remove_container_best_effort,
                    args=(docker_bin, container, self._env),
                    daemon=True,
                    name=f"BrowserRm-{container[-8:]}",
                )
                t.start()
                t.join(timeout=0.5)
            else:
                remove_container_best_effort(docker_bin, container, self._env)


class BrowserWarmPool:
    """Thread-safe pool of pre-booted browser containers paused at JSON-RPC ``ready`` state."""

    def __init__(
        self,
        config: BrowserContainerConfig,
        *,
        client_factory: Callable[[BrowserContainerConfig, str, BrowserPolicy], _DockerBrowserRpcClient] | None = None,
    ) -> None:
        self.config = config
        self._client_factory = client_factory or _DockerBrowserRpcClient
        self._lock = threading.Lock()
        self._pool: deque[tuple[Any, float]] = deque()
        self._warming = 0
        self._closed = False

    def _prune_locked(self) -> list[Any]:
        now = time.monotonic()
        stale: list[Any] = []
        kept: deque[tuple[Any, float]] = deque()
        while self._pool:
            client, created_at = self._pool.popleft()
            expired = (now - created_at) > self.config.warm_pool_ttl_seconds
            alive = False
            with suppress(Exception):
                alive = bool(client.is_alive())
            if expired or not alive:
                stale.append(client)
            else:
                kept.append((client, created_at))
        self._pool = kept
        return stale

    def _close_clients(self, clients: list[Any]) -> None:
        for client in clients:
            with suppress(Exception):
                client.close()

    def _spawn_one(self) -> None:
        client: Any | None = None
        try:
            proxy_hint = self.config.external_proxy_url or ""
            client = self._client_factory(self.config, proxy_hint, BrowserPolicy())
            client.boot_container()
            with self._lock:
                if self._closed or len(self._pool) >= self.config.warm_pool_size:
                    discard = client
                    client = None
                else:
                    self._pool.append((client, time.monotonic()))
                    discard = None
            if discard is not None:
                with suppress(Exception):
                    discard.close()
        except Exception as exc:
            logger.warning("Browser warm pool spawn failed: %s", exc)
            if client is not None:
                with suppress(Exception):
                    client.close()
        finally:
            with self._lock:
                self._warming = max(0, self._warming - 1)

    def warm_up(self) -> None:
        if self.config.warm_pool_size <= 0:
            return
        with self._lock:
            if self._closed:
                return
            stale = self._prune_locked()
            deficit = max(0, self.config.warm_pool_size - len(self._pool) - self._warming)
            self._warming += deficit
        self._close_clients(stale)
        for idx in range(deficit):
            threading.Thread(
                target=self._spawn_one,
                daemon=True,
                name=f"BrowserWarmPool-{idx}",
            ).start()

    def acquire(self) -> Any | None:
        if self.config.warm_pool_size <= 0:
            return None
        chosen: Any | None = None
        with self._lock:
            if self._closed:
                return None
            stale = self._prune_locked()
            if self._pool:
                chosen, _ = self._pool.popleft()
        self._close_clients(stale)
        self.warm_up()
        return chosen

    def stats(self) -> dict[str, int]:
        with self._lock:
            stale = self._prune_locked()
            ready = len(self._pool)
        self._close_clients(stale)
        return {
            "configured_size": int(self.config.warm_pool_size),
            "ready": ready,
            "ttl_seconds": int(self.config.warm_pool_ttl_seconds),
        }

    def close(self) -> None:
        with self._lock:
            self._closed = True
            items = [client for client, _ in self._pool]
            self._pool.clear()
        self._close_clients(items)


_WARM_POOL_LOCK = threading.Lock()
_WARM_POOL_SINGLETON: BrowserWarmPool | None = None


def get_browser_warm_pool(config: BrowserContainerConfig | None = None) -> BrowserWarmPool | None:
    """Return the singleton BrowserWarmPool when warm_pool_size > 0, else None."""
    cfg = config or load_browser_container_config()
    if cfg.warm_pool_size <= 0:
        return None
    global _WARM_POOL_SINGLETON
    with _WARM_POOL_LOCK:
        if _WARM_POOL_SINGLETON is None or _WARM_POOL_SINGLETON.config != cfg:
            old = _WARM_POOL_SINGLETON
            _WARM_POOL_SINGLETON = BrowserWarmPool(cfg)
            if old is not None:
                old.close()
        return _WARM_POOL_SINGLETON


def close_browser_warm_pool() -> None:
    global _WARM_POOL_SINGLETON
    with _WARM_POOL_LOCK:
        pool = _WARM_POOL_SINGLETON
        _WARM_POOL_SINGLETON = None
    if pool is not None:
        pool.close()


atexit.register(close_browser_warm_pool)


class BrowserSessionManager:
    """Manage one isolated browser run lifecycle (TTL, page quota, proxy, quarantine, artifacts)."""

    def __init__(
        self,
        policy: BrowserPolicy,
        *,
        quarantine_dir: str,
        container_config: BrowserContainerConfig | None = None,
        generated_files: Any | None = None,
        rpc_client: Any | None = None,
        warm_pool: BrowserWarmPool | None = None,
        scanner: Callable[[bytes, str], dict[str, Any]] | None = None,
        audit_sink: Callable[[list[dict[str, Any]]], None] | None = None,
        allow_proxy_fake_ip: bool = False,
        bot_id: str = "",
        run_id: str = "",
        owner_subject: str = "",
        issuer: str = "",
        tenant_id: str = "",
        persist_across_turns: bool = False,
        idle_ttl_seconds: float | None = None,
        live_registry: BrowserLiveRegistry | None = None,
        session_pool: PersistentBrowserSessionPool | None = None,
        session_id: str | None = None,
    ) -> None:
        self.policy = policy
        self.container_config = container_config or load_browser_container_config()
        self.generated_files = generated_files
        self.allow_proxy_fake_ip = bool(allow_proxy_fake_ip)
        scope = runtime_auth_scope.get()
        self.bot_id = str(bot_id or "")
        self.run_id = str(run_id or "")
        self.owner_subject = str(owner_subject or runtime_user_id.get() or scope.subject or "local")
        self.issuer = str(issuer if issuer else scope.issuer)
        self.tenant_id = str(tenant_id if tenant_id else scope.tenant_id)
        self.session_id = str(session_id or "").strip() or f"bsess_{uuid.uuid4().hex[:16]}"
        self._live_registry = live_registry if live_registry is not None else browser_live_registry
        self._session_pool = session_pool if session_pool is not None else persistent_browser_sessions
        self._vnc_password = secrets.token_urlsafe(6)[:8]
        self.live_desktop_ready = False
        self.persist_across_turns = bool(persist_across_turns)
        self.idle_ttl_seconds = float(
            idle_ttl_seconds if idle_ttl_seconds is not None else _resolve_idle_ttl_seconds()
        )
        self._last_used_at: float = time.monotonic()
        self._audit_sink = audit_sink
        self._audit_flushed_count = 0
        self._warm_pool = warm_pool
        self.quarantine = QuarantineStore(
            quarantine_dir,
            max_bytes=policy.max_download_bytes,
            scanner=scanner,
        )
        self._proxy: BrowserEgressProxy | None = None
        self._rpc: Any | None = rpc_client
        self._owns_rpc = rpc_client is None
        self._started_at: float | None = None
        self._pages_opened = 0
        self._closed = False
        self._waiting_for_help = False
        self._help_wait_started_at: float | None = None
        self._lock = threading.RLock()

    def touch(self) -> None:
        with self._lock:
            self._last_used_at = time.monotonic()

    def set_waiting_for_help(self, waiting: bool) -> None:
        with self._lock:
            now = time.monotonic()
            if waiting:
                if not self._waiting_for_help:
                    self._help_wait_started_at = now
                self._waiting_for_help = True
            else:
                if self._waiting_for_help and self._help_wait_started_at is not None and self._started_at is not None:
                    self._started_at += max(0.0, now - self._help_wait_started_at)
                self._help_wait_started_at = None
                self._waiting_for_help = False
            self._last_used_at = now

    def release_takeover_if_active(self) -> None:
        if not self.live_desktop_ready:
            return
        with suppress(Exception):
            self._live_registry.set_takeover(
                self.session_id,
                False,
                bot_id=self.bot_id,
                owner_subject=self.owner_subject,
                issuer=self.issuer,
                tenant_id=self.tenant_id,
            )

    def is_expired(self) -> bool:
        with self._lock:
            if self._closed:
                return True
            if self._waiting_for_help:
                return False
            if self._started_at is None:
                return False
            if self.persist_across_turns:
                return (time.monotonic() - self._last_used_at) > self.idle_ttl_seconds
            return (time.monotonic() - self._started_at) > self.policy.max_session_seconds

    def _flush_audit_delta(self) -> None:
        proxy = self._proxy
        sink = self._audit_sink
        if proxy is None or not callable(sink):
            return
        with suppress(Exception):
            entries = proxy.snapshot_audit_log()
            if len(entries) > self._audit_flushed_count:
                delta = entries[self._audit_flushed_count :]
                self._audit_flushed_count = len(entries)
                sink(delta)

    def consume_audit_delta(self) -> list[dict[str, Any]]:
        """Return and mark-consumed egress audit entries since the previous drain."""
        proxy = self._proxy
        if proxy is None:
            return []
        with self._lock:
            entries = proxy.snapshot_audit_log()
            if len(entries) <= self._audit_flushed_count:
                return []
            delta = entries[self._audit_flushed_count :]
            self._audit_flushed_count = len(entries)
            return list(delta)

    def detach_turn(self) -> None:
        """Release turn-scoped file references, flush audit entries, and reset per-turn page quota."""
        self._flush_audit_delta()
        with self._lock:
            self.generated_files = None
            self._pages_opened = 0

    def _check_ttl(self) -> None:
        if self._closed:
            raise BrowserAccessError("浏览器会话已关闭")
        if self._waiting_for_help or self._started_at is None:
            return
        if self.persist_across_turns:
            if (time.monotonic() - self._last_used_at) > self.idle_ttl_seconds:
                self.close()
                raise BrowserAccessError(
                    f"浏览器会话空闲超过 {int(self.idle_ttl_seconds)}s，已自动销毁回收"
                )
        elif (time.monotonic() - self._started_at) > self.policy.max_session_seconds:
            self.close()
            raise BrowserAccessError(f"浏览器会话已超过最大存活时长（{self.policy.max_session_seconds}s），已自动销毁")

    def _ensure_started(self) -> Any:
        with self._lock:
            self._check_ttl()
            if self._started_at is None:
                self._started_at = time.monotonic()
            if self._rpc is not None:
                return self._rpc
            external_proxy = (self.container_config.external_proxy_url or "").strip()
            proxy: BrowserEgressProxy | None = None
            if external_proxy:
                advertised_url = external_proxy
            else:
                proxy = BrowserEgressProxy(
                    self.policy,
                    bind_host=self.container_config.proxy_bind_host,
                    port=0,
                    allow_proxy_fake_ip=self.allow_proxy_fake_ip,
                )
                proxy.start()
                self._proxy = proxy
                advertised_url = f"http://{self.container_config.proxy_advertised_host}:{proxy.bound_port}"

            rpc: Any | None = None
            init_data: dict[str, Any] = {}
            pool = self._warm_pool
            if pool is None and self.container_config.warm_pool_size > 0:
                pool = get_browser_warm_pool(self.container_config)
            if pool is not None:
                candidate = pool.acquire()
                if candidate is not None:
                    try:
                        init_data = candidate.initialize_session(
                            self.policy,
                            advertised_url,
                            live_desktop=self.container_config.enable_live_desktop,
                            vnc_password=self._vnc_password,
                        ) or {}
                        if self._closed:
                            with suppress(Exception):
                                candidate.close()
                            if proxy is not None:
                                with suppress(Exception):
                                    proxy.stop()
                                self._proxy = None
                            raise BrowserAccessError("浏览器会话已关闭")
                        rpc = candidate
                    except BrowserAccessError:
                        raise
                    except Exception as exc:
                        logger.warning("Warm browser container init failed, falling back to fresh spawn: %s", exc)
                        with suppress(Exception):
                            candidate.close()

            if rpc is None:
                rpc = _DockerBrowserRpcClient(self.container_config, advertised_url, self.policy)
                try:
                    init_data = rpc.start(
                        live_desktop=self.container_config.enable_live_desktop,
                        vnc_password=self._vnc_password,
                    ) or {}
                except BaseException:
                    rpc.close()
                    if proxy is not None:
                        proxy.stop()
                        self._proxy = None
                    raise
            if self._closed:
                with suppress(Exception):
                    rpc.close(force=True)
                if proxy is not None:
                    with suppress(Exception):
                        proxy.stop()
                    self._proxy = None
                raise BrowserAccessError("浏览器会话已关闭")
            self._rpc = rpc
            if init_data.get("live_desktop_ready") and hasattr(rpc, "resolve_novnc_endpoint"):
                endpoint = rpc.resolve_novnc_endpoint()
                if endpoint is not None:
                    host, port = endpoint
                    self._live_registry.register(
                        LiveBrowserSession(
                            session_id=self.session_id,
                            bot_id=self.bot_id,
                            run_id=self.run_id,
                            owner_subject=self.owner_subject,
                            issuer=self.issuer,
                            tenant_id=self.tenant_id,
                            upstream_host=host,
                            upstream_port=port,
                            vnc_password=self._vnc_password,
                        )
                    )
                    self.live_desktop_ready = True
            return rpc

    def _call(self, kind: str, payload: dict[str, Any] | None = None, *, timeout: float = 30.0) -> dict[str, Any]:
        self.touch()
        stop_fn = runtime_capability_cancelled.get()
        if kind in {"open", "snapshot", "click", "type", "press", "scroll", "hover", "select", "navigate_history", "tabs", "download"} and self.live_desktop_ready:
            self._live_registry.wait_if_taken_over(
                self.session_id,
                stop_checker=stop_fn if callable(stop_fn) else None,
            )
            self.touch()
            if self._closed or (callable(stop_fn) and stop_fn()):
                raise BrowserAccessError("任务已取消或浏览器已关闭，已中止操作")
        rpc = self._ensure_started()
        res = rpc.call(kind, payload or {}, timeout=timeout)
        self.touch()
        if not res.get("ok"):
            raise BrowserAccessError(str(res.get("error") or f"浏览器操作 '{kind}' 失败"))
        return dict(res.get("data") or {})

    def _live_meta(self, url: str = "", title: str = "") -> dict[str, str]:
        if not self.live_desktop_ready:
            return {}
        if url or title:
            self._live_registry.update_page(self.session_id, url=url, title=title)
        return {"live_session_id": self.session_id}

    def start_live_desktop(self, *, initial_url: str = "") -> dict[str, Any]:
        """Boot the isolated browser container immediately for standalone interactive viewing/takeover."""
        self._ensure_started()
        if not self.live_desktop_ready:
            raise BrowserAccessError(
                "当前浏览器沙箱处于轻量无头模式或可视桌面未就绪，请在「系统配置 → 沙箱环境」启用完整可视桌面"
            )
        self.touch()
        target = str(initial_url or "").strip()
        if target:
            return self.open_url(target)
        return {
            "url": "",
            "title": "",
            **self._live_meta(),
        }

    def open_url(self, url: str) -> dict[str, Any]:
        normalized, host, _port = validate_browser_url(url, self.policy, is_navigation=True)
        with self._lock:
            if self._pages_opened >= self.policy.max_pages_per_session:
                raise BrowserAccessError(f"已达单会话最大打开页面数上限（{self.policy.max_pages_per_session}）")
            self._pages_opened += 1
        before_len = len(self.audit_log())
        try:
            data = self._call("open", {"url": normalized})
        except BrowserAccessError as exc:
            blocked_reason = ""
            entries = self.audit_log()
            recent_entries = entries[before_len:] if len(entries) >= before_len else entries
            for scope_entries in (recent_entries, entries):
                if blocked_reason:
                    break
                for item in reversed(scope_entries):
                    if item.get("allowed") is False and str(item.get("host") or "").lower() == host.lower():
                        blocked_reason = str(item.get("reason") or "").strip()
                        if blocked_reason:
                            break
                if not blocked_reason:
                    for item in reversed(scope_entries):
                        if item.get("allowed") is False:
                            blocked_reason = str(item.get("reason") or "").strip()
                            if blocked_reason:
                                break
            if blocked_reason and blocked_reason not in str(exc):
                raise BrowserAccessError(f"{exc}（出口代理拦截原因：{blocked_reason}）") from exc
            raise
        final_url = str(data.get("url") or normalized)
        validate_browser_url(final_url, self.policy, is_navigation=True)
        mark_untrusted_web_tainted()
        title = str(data.get("title") or "")
        return {
            "url": final_url,
            "title": title,
            "status": int(data.get("status") or 0),
            **self._live_meta(final_url, title),
        }

    def snapshot(self, *, max_chars: int = 12000) -> dict[str, Any]:
        data = self._call("snapshot", {"max_chars": max(500, min(int(max_chars or 12000), 40000))})
        url = str(data.get("url") or "")
        title = str(data.get("title") or "")
        raw_content = str(data.get("content") or "")
        mark_untrusted_web_tainted()
        return {
            "url": url,
            "title": title,
            "content": wrap_untrusted_browser_content(url, title, raw_content),
            "refs_count": len(data.get("refs") or []),
            **self._live_meta(url, title),
        }

    def inspect_element(self, ref: str) -> dict[str, Any]:
        return self._call("inspect_element", {"ref": str(ref or "").strip()})

    def screenshot(
        self,
        *,
        full_page: bool = False,
        highlight_ref: str | None = None,
        internal_preview: bool = False,
    ) -> dict[str, Any]:
        data = self._call(
            "screenshot",
            {"full_page": bool(full_page), "highlight_ref": highlight_ref},
        )
        raw_b64 = str(data.get("content_b64") or "")
        png_bytes = base64.b64decode(raw_b64) if raw_b64 else b""
        filename = f"browser_shot_{uuid.uuid4().hex[:8]}.png"
        saved_meta: dict[str, Any] = {}
        if png_bytes and self.generated_files is not None:
            if internal_preview and callable(getattr(type(self.generated_files), "save_internal_preview", None)):
                saved_meta = dict(self.generated_files.save_internal_preview(filename, png_bytes) or {})
            elif hasattr(self.generated_files, "save_file"):
                saved_meta = dict(self.generated_files.save_file(filename, png_bytes, publish=True) or {})
        url = str(data.get("url") or "")
        title = str(data.get("title") or "")
        return {
            "url": url,
            "title": title,
            "filename": str(saved_meta.get("name") or saved_meta.get("filename") or filename),
            "saved_name": str(saved_meta.get("saved_name") or ""),
            "size": len(png_bytes),
            "artifact": saved_meta or None,
            **self._live_meta(url, title),
        }

    def click(self, ref: str) -> dict[str, Any]:
        data = self._call("click", {"ref": str(ref or "").strip()})
        mark_untrusted_web_tainted()
        return {**data, **self._live_meta(str(data.get("url") or ""), str(data.get("title") or ""))}

    def type_text(self, ref: str, text: str, *, submit: bool = False) -> dict[str, Any]:
        data = self._call(
            "type",
            {"ref": str(ref or "").strip(), "text": str(text or ""), "submit": bool(submit)},
        )
        mark_untrusted_web_tainted()
        return {**data, **self._live_meta(str(data.get("url") or ""), str(data.get("title") or ""))}

    def press_key(self, key: str, *, ref: str | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"key": str(key or "").strip()}
        if ref and str(ref).strip():
            params["ref"] = str(ref).strip()
        data = self._call("press", params)
        mark_untrusted_web_tainted()
        return {**data, **self._live_meta(str(data.get("url") or ""), str(data.get("title") or ""))}

    def scroll(
        self,
        *,
        direction: str = "down",
        amount: int = 600,
        ref: str | None = None,
    ) -> dict[str, Any]:
        dir_norm = str(direction or "down").strip().lower()
        if dir_norm not in {"down", "up", "left", "right", "top", "bottom"}:
            dir_norm = "down"
        clamped = max(50, min(5000, int(amount if amount is not None else 600)))
        params: dict[str, Any] = {"direction": dir_norm, "amount": clamped}
        if ref and str(ref).strip():
            params["ref"] = str(ref).strip()
        data = self._call("scroll", params)
        mark_untrusted_web_tainted()
        return {**data, **self._live_meta(str(data.get("url") or ""), str(data.get("title") or ""))}

    def hover(self, ref: str) -> dict[str, Any]:
        clean_ref = str(ref or "").strip()
        if not clean_ref:
            raise BrowserAccessError("元素引用 ID 不能为空")
        data = self._call("hover", {"ref": clean_ref})
        mark_untrusted_web_tainted()
        return {**data, **self._live_meta(str(data.get("url") or ""), str(data.get("title") or ""))}

    def select_option(self, ref: str, values: list[str] | str) -> dict[str, Any]:
        clean_ref = str(ref or "").strip()
        if not clean_ref:
            raise BrowserAccessError("元素引用 ID 不能为空")
        norm_values = [values] if isinstance(values, str) else [str(v) for v in (values or ())]
        if not norm_values:
            raise BrowserAccessError("请至少提供一个下拉选项值或标签")
        data = self._call("select", {"ref": clean_ref, "values": norm_values})
        mark_untrusted_web_tainted()
        return {**data, **self._live_meta(str(data.get("url") or ""), str(data.get("title") or ""))}

    def navigate_history(self, action: str) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        if act not in {"back", "forward", "reload"}:
            raise BrowserAccessError(f"不支持的导航动作: {act}（仅允许 back / forward / reload）")
        data = self._call("navigate_history", {"action": act})
        final_url = str(data.get("url") or "")
        if final_url and not final_url.startswith("about:"):
            validate_browser_url(final_url, self.policy, is_navigation=True)
        mark_untrusted_web_tainted()
        return {**data, **self._live_meta(final_url, str(data.get("title") or ""))}

    def manage_tabs(
        self,
        action: str,
        *,
        scope: str = "all",
        tab_id: int | None = None,
        url: str = "",
        reason: str = "",
    ) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        if act in {"borrow", "return"}:
            raise BrowserAccessError("云端隔离浏览器沙箱仅管理自身标签页，不支持借用或归还本机浏览器标签页")
        params: dict[str, Any] = {"action": act, "scope": "task"}
        if tab_id is not None:
            params["tab_id"] = int(tab_id)
        if act == "create":
            clean_url = str(url or "").strip()
            if clean_url:
                normalized, _host, _port = validate_browser_url(clean_url, self.policy, is_navigation=True)
                with self._lock:
                    if self._pages_opened >= self.policy.max_pages_per_session:
                        raise BrowserAccessError(f"已达单会话最大打开页面数上限（{self.policy.max_pages_per_session}）")
                    self._pages_opened += 1
                params["url"] = normalized
        data = self._call("tabs", params)
        if reason:
            del reason
        if act in {"list", "create", "select"}:
            mark_untrusted_web_tainted()
        return {**data, **self._live_meta(str(data.get("url") or ""), str(data.get("title") or ""))}

    def download(self, ref: str) -> dict[str, Any]:
        data = self._call(
            "download",
            {"ref": str(ref or "").strip(), "max_bytes": self.policy.max_download_bytes},
        )
        raw_b64 = str(data.get("content_b64") or "")
        file_bytes = base64.b64decode(raw_b64) if raw_b64 else b""
        return self.quarantine.stage_download(
            str(data.get("filename") or "download.bin"),
            file_bytes,
            source_url=str(data.get("source_url") or ""),
        )

    def get_console_logs(self, *, level: str = "all", limit: int = 50, clear: bool = False) -> dict[str, Any]:
        data = self._call(
            "console_logs",
            {
                "level": str(level or "all").strip().lower(),
                "limit": max(1, min(200, int(limit or 50))),
                "clear": bool(clear),
            },
        )
        mark_untrusted_web_tainted()
        return {**data, **self._live_meta(str(data.get("url") or ""), str(data.get("title") or ""))}

    def get_network_logs(
        self,
        *,
        status: str = "all",
        url_contains: str = "",
        resource_type: str = "",
        limit: int = 50,
        clear: bool = False,
    ) -> dict[str, Any]:
        data = self._call(
            "network_logs",
            {
                "status": str(status or "all").strip().lower(),
                "url_contains": str(url_contains or "").strip(),
                "resource_type": str(resource_type or "").strip(),
                "limit": max(1, min(200, int(limit or 50))),
                "clear": bool(clear),
            },
        )
        mark_untrusted_web_tainted()
        return {**data, **self._live_meta(str(data.get("url") or ""), str(data.get("title") or ""))}

    def audit_log(self) -> list[dict[str, Any]]:
        if self._proxy is None:
            return []
        return self._proxy.snapshot_audit_log()

    def is_alive(self) -> bool:
        if self._closed:
            return False
        rpc = self._rpc
        if rpc is not None and hasattr(rpc, "is_alive"):
            with suppress(Exception):
                return bool(rpc.is_alive())
            return False
        return True

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.live_desktop_ready = False
        # Unregister immediately so waiters wake up and UI stops showing this session,
        # without ever blocking on self._lock held by a hung _ensure_started/_call.
        self._live_registry.unregister(self.session_id)
        self._session_pool.remove_instance(self)
        acquired = self._lock.acquire(blocking=False)
        try:
            rpc = self._rpc
            self._rpc = None
            proxy = self._proxy
            self._proxy = None
        finally:
            if acquired:
                self._lock.release()
        if proxy is not None and callable(self._audit_sink):
            with suppress(Exception):
                entries = proxy.snapshot_audit_log()
                if len(entries) > self._audit_flushed_count:
                    self._audit_sink(entries[self._audit_flushed_count :])
                    self._audit_flushed_count = len(entries)
        if rpc is not None and self._owns_rpc:
            with suppress(Exception):
                try:
                    rpc.close(force=True)
                except TypeError:
                    rpc.close()
        if proxy is not None:
            t = threading.Thread(
                target=proxy.stop,
                daemon=True,
                name=f"BrowserProxyStop-{self.session_id[-8:]}",
            )
            t.start()
            t.join(timeout=0.5)


class PersistentBrowserSessionPool:
    """Keep per-(issuer, tenant, user, bot) browser containers warm across turns with idle TTL reaping."""

    def __init__(self, *, live_registry: BrowserLiveRegistry | None = None) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[tuple[str, str, str, str], BrowserSessionManager] = {}
        self._reaper_started = False
        self._live_registry = live_registry if live_registry is not None else browser_live_registry

    def _ensure_reaper(self) -> None:
        if self._reaper_started:
            return
        self._reaper_started = True

        def _loop() -> None:
            while True:
                time.sleep(15.0)
                with suppress(Exception):
                    self.reap_idle()

        threading.Thread(target=_loop, daemon=True, name="BrowserIdleReaper").start()

    @staticmethod
    def _compatible(
        existing: BrowserSessionManager,
        policy: BrowserPolicy,
        container_config: BrowserContainerConfig,
    ) -> bool:
        return (
            existing.policy == policy
            and existing.container_config.enable_live_desktop == container_config.enable_live_desktop
            and existing.container_config.docker_network == container_config.docker_network
            and existing.container_config.external_proxy_url == container_config.external_proxy_url
        )

    def acquire_or_create(
        self,
        key: tuple[str, str, str, str],
        *,
        policy: BrowserPolicy,
        container_config: BrowserContainerConfig,
        factory: Callable[[], BrowserSessionManager],
        idle_ttl_seconds: float | None = None,
    ) -> BrowserSessionManager:
        stale_list: list[BrowserSessionManager] = []
        max_active = _resolve_max_active_sessions()
        with self._lock:
            self._ensure_reaper()
            for k, sess in list(self._sessions.items()):
                if sess.is_expired():
                    stale_list.append(self._sessions.pop(k))
            existing = self._sessions.get(key)
            if existing is not None:
                if not existing.is_expired() and self._compatible(existing, policy, container_config):
                    if idle_ttl_seconds is not None:
                        existing.idle_ttl_seconds = float(idle_ttl_seconds)
                    existing.touch()
                    for item in stale_list:
                        with suppress(Exception):
                            item.close()
                    return existing
                stale_list.append(self._sessions.pop(key))
            if len(self._sessions) >= max_active:
                candidates = []
                for k, sess in self._sessions.items():
                    live = self._live_registry.get(sess.session_id)
                    if live is None or not live.takeover_active:
                        candidates.append((sess._last_used_at, k))
                if not candidates:
                    for item in stale_list:
                        with suppress(Exception):
                            item.close()
                    raise BrowserAccessError(f"已达并发浏览器容器上限（{max_active}），请先关闭闲置会话")
                candidates.sort(key=lambda item: item[0])
                overflow = len(self._sessions) - max_active + 1
                for _, evict_key in candidates[:overflow]:
                    evicted = self._sessions.pop(evict_key, None)
                    if evicted is not None:
                        stale_list.append(evicted)
        for item in stale_list:
            with suppress(Exception):
                item.close()
        fresh = factory()
        fresh.persist_across_turns = True
        if idle_ttl_seconds is not None:
            fresh.idle_ttl_seconds = float(idle_ttl_seconds)
        fresh.touch()
        to_close: BrowserSessionManager | None = None
        with self._lock:
            prev = self._sessions.get(key)
            if prev is not None and prev is not fresh:
                to_close = prev
            self._sessions[key] = fresh
        if to_close is not None:
            with suppress(Exception):
                to_close.close()
        return fresh

    def remove_instance(self, instance: BrowserSessionManager) -> None:
        with self._lock:
            for k, v in list(self._sessions.items()):
                if v is instance:
                    self._sessions.pop(k, None)

    def is_session_alive(self, session_id: str) -> bool | None:
        dead: BrowserSessionManager | None = None
        with self._lock:
            for k, sess in list(self._sessions.items()):
                if sess.session_id == session_id:
                    if sess.is_alive():
                        return True
                    dead = self._sessions.pop(k, None)
                    break
        if dead is not None:
            with suppress(Exception):
                dead.close()
            return False
        return None

    def touch_by_session_id(self, session_id: str) -> None:
        with self._lock:
            for sess in self._sessions.values():
                if sess.session_id == session_id:
                    sess.touch()
                    return

    def get_by_session_id(
        self,
        session_id: str,
        *,
        bot_id: str,
        owner_subject: str,
        issuer: str,
        tenant_id: str,
    ) -> BrowserSessionManager | None:
        with self._lock:
            for sess in self._sessions.values():
                if (
                    sess.session_id == session_id
                    and sess.bot_id == bot_id
                    and sess.owner_subject == owner_subject
                    and sess.issuer == issuer
                    and sess.tenant_id == tenant_id
                ):
                    return sess
        return None

    def restart_by_session_id(
        self,
        session_id: str,
        *,
        bot_id: str,
        owner_subject: str,
        issuer: str,
        tenant_id: str,
    ) -> dict[str, Any] | None:
        target: BrowserSessionManager | None = None
        with self._lock:
            for sess in self._sessions.values():
                if (
                    sess.session_id == session_id
                    and sess.bot_id == bot_id
                    and sess.owner_subject == owner_subject
                    and sess.issuer == issuer
                    and sess.tenant_id == tenant_id
                ):
                    target = sess
                    break
        if target is None:
            return None
        target.touch()
        return target._call("restart_browser", timeout=15.0)

    def close_by_session_id(
        self,
        session_id: str,
        *,
        bot_id: str,
        owner_subject: str,
        issuer: str,
        tenant_id: str,
    ) -> bool:
        target: BrowserSessionManager | None = None
        with self._lock:
            for k, sess in list(self._sessions.items()):
                if (
                    sess.session_id == session_id
                    and sess.bot_id == bot_id
                    and sess.owner_subject == owner_subject
                    and sess.issuer == issuer
                    and sess.tenant_id == tenant_id
                ):
                    target = self._sessions.pop(k, None)
                    break
        if target is not None:
            target.close()
            return True
        return False

    def close_for_bot(
        self,
        bot_id: str,
        *,
        owner_subject: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> int:
        targets: list[BrowserSessionManager] = []
        with self._lock:
            for k, sess in list(self._sessions.items()):
                if (
                    sess.bot_id == bot_id
                    and (owner_subject is None or sess.owner_subject == owner_subject)
                    and (issuer is None or sess.issuer == issuer)
                    and (tenant_id is None or sess.tenant_id == tenant_id)
                ):
                    targets.append(self._sessions.pop(k))
        for sess in targets:
            with suppress(Exception):
                sess.close()
        return len(targets)

    def reap_idle(self) -> int:
        expired: list[BrowserSessionManager] = []
        with self._lock:
            for k, sess in list(self._sessions.items()):
                if sess.is_expired():
                    expired.append(self._sessions.pop(k))
        for sess in expired:
            with suppress(Exception):
                sess.close()
        return len(expired)

    def stats(self) -> dict[str, int]:
        with self._lock:
            for k, sess in list(self._sessions.items()):
                if sess._closed:
                    self._sessions.pop(k, None)
            return {"active_sessions": len(self._sessions)}

    def get_idle_remaining_seconds(self, session_id: str) -> int | None:
        with self._lock:
            for sess in self._sessions.values():
                if sess.session_id == session_id:
                    if not sess.persist_across_turns or sess._closed:
                        return None
                    elapsed = time.monotonic() - sess._last_used_at
                    return max(0, int(round(sess.idle_ttl_seconds - elapsed)))
        return None

    def close_all(
        self,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
    ) -> int:
        with self._lock:
            if issuer is None and tenant_id is None:
                items = list(self._sessions.values())
                self._sessions.clear()
            else:
                items = []
                for k, sess in list(self._sessions.items()):
                    if (issuer is None or sess.issuer == issuer) and (
                        tenant_id is None or sess.tenant_id == tenant_id
                    ):
                        items.append(self._sessions.pop(k))
        for sess in items:
            with suppress(Exception):
                sess.close()
        return len(items)


persistent_browser_sessions = PersistentBrowserSessionPool()
atexit.register(persistent_browser_sessions.close_all)


__all__ = [
    "BrowserSessionManager",
    "BrowserWarmPool",
    "DEFAULT_BROWSER_IDLE_TTL_SECONDS",
    "PersistentBrowserSessionPool",
    "close_browser_warm_pool",
    "get_browser_warm_pool",
    "persistent_browser_sessions",
]
