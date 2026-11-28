"""Caller authentication and request-size limits (ASGI middleware, no framework dependency).

SC-B09: every route except the declared health path requires `Authorization: Bearer <token>`. The service never holds a token, only
the sha256 of each accepted token (file `CALLER_TOKENS_FILE`, one `caller:hexdigest` per line). A missing or empty file rejects
everything except health (fail closed). There is deliberately no switch to turn authentication off.
SC-U04: request bodies above MAX_REQUEST_MB are rejected before they are buffered.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
from typing import Optional

logger = logging.getLogger("security")

HEALTH_PATH = "/health-check"
TOKENS_FILE = os.environ.get("CALLER_TOKENS_FILE", "/run/secrets/caller-tokens")
MAX_REQUEST_BYTES = int(float(os.environ.get("MAX_REQUEST_MB", "30")) * 1024 * 1024)


class CallerTokens:
    """Accepted token digests, reloaded when the file changes (rotation needs no restart)."""

    def __init__(self, path: str):
        self.path = path
        self._mtime: Optional[float] = None
        self._entries: list[tuple[str, bytes]] = []

    def _load(self) -> None:
        try:
            st = os.stat(self.path)
        except OSError:
            self._mtime, self._entries = None, []
            return
        if st.st_mtime == self._mtime:
            return
        entries: list[tuple[str, bytes]] = []
        with open(self.path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or ":" not in line:
                    continue
                caller, digest = line.split(":", 1)
                digest = digest.strip().lower()
                if len(digest) == 64 and all(c in "0123456789abcdef" for c in digest):
                    entries.append((caller.strip(), digest.encode()))
        self._mtime, self._entries = st.st_mtime, entries

    def verify(self, token: str) -> Optional[str]:
        """Return the caller id for a valid token, else None. Compares against every entry (constant work per entry)."""
        self._load()
        presented = hashlib.sha256(token.encode()).hexdigest().encode()
        found = None
        for caller, digest in self._entries:
            if hmac.compare_digest(presented, digest):
                found = caller
        return found

    @property
    def configured(self) -> bool:
        self._load()
        return bool(self._entries)


async def _respond(send, status: int, message: str, headers: Optional[list] = None) -> None:
    body = json.dumps({"status": "error", "error_type": "unauthorized" if status in (401, 403) else "request_rejected", "message": message}).encode()
    hdrs = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())] + (headers or [])
    await send({"type": "http.response.start", "status": status, "headers": hdrs})
    await send({"type": "http.response.body", "body": body})


class AuthAndLimitsMiddleware:
    def __init__(self, app, tokens: Optional[CallerTokens] = None, max_bytes: Optional[int] = None):
        self.app = app
        self.tokens = tokens or CallerTokens(TOKENS_FILE)
        self.max_bytes = max_bytes if max_bytes is not None else MAX_REQUEST_BYTES

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            else:
                await self.app(scope, receive, send)
            return

        path, method = scope["path"], scope["method"]
        if not (path == HEALTH_PATH and method in ("GET", "HEAD")):
            headers = {k.lower(): v for k, v in scope["headers"]}
            auth = headers.get(b"authorization", b"").decode("latin-1")
            caller = None
            if auth[:7].lower() == "bearer " and auth[7:].strip():
                caller = self.tokens.verify(auth[7:].strip())
            if caller is None:
                if not self.tokens.configured:
                    logger.error("no caller tokens configured at %s: rejecting all non-health requests", self.tokens.path)
                await _respond(send, 401, "Missing or invalid bearer token", [(b"www-authenticate", b"Bearer")])
                return
            scope.setdefault("state", {})["caller"] = caller

            declared = headers.get(b"content-length")
            if declared is not None and declared.isdigit() and int(declared) > self.max_bytes:
                await _respond(send, 413, f"Request body larger than {self.max_bytes // (1024 * 1024)} MB")
                return

            seen = 0
            too_big = False

            async def limited_receive():
                nonlocal seen, too_big
                message = await receive()
                if message["type"] == "http.request":
                    seen += len(message.get("body", b""))
                    if seen > self.max_bytes:
                        too_big = True
                        return {"type": "http.disconnect"}
                return message

            responded = False

            async def tracking_send(message):
                nonlocal responded
                if message["type"] == "http.response.start":
                    responded = True
                await send(message)

            try:
                await self.app(scope, limited_receive, tracking_send)
            except Exception:
                if too_big and not responded:
                    await _respond(send, 413, f"Request body larger than {self.max_bytes // (1024 * 1024)} MB")
                    return
                raise
            if too_big and not responded:
                await _respond(send, 413, f"Request body larger than {self.max_bytes // (1024 * 1024)} MB")
            return
        await self.app(scope, receive, send)
