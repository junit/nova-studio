"""Thread-safe registry for active live noVNC browser sessions, tickets, and human takeover."""

from __future__ import annotations

import hmac
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Callable


@dataclass
class LiveBrowserSession:
    session_id: str
    bot_id: str
    run_id: str
    owner_subject: str
    issuer: str
    tenant_id: str
    upstream_host: str
    upstream_port: int
    vnc_password: str
    created_at: float = field(default_factory=time.time)
    current_url: str = ""
    current_title: str = ""
    takeover_active: bool = False
    _resume_event: threading.Event = field(default_factory=threading.Event, repr=False)

    def __post_init__(self) -> None:
        if not self.takeover_active:
            self._resume_event.set()


@dataclass(frozen=True)
class _LiveTicket:
    ticket: str
    session_id: str
    bot_id: str
    owner_subject: str
    issuer: str
    tenant_id: str
    expires_at: float


MAX_TICKETS_PER_SESSION = 8


class BrowserLiveRegistry:
    """In-process registry coordinating live browser desktop streams and AI takeover pauses."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: dict[str, LiveBrowserSession] = {}
        self._tickets: dict[str, _LiveTicket] = {}

    def _matches_owner(
        self,
        session: LiveBrowserSession,
        *,
        owner_subject: str,
        issuer: str,
        tenant_id: str,
    ) -> bool:
        return (
            session.owner_subject == owner_subject
            and session.issuer == issuer
            and session.tenant_id == tenant_id
        )

    def _prune_expired_tickets_locked(self) -> None:
        now = time.time()
        expired = [k for k, v in self._tickets.items() if v.expires_at <= now or v.session_id not in self._sessions]
        for key in expired:
            self._tickets.pop(key, None)

    def register(self, session: LiveBrowserSession) -> LiveBrowserSession:
        with self._lock:
            self._sessions[session.session_id] = session
            self._prune_expired_tickets_locked()
            return session

    def unregister(self, session_id: str) -> None:
        with self._lock:
            session = self._sessions.pop(session_id, None)
            if session is not None:
                session.takeover_active = False
                session._resume_event.set()
            self._prune_expired_tickets_locked()

    def get(self, session_id: str) -> LiveBrowserSession | None:
        with self._lock:
            return self._sessions.get(session_id)

    def get_for_owner(
        self,
        session_id: str,
        *,
        bot_id: str,
        owner_subject: str,
        issuer: str,
        tenant_id: str,
    ) -> LiveBrowserSession | None:
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None or session.bot_id != bot_id:
                return None
            if not self._matches_owner(session, owner_subject=owner_subject, issuer=issuer, tenant_id=tenant_id):
                return None
            return session

    def get_for_bot(
        self,
        bot_id: str,
        *,
        owner_subject: str,
        issuer: str,
        tenant_id: str,
    ) -> LiveBrowserSession | None:
        with self._lock:
            matches = [
                s
                for s in self._sessions.values()
                if s.bot_id == bot_id
                and self._matches_owner(s, owner_subject=owner_subject, issuer=issuer, tenant_id=tenant_id)
            ]
            if not matches:
                return None
            matches.sort(key=lambda s: s.created_at, reverse=True)
            return matches[0]

    def update_page(self, session_id: str, *, url: str = "", title: str = "") -> None:
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return
            if url:
                session.current_url = url
            if title:
                session.current_title = title

    def set_takeover(
        self,
        session_id: str,
        active: bool,
        *,
        bot_id: str,
        owner_subject: str,
        issuer: str,
        tenant_id: str,
    ) -> LiveBrowserSession | None:
        with self._lock:
            session = self.get_for_owner(
                session_id,
                bot_id=bot_id,
                owner_subject=owner_subject,
                issuer=issuer,
                tenant_id=tenant_id,
            )
            if session is None:
                return None
            session.takeover_active = bool(active)
            if active:
                session._resume_event.clear()
            else:
                session._resume_event.set()
            return session

    def wait_if_taken_over(
        self,
        session_id: str,
        *,
        timeout: float = 300.0,
        stop_checker: Callable[[], bool] | None = None,
    ) -> None:
        deadline = time.monotonic() + max(0.5, float(timeout))
        while time.monotonic() < deadline:
            if stop_checker and stop_checker():
                return
            with self._lock:
                session = self._sessions.get(session_id)
                if session is None or not session.takeover_active:
                    return
                evt = session._resume_event
            if evt.wait(timeout=0.5):
                return

    def issue_ticket(
        self,
        session_id: str,
        *,
        bot_id: str,
        owner_subject: str,
        issuer: str,
        tenant_id: str,
        ttl_seconds: int = 300,
    ) -> str | None:
        with self._lock:
            session = self.get_for_owner(
                session_id,
                bot_id=bot_id,
                owner_subject=owner_subject,
                issuer=issuer,
                tenant_id=tenant_id,
            )
            if session is None:
                return None
            self._prune_expired_tickets_locked()
            session_tickets = [
                (k, v.expires_at)
                for k, v in self._tickets.items()
                if v.session_id == session.session_id
            ]
            if len(session_tickets) >= MAX_TICKETS_PER_SESSION:
                session_tickets.sort(key=lambda item: item[1])
                to_drop = len(session_tickets) - MAX_TICKETS_PER_SESSION + 1
                for old_key, _ in session_tickets[:to_drop]:
                    self._tickets.pop(old_key, None)
            ticket = secrets.token_urlsafe(32)
            self._tickets[ticket] = _LiveTicket(
                ticket=ticket,
                session_id=session.session_id,
                bot_id=session.bot_id,
                owner_subject=session.owner_subject,
                issuer=session.issuer,
                tenant_id=session.tenant_id,
                expires_at=time.time() + max(30, min(int(ttl_seconds), 900)),
            )
            return ticket

    def validate_ticket(
        self,
        ticket: str,
        *,
        session_id: str,
        bot_id: str,
    ) -> LiveBrowserSession | None:
        raw = str(ticket or "").strip()
        if not raw:
            return None
        with self._lock:
            self._prune_expired_tickets_locked()
            entry = None
            for key, value in self._tickets.items():
                if hmac.compare_digest(key, raw):
                    entry = value
                    break
            if entry is None:
                return None
            if entry.session_id != session_id or entry.bot_id != bot_id:
                return None
            return self.get_for_owner(
                session_id,
                bot_id=bot_id,
                owner_subject=entry.owner_subject,
                issuer=entry.issuer,
                tenant_id=entry.tenant_id,
            )


browser_live_registry = BrowserLiveRegistry()

__all__ = [
    "BrowserLiveRegistry",
    "LiveBrowserSession",
    "browser_live_registry",
]
