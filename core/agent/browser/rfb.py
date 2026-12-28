"""Shared noVNC static asset allowlist and RFB 3.x client-to-server read-only framer."""

from __future__ import annotations

import posixpath
import struct

MAX_NOVNC_ASSET_BYTES = 2 * 1024 * 1024
MAX_RFB_BUFFER_BYTES = 2 * 1024 * 1024
MAX_RFB_CUT_TEXT_BYTES = 1024 * 1024

NOVNC_ASSET_CONTENT_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".json": "application/json; charset=utf-8",
    ".map": "application/json; charset=utf-8",
}

HTML_EXTENSIONS = frozenset({".html"})
BLOCKED_WHEN_READ_ONLY_TYPES = frozenset({4, 5, 6, 251, 255})


def safe_novnc_asset_path(raw_path: str) -> str:
    """Validate and normalize a relative noVNC static asset path, raising ValueError on traversal."""
    value = str(raw_path or "").strip()
    if not value or "\x00" in value or value.startswith("/"):
        return "vnc_lite.html"
    normalized = posixpath.normpath(value)
    if normalized.startswith("..") or "/../" in f"/{normalized}/":
        raise ValueError("非法的静态资源路径")
    return normalized


class RfbClientFramer:
    """Stateful RFB 3.x client-to-server byte-stream framer enforcing read-only mode."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._state = "version"

    def feed(self, chunk: bytes, *, allow_input: bool) -> tuple[list[bytes], bool, bool]:
        """Feed client bytes and return (frames_to_forward, protocol_violation, saw_input)."""
        if not chunk:
            return [], False, False
        if len(self._buf) + len(chunk) > MAX_RFB_BUFFER_BYTES:
            return [], True, False
        self._buf.extend(chunk)
        out: list[bytes] = []
        saw_input = False

        while self._buf:
            if self._state == "version":
                if len(self._buf) < 12:
                    break
                frame = bytes(self._buf[:12])
                if not frame.startswith(b"RFB "):
                    return [], True, False
                del self._buf[:12]
                out.append(frame)
                self._state = "security_choice"
                continue

            if self._state == "security_choice":
                sec_type = self._buf[0]
                del self._buf[:1]
                out.append(bytes([sec_type]))
                if sec_type == 1:
                    self._state = "client_init"
                elif sec_type == 2:
                    self._state = "vnc_auth"
                else:
                    if not allow_input:
                        return [], True, False
                    self._state = "passthrough"
                continue

            if self._state == "vnc_auth":
                if len(self._buf) < 16:
                    break
                frame = bytes(self._buf[:16])
                del self._buf[:16]
                out.append(frame)
                self._state = "client_init"
                continue

            if self._state == "client_init":
                frame = bytes(self._buf[:1])
                del self._buf[:1]
                out.append(frame)
                self._state = "normal"
                continue

            if self._state == "passthrough":
                if not allow_input:
                    return [], True, False
                out.append(bytes(self._buf))
                self._buf.clear()
                saw_input = True
                break

            # Normal RFB client-to-server message loop
            msg_type = self._buf[0]
            msg_len: int | None
            if msg_type == 0:
                msg_len = 20  # SetPixelFormat
            elif msg_type == 2:
                if len(self._buf) < 4:
                    break
                num_encodings = struct.unpack_from("!H", self._buf, 2)[0]
                if num_encodings > 512:
                    return [], True, False
                msg_len = 4 + 4 * num_encodings  # SetEncodings
            elif msg_type == 3:
                msg_len = 10  # FramebufferUpdateRequest
            elif msg_type == 4:
                msg_len = 8  # KeyEvent
            elif msg_type == 5:
                msg_len = 6  # PointerEvent
            elif msg_type == 6:
                if len(self._buf) < 8:
                    break
                raw_len = struct.unpack_from("!i", self._buf, 4)[0]
                # Extended Clipboard (TigerVNC / noVNC) uses negative signed int32 length;
                # payload size is abs(raw_len) bytes.
                text_len = -raw_len if raw_len < 0 else raw_len
                if text_len > MAX_RFB_CUT_TEXT_BYTES:
                    return [], True, False
                msg_len = 8 + text_len  # ClientCutText / Extended ClientCutText
            elif msg_type == 150:
                msg_len = 10  # EnableContinuousUpdates
            elif msg_type == 248:
                if len(self._buf) < 9:
                    break
                fence_len = self._buf[8]
                msg_len = 9 + fence_len  # Client Fence
            elif msg_type == 251:
                if len(self._buf) < 8:
                    break
                num_screens = self._buf[7]
                msg_len = 8 + 16 * num_screens  # SetDesktopSize
            elif msg_type == 255:
                if len(self._buf) < 2:
                    break
                sub_type = self._buf[1]
                if sub_type == 0:
                    msg_len = 12  # QEMU ExtendedKeyEvent
                elif allow_input:
                    out.append(bytes(self._buf))
                    self._buf.clear()
                    saw_input = True
                    break
                else:
                    return [], True, False
            else:
                if allow_input:
                    # During active takeover, forward unrecognized extension frames.
                    out.append(bytes(self._buf))
                    self._buf.clear()
                    saw_input = True
                    break
                # Fail-closed on unknown/malformed RFB opcodes while read-only.
                return [], True, False

            if len(self._buf) < msg_len:
                break
            frame = bytes(self._buf[:msg_len])
            del self._buf[:msg_len]
            if not allow_input and msg_type in BLOCKED_WHEN_READ_ONLY_TYPES:
                continue
            if msg_type in {4, 5, 6, 255}:
                saw_input = True
            out.append(frame)

        return out, False, saw_input


__all__ = [
    "BLOCKED_WHEN_READ_ONLY_TYPES",
    "HTML_EXTENSIONS",
    "MAX_NOVNC_ASSET_BYTES",
    "MAX_RFB_BUFFER_BYTES",
    "MAX_RFB_CUT_TEXT_BYTES",
    "NOVNC_ASSET_CONTENT_TYPES",
    "RfbClientFramer",
    "safe_novnc_asset_path",
]
