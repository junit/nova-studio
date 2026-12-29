"""Local Chrome/Edge MV3 extension browser session adapter matching BrowserSessionManager."""

from __future__ import annotations

import base64
import uuid
from contextlib import suppress
from typing import Any

from core.runtime_context import (
    mark_untrusted_web_tainted,
    runtime_capability_cancelled,
)

from .local_hub import LocalBrowserHub, local_browser_hub
from .policy import (
    BrowserAccessError,
    BrowserPolicy,
    validate_local_browser_url,
    wrap_untrusted_browser_content,
)


class LocalExtensionBrowserSession:
    """Drop-in BrowserSessionManager adapter backed by the user's paired Chrome extension."""

    backend_kind = "local"

    def __init__(
        self,
        policy: BrowserPolicy,
        *,
        bot_id: str,
        owner_subject: str,
        issuer: str,
        tenant_id: str,
        generated_files: Any | None = None,
        db_path: str | None = None,
        hub: LocalBrowserHub | None = None,
    ) -> None:
        self.policy = policy
        self.bot_id = str(bot_id or "")
        self.owner_subject = str(owner_subject or "")
        self.issuer = str(issuer or "")
        self.tenant_id = str(tenant_id or "")
        self.generated_files = generated_files
        self.db_path = db_path
        self.persist_across_turns = True
        self._hub = hub if hub is not None else local_browser_hub
        self._closed = False

    @property
    def session_id(self) -> str:
        state = self._hub._get_or_create_task(
            issuer=self.issuer,
            tenant_id=self.tenant_id,
            owner_subject=self.owner_subject,
            bot_id=self.bot_id,
        )
        return state.session_id

    @property
    def live_desktop_ready(self) -> bool:
        return self._hub.is_owner_connected(
            issuer=self.issuer,
            tenant_id=self.tenant_id,
            owner_subject=self.owner_subject,
            db_path=self.db_path,
        )

    def _validate_post_action_url(self, raw_url: str) -> str:
        clean = str(raw_url or "").strip()
        if not clean or clean.startswith("about:"):
            return clean
        normalized, _host, _port = validate_local_browser_url(clean, self.policy, is_navigation=True)
        return normalized

    def _rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
        respect_pause: bool = True,
    ) -> dict[str, Any]:
        if self._closed:
            raise BrowserAccessError("本机浏览器会话已关闭")
        stop_fn = runtime_capability_cancelled.get()
        if respect_pause:
            self._hub.wait_if_paused(
                issuer=self.issuer,
                tenant_id=self.tenant_id,
                owner_subject=self.owner_subject,
                bot_id=self.bot_id,
                stop_checker=stop_fn if callable(stop_fn) else None,
                db_path=self.db_path,
            )
            if self._closed or (callable(stop_fn) and stop_fn()):
                raise BrowserAccessError("任务已取消或本机浏览器已停止，已中止操作")
        return self._hub.call_rpc_sync(
            issuer=self.issuer,
            tenant_id=self.tenant_id,
            owner_subject=self.owner_subject,
            bot_id=self.bot_id,
            method=method,
            params=params or {},
            timeout=timeout,
            db_path=self.db_path,
        )

    def _meta(self) -> dict[str, str]:
        return {
            "live_session_id": self.session_id,
            "browser_backend": "local",
        }

    def open_url(self, url: str) -> dict[str, Any]:
        normalized, _host, _port = validate_local_browser_url(url, self.policy, is_navigation=True)
        data = self._rpc("open", {"url": normalized})
        final_url = self._validate_post_action_url(str(data.get("url") or normalized))
        mark_untrusted_web_tainted()
        return {
            "url": final_url,
            "title": str(data.get("title") or ""),
            "status": int(data.get("status") or 0),
            **self._meta(),
        }

    def snapshot(self, *, max_chars: int = 12000) -> dict[str, Any]:
        clamped = max(500, min(int(max_chars or 12000), 40000))
        data = self._rpc("snapshot", {"max_chars": clamped})
        url = str(data.get("url") or "")
        title = str(data.get("title") or "")
        raw_content = str(data.get("content") or "")
        mark_untrusted_web_tainted()
        return {
            "url": url,
            "title": title,
            "content": wrap_untrusted_browser_content(url, title, raw_content),
            "refs_count": len(data.get("refs") or []),
            **self._meta(),
        }

    def inspect_element(self, ref: str) -> dict[str, Any]:
        return self._rpc("inspect_element", {"ref": str(ref or "").strip()}, respect_pause=False)

    def screenshot(
        self,
        *,
        full_page: bool = False,
        highlight_ref: str | None = None,
        internal_preview: bool = False,
    ) -> dict[str, Any]:
        data = self._rpc(
            "screenshot",
            {
                "full_page": bool(full_page),
                "highlight_ref": highlight_ref,
                "format": "png",
            },
            respect_pause=False,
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
        return {
            "url": str(data.get("url") or ""),
            "title": str(data.get("title") or ""),
            "filename": str(saved_meta.get("name") or saved_meta.get("filename") or filename),
            "saved_name": str(saved_meta.get("saved_name") or ""),
            "size": len(png_bytes),
            "artifact": saved_meta or None,
            **self._meta(),
        }

    def click(self, ref: str) -> dict[str, Any]:
        data = self._rpc("click", {"ref": str(ref or "").strip()})
        if data.get("url"):
            data = {**data, "url": self._validate_post_action_url(str(data["url"]))}
        mark_untrusted_web_tainted()
        return {**data, **self._meta()}

    def type_text(self, ref: str, text: str, *, submit: bool = False) -> dict[str, Any]:
        data = self._rpc(
            "type",
            {"ref": str(ref or "").strip(), "text": str(text or ""), "submit": bool(submit)},
        )
        if data.get("url"):
            data = {**data, "url": self._validate_post_action_url(str(data["url"]))}
        mark_untrusted_web_tainted()
        return {**data, **self._meta()}

    def press_key(self, key: str, *, ref: str | None = None) -> dict[str, Any]:
        clean_key = str(key or "").strip()
        if not clean_key:
            raise BrowserAccessError("按键名称不能为空")
        params: dict[str, Any] = {"key": clean_key}
        if ref and str(ref).strip():
            params["ref"] = str(ref).strip()
        data = self._rpc("press", params)
        if data.get("url"):
            data = {**data, "url": self._validate_post_action_url(str(data["url"]))}
        mark_untrusted_web_tainted()
        return {**data, **self._meta()}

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
        clamped_amount = max(50, min(5000, int(amount if amount is not None else 600)))
        params: dict[str, Any] = {"direction": dir_norm, "amount": clamped_amount}
        if ref and str(ref).strip():
            params["ref"] = str(ref).strip()
        data = self._rpc("scroll", params)
        mark_untrusted_web_tainted()
        return {**data, **self._meta()}

    def hover(self, ref: str) -> dict[str, Any]:
        clean_ref = str(ref or "").strip()
        if not clean_ref:
            raise BrowserAccessError("元素引用 ID 不能为空")
        data = self._rpc("hover", {"ref": clean_ref})
        if data.get("url"):
            data = {**data, "url": self._validate_post_action_url(str(data["url"]))}
        mark_untrusted_web_tainted()
        return {**data, **self._meta()}

    def select_option(self, ref: str, values: list[str] | str) -> dict[str, Any]:
        clean_ref = str(ref or "").strip()
        if not clean_ref:
            raise BrowserAccessError("元素引用 ID 不能为空")
        if isinstance(values, str):
            norm_values = [values]
        else:
            norm_values = [str(v) for v in (values or ())]
        if not norm_values:
            raise BrowserAccessError("请至少提供一个下拉选项值或标签")
        data = self._rpc("select", {"ref": clean_ref, "values": norm_values})
        if data.get("url"):
            data = {**data, "url": self._validate_post_action_url(str(data["url"]))}
        mark_untrusted_web_tainted()
        return {**data, **self._meta()}

    def navigate_history(self, action: str) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        if act not in {"back", "forward", "reload"}:
            raise BrowserAccessError(f"不支持的导航动作: {act}（仅允许 back / forward / reload）")
        data = self._rpc("navigate_history", {"action": act})
        if data.get("url"):
            data = {**data, "url": self._validate_post_action_url(str(data["url"]))}
        mark_untrusted_web_tainted()
        return {**data, **self._meta()}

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
        if act == "list":
            clean_scope = "task" if str(scope or "all").strip().lower() == "task" else "all"
            data = self._rpc("tab_list", {"scope": clean_scope}, respect_pause=False)
            mark_untrusted_web_tainted()
            return {**data, **self._meta()}
        if act == "create":
            clean_url = str(url or "").strip()
            params: dict[str, Any] = {}
            if clean_url:
                normalized, _host, _port = validate_local_browser_url(clean_url, self.policy, is_navigation=True)
                params["url"] = normalized
            data = self._rpc("tab_create", params)
            if data.get("url"):
                data = {**data, "url": self._validate_post_action_url(str(data["url"]))}
            mark_untrusted_web_tainted()
            return {**data, **self._meta()}
        if act == "select":
            if tab_id is None:
                raise BrowserAccessError("切换标签页必须指定 tab_id")
            data = self._rpc("tab_select", {"tab_id": int(tab_id)})
            if data.get("url"):
                data = {**data, "url": self._validate_post_action_url(str(data["url"]))}
            mark_untrusted_web_tainted()
            return {**data, **self._meta()}
        if act == "close":
            if tab_id is None:
                raise BrowserAccessError("关闭标签页必须指定 tab_id")
            data = self._rpc("tab_close", {"tab_id": int(tab_id)})
            return {**data, **self._meta()}
        if act == "borrow":
            if tab_id is None:
                raise BrowserAccessError("借用标签页必须指定 tab_id")
            data = self._rpc(
                "tab_borrow",
                {"tab_id": int(tab_id), "reason": str(reason or "").strip()[:300]},
            )
            if data.get("url"):
                data = {**data, "url": self._validate_post_action_url(str(data["url"]))}
            mark_untrusted_web_tainted()
            return {**data, **self._meta()}
        if act == "return":
            params = {"tab_id": int(tab_id)} if tab_id is not None else {}
            data = self._rpc("tab_return", params, respect_pause=False)
            return {**data, **self._meta()}
        raise BrowserAccessError(f"不支持的标签页操作: {act}")

    def download(self, ref: str) -> dict[str, Any]:
        del ref
        raise BrowserAccessError(
            "本机浏览器模式暂不支持自动将下载文件拉入服务端隔离区，请直接在 Chrome 下载列表查看，或切换为云端隔离浏览器沙箱"
        )

    def get_console_logs(self, *, level: str = "all", limit: int = 50, clear: bool = False) -> dict[str, Any]:
        data = self._rpc(
            "console_logs",
            {
                "level": str(level or "all").strip().lower(),
                "limit": max(1, min(200, int(limit or 50))),
                "clear": bool(clear),
            },
            respect_pause=False,
        )
        mark_untrusted_web_tainted()
        return {**data, **self._meta()}

    def get_network_logs(
        self,
        *,
        status: str = "all",
        url_contains: str = "",
        resource_type: str = "",
        limit: int = 50,
        clear: bool = False,
    ) -> dict[str, Any]:
        data = self._rpc(
            "network_logs",
            {
                "status": str(status or "all").strip().lower(),
                "url_contains": str(url_contains or "").strip(),
                "resource_type": str(resource_type or "").strip(),
                "limit": max(1, min(200, int(limit or 50))),
                "clear": bool(clear),
            },
            respect_pause=False,
        )
        mark_untrusted_web_tainted()
        return {**data, **self._meta()}

    def _call_page_action_rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 25.0,
        respect_pause: bool = False,
    ) -> dict[str, Any]:
        try:
            return self._rpc(method, params or {}, timeout=timeout, respect_pause=respect_pause)
        except BrowserAccessError as exc:
            if "不支持的命令: page_action_" in str(exc):
                raise BrowserAccessError(
                    "当前本机 Chrome 扩展版本较旧（需升级至 v0.3.0 以上）暂不支持快捷页面协作，"
                    "请在「系统配置 → 沙箱与执行 → 本机浏览器」重新下载扩展包升级。"
                ) from exc
            raise

    def get_active_browser_tab(self) -> dict[str, Any]:
        return self._call_page_action_rpc(
            "page_action_active_tab",
            {},
            timeout=10.0,
            respect_pause=False,
        )

    def page_action_read(
        self,
        *,
        tab_id: int | None = None,
        max_chars: int = 12000,
    ) -> dict[str, Any]:
        clamped = max(500, min(int(max_chars or 12000), 40000))
        params: dict[str, Any] = {"max_chars": clamped}
        if tab_id is not None:
            params["tab_id"] = int(tab_id)
        data = self._call_page_action_rpc("page_action_read", params, timeout=25.0, respect_pause=False)
        raw_url = str(data.get("url") or "")
        url = self._validate_post_action_url(raw_url) if raw_url else ""
        title = str(data.get("title") or "")
        raw_content = str(data.get("content") or "")
        mark_untrusted_web_tainted()
        return {
            "tab_id": data.get("tab_id"),
            "url": url,
            "title": title,
            "content": wrap_untrusted_browser_content(url, title, raw_content),
            "refs_count": len(data.get("refs") or []),
            **self._meta(),
        }

    def page_action_fill(
        self,
        fields: list[dict[str, str]],
        *,
        tab_id: int | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"fields": list(fields or [])}
        if tab_id is not None:
            params["tab_id"] = int(tab_id)
        data = self._call_page_action_rpc("page_action_fill", params, timeout=25.0, respect_pause=False)
        if data.get("url"):
            data = {**data, "url": self._validate_post_action_url(str(data["url"]))}
        mark_untrusted_web_tainted()
        return {**data, **self._meta()}

    def page_action_pick(
        self,
        *,
        tab_id: int | None = None,
        prompt: str = "",
        timeout_seconds: int = 20,
    ) -> dict[str, Any]:
        clamped_sec = max(5, min(60, int(timeout_seconds or 20)))
        params: dict[str, Any] = {
            "prompt": str(prompt or "").strip()[:200],
            "timeout_ms": clamped_sec * 1000,
        }
        if tab_id is not None:
            params["tab_id"] = int(tab_id)
        data = self._call_page_action_rpc(
            "page_action_pick",
            params,
            timeout=max(12.0, float(clamped_sec) + 8.0),
            respect_pause=False,
        )
        if data.get("url"):
            data = {**data, "url": self._validate_post_action_url(str(data["url"]))}
        mark_untrusted_web_tainted()
        return {**data, **self._meta()}

    def set_waiting_for_help(self, waiting: bool) -> None:
        self._hub.set_waiting_for_help(
            issuer=self.issuer,
            tenant_id=self.tenant_id,
            owner_subject=self.owner_subject,
            bot_id=self.bot_id,
            waiting=bool(waiting),
            db_path=self.db_path,
        )

    def release_takeover_if_active(self) -> None:
        with suppress(Exception):
            self._hub.control_task(
                issuer=self.issuer,
                tenant_id=self.tenant_id,
                owner_subject=self.owner_subject,
                bot_id=self.bot_id,
                action="resume",
                db_path=self.db_path,
            )

    def touch(self) -> None:
        return None

    def detach_turn(self) -> None:
        self.generated_files = None

    def audit_log(self) -> list[dict[str, Any]]:
        return []

    def is_alive(self) -> bool:
        return not self._closed and self.live_desktop_ready

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with suppress(Exception):
            self._hub.control_task(
                issuer=self.issuer,
                tenant_id=self.tenant_id,
                owner_subject=self.owner_subject,
                bot_id=self.bot_id,
                action="stop",
                db_path=self.db_path,
            )
        self.generated_files = None


__all__ = ["LocalExtensionBrowserSession"]
