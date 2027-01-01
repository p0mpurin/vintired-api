"""Loopback authentication and idempotency middleware for the contract API."""

from __future__ import annotations

import hashlib
import json
import secrets
from typing import Any

from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .store import new_id


def _problem_bytes(code: str, message: str, request_id: str, retryable: bool = False) -> bytes:
    return json.dumps(
        {"code": code, "message": message, "requestId": request_id, "retryable": retryable},
        ensure_ascii=False,
    ).encode("utf-8")


class GuardMiddleware:
    """Authenticate local API calls and replay idempotent POST/DELETE responses."""

    def __init__(self, app: ASGIApp, *, store: Any, token: str) -> None:
        self.app = app
        self.store = store
        self.token = token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "")
        method = str(scope.get("method") or "GET").upper()
        if not path.startswith("/v1"):
            await self.app(scope, receive, send)
            return
        state = scope.setdefault("state", {})
        request_id = state.get("request_id") or new_id("req")
        state["request_id"] = request_id
        headers = Headers(scope=scope)
        if method != "OPTIONS":
            authorization = headers.get("authorization") or ""
            expected = f"Bearer {self.token}"
            if not secrets.compare_digest(authorization, expected):
                await self._respond(send, 401, _problem_bytes(
                    "invalid_token",
                    "A valid Vintired workspace bearer token is required.",
                    request_id,
                ))
                return
        if method in ("POST", "DELETE"):
            key = headers.get("idempotency-key") or ""
            if not key:
                await self._respond(send, 400, _problem_bytes(
                    "idempotency_key_required",
                    "Every POST and DELETE requires an Idempotency-Key header.",
                    request_id,
                ))
                return
            body, replay = await self._read_body(receive)
            request_hash = hashlib.sha256(
                method.encode("utf-8")
                + path.encode("utf-8")
                + str(scope.get("query_string") or b"").encode("utf-8")
                + body
            ).hexdigest()
            existing = self.store.find_idempotency(key, method, path)
            if existing:
                if existing["request_hash"] != request_hash:
                    await self._respond(send, 409, _problem_bytes(
                        "idempotency_conflict",
                        "This Idempotency-Key was already used for a different request.",
                        request_id,
                    ))
                    return
                await send({
                    "type": "http.response.start",
                    "status": int(existing["status_code"]),
                    "headers": [
                        (b"content-type", (existing.get("content_type") or "application/json").encode("utf-8")),
                        (b"content-length", str(len((existing.get("body") or "").encode("utf-8"))).encode("ascii")),
                        (b"idempotent-replay", b"true"),
                    ],
                })
                await send({"type": "http.response.body", "body": (existing.get("body") or "").encode("utf-8")})
                return
            captured: dict[str, Any] = {"status": None, "headers": [], "body": bytearray()}

            async def wrapped_send(message: Message) -> None:
                if message["type"] == "http.response.start":
                    captured["status"] = int(message["status"])
                    captured["headers"] = list(message.get("headers") or [])
                elif message["type"] == "http.response.body":
                    captured["body"].extend(message.get("body", b""))
                await send(message)

            await self.app(scope, replay, wrapped_send)
            status = captured.get("status")
            if status is not None:
                content_type = "application/json"
                for name, value in captured["headers"]:
                    if name.lower() == b"content-type":
                        content_type = value.decode("latin-1", "replace")
                        break
                try:
                    body_text = captured["body"].decode("utf-8")
                except UnicodeDecodeError:
                    body_text = ""
                self.store.save_idempotency(key, method, path, request_hash, int(status), content_type, body_text)
            return
        await self.app(scope, receive, send)

    async def _read_body(self, receive: Receive) -> tuple[bytes, Receive]:
        chunks: list[bytes] = []
        more = True
        while more:
            message = await receive()
            if message["type"] == "http.request":
                chunks.append(message.get("body", b""))
                more = bool(message.get("more_body"))
            elif message["type"] == "http.disconnect":
                break
            else:
                break
        body = b"".join(chunks)
        done = False

        async def replay() -> Message:
            nonlocal done
            if not done:
                done = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        return body, replay

    @staticmethod
    async def _respond(send: Send, status: int, body: bytes) -> None:
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        })
        await send({"type": "http.response.body", "body": body})
