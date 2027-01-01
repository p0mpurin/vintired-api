"""Verify and atomically install an explicitly supplied Vinted browser session."""

from __future__ import annotations

import os
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import secure_store
from .config import Settings
from .errors import SessionExpired, VintiredProblem
from .session_lock import session_lock
from .vinted import VintedClient

MAX_COOKIES = 200
MAX_VALUE_LENGTH = 16384


def normalize_cookies(cookies: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Keep only Vinted cookies and bound the payload accepted over loopback."""
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for raw in cookies or []:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "")[:256]
        value = str(raw.get("value") or "")
        domain = str(raw.get("domain") or "")
        path = str(raw.get("path") or "/")
        host = domain.lower().lstrip(".")
        if not name or not value or not any(
            host == suffix or host.endswith("." + suffix)
            for suffix in ("vinted.it", "vinted.com", "vinted.fr", "vinted.de", "vinted.pl",
                           "vinted.es", "vinted.pt", "vinted.nl", "vinted.be", "vinted.lt",
                           "vinted.cz", "vinted.at", "vinted.co.uk")
        ):
            continue
        if len(value) > MAX_VALUE_LENGTH:
            raise VintiredProblem(
                code="session_invalid",
                message="The supplied Vinted session is too large.",
                status_code=422,
            )
        key = (name, domain, path)
        if key in seen:
            continue
        seen.add(key)
        result.append({
            "name": name,
            "value": value,
            "domain": domain,
            "path": path,
            "secure": bool(raw.get("secure", True)),
            "httpOnly": bool(raw.get("httpOnly", False)),
            "expires": raw.get("expires") or raw.get("expirationDate"),
            "sameSite": raw.get("sameSite"),
        })
        if len(result) > MAX_COOKIES:
            raise VintiredProblem(
                code="session_invalid",
                message="Too many cookies were supplied for the Vinted session.",
                status_code=422,
            )
    if not any(c["name"] in ("access_token_web", "refresh_token_web") for c in result):
        raise VintiredProblem(
            code="session_invalid",
            message="The supplied browser session does not contain Vinted authentication cookies.",
            status_code=422,
        )
    return result


def verify_and_store(
    cookies: list[dict[str, Any]],
    *,
    target: Path,
    domain: str,
    source: str,
    base_settings: Settings,
) -> dict[str, Any]:
    """Verify with GET /users/current, then atomically install the session.

    Verification uses a separate candidate file and never rotates the live
    session. The replacement takes the cross-process session lock. A failed or
    revoked session leaves the existing live file untouched.
    """
    normalized = normalize_cookies(cookies)
    payload = {
        "domain": domain,
        "cookies": normalized,
        "updated_at": datetime.now(UTC).isoformat(),
        "source": source,
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    candidate = target.with_name(f".{target.name}.{uuid.uuid4().hex}.importing")
    secure_store.write_json(candidate, payload, protect=True)
    client = None
    try:
        candidate_settings = replace(
            base_settings,
            session_file=candidate,
            domain=domain,
            auto_refresh=False,
        )
        client = VintedClient(candidate_settings)
        me = client.me(fresh=True)
        if not isinstance(me, dict) or not me.get("id"):
            raise SessionExpired(
                "Vinted accepted the browser cookies but did not return a seller identity. Connect Vinted again."
            )
        with session_lock(target):
            os.replace(candidate, target)
        return me
    finally:
        if client is not None and client._http is not None:
            try:
                client._http.close()
            except Exception:
                pass
        try:
            candidate.unlink()
        except FileNotFoundError:
            pass
