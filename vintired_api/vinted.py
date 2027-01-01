"""Recovered Vinted Italia transport and operations.

This module follows the observed web requests (see captures/ and references/).
It uses curl_cffi so the HTTP/TLS fingerprint matches the browser; ordinary
urllib/Node fetch is rejected by Vinted's anti-bot layer.
"""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import random
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

from curl_cffi import CurlMime
from curl_cffi import requests as cffi

from . import attributes as attr
from . import secure_store
from .config import Settings, settings as default_settings
from .session_lock import session_lock
from .errors import (
    AntiBotBlocked,
    NotFound,
    SessionExpired,
    SessionMissing,
    VintedAPIError,
    WriteOutcomeUnknown,
    VintiredProblem,
)
from .parsers import minor_to_vinted, parse_orders_page, price_to_minor


CSRF_TOKEN = os.environ.get("VINTED_CSRF_TOKEN", "75f6c9fa-dc8e-4e52-a000-e09dd4084b3e")
RETRYABLE_STATUSES = {429, 502, 503, 504}
MAX_RETRIES = 3


def _clean_params(params: dict[str, Any] | None) -> dict[str, Any] | None:
    if not params:
        return None
    out: dict[str, Any] = {}
    for key, value in params.items():
        if value is None or value == "":
            continue
        if isinstance(value, bool):
            out[key] = "true" if value else "false"
        elif isinstance(value, (list, tuple, set)):
            if not value:
                continue
            out[key] = ",".join(str(v) for v in value)
        else:
            out[key] = value
    return out


@dataclass
class VintedResponse:
    status: int
    data: Any
    text: str
    headers: dict[str, str]
    content_type: str
    url: str


class VintedClient:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or default_settings
        self.web = f"https://www.vinted.{self.settings.domain}"
        self.core = f"{self.web}/api/v2"
        self.edge = f"https://api.vinted.{self.settings.domain}"
        self._pace_lock = threading.Lock()
        self._last_request = 0.0
        self._http: cffi.Session | None = None
        self._cookies: list[dict[str, Any]] = []
        self._anon_id = ""
        self._session_domain = self.settings.domain
        self._me_cache: dict[str, Any] | None = None
        self.auto_refresh = bool(self.settings.auto_refresh)
        self._refresh_lock = threading.Lock()
        self._session_lock = threading.RLock()
        self._session_mtime_ns: int | None = None
        self._session_error: str | None = None
        self._session_source: str | None = None
        self._session_updated_at: str | None = None
        self._health: dict[str, Any] | None = None
        self._health_failures = 0
        self._health_lock = threading.Lock()
        self.reload_session()

    # -- session ------------------------------------------------------------

    @property
    def logged_in(self) -> bool:
        return any(c.get("name") in ("access_token_web", "refresh_token_web") for c in self._cookies)

    def _load_cookies(self) -> list[dict[str, Any]]:
        path = self.settings.session_file
        if not path.exists():
            return []
        try:
            data = secure_store.read_json(path)
        except secure_store.StorageError as exc:
            self._session_error = str(exc)
            return []
        except OSError:
            self._session_error = "The stored Vinted session file could not be read. Reconnect Vinted."
            return []
        if data is None:
            return []
        if isinstance(data, dict):
            self._session_source = str(data.get("source") or "") or None
            self._session_updated_at = data.get("updated_at")
        if isinstance(data, dict) and isinstance(data.get("cookies"), list):
            self._session_domain = str(data.get("domain") or self.settings.domain)
            return [c for c in data["cookies"] if isinstance(c, dict) and c.get("name")]
        if isinstance(data, dict) and isinstance(data.get("cookies"), dict):
            return [
                {
                    "name": name,
                    "value": value,
                    "domain": f".vinted.{self.settings.domain}",
                    "path": "/",
                    "secure": True,
                    "httpOnly": False,
                }
                for name, value in data["cookies"].items()
            ]
        return []

    def _session_file_mtime(self) -> int | None:
        try:
            return self.settings.session_file.stat().st_mtime_ns
        except OSError:
            return None

    def reload_session(self) -> None:
        with self._session_lock:
            self._session_error = None
            self._session_source = None
            self._session_updated_at = None
            self._cookies = self._load_cookies()
            self._session_domain = self.settings.domain
            self._session_mtime_ns = self._session_file_mtime()
            self._me_cache = None
            self._http = None
            self._health = None
            self._health_failures = 0
        if not self._cookies:
            return
        session = cffi.Session(impersonate="chrome")
        for cookie in self._cookies:
            name, value = cookie.get("name"), cookie.get("value")
            if not name or value is None:
                continue
            try:
                session.cookies.set(
                    name,
                    str(value),
                    domain=str(cookie.get("domain") or f".vinted.{self.settings.domain}"),
                    path=str(cookie.get("path") or "/"),
                )
            except Exception:
                continue
        anon = next(
            (c for c in self._cookies if c.get("name") == "anon_id" and "www.vinted" in str(c.get("domain", ""))),
            None,
        ) or next((c for c in self._cookies if c.get("name") == "anon_id"), None)
        self._anon_id = str(anon.get("value", "")) if anon else ""
        session.headers.update({
            "Accept": "application/json, text/plain, */*, image/webp",
            "Accept-Language": f"{self.settings.locale},{self.settings.locale.split('-')[0]};q=0.9,en;q=0.8",
            "Locale": self.settings.locale,
            "X-CSRF-Token": CSRF_TOKEN,
            "X-Anon-Id": self._anon_id,
            "Origin": self.web,
            "Referer": f"{self.web}/",
        })
        self._http = session

    def _maybe_reload_session(self) -> None:
        """Adopt a session file replaced by the import helper while running."""
        current = self._session_file_mtime()
        if current != self._session_mtime_ns:
            self.reload_session()

    def _require_session(self) -> cffi.Session:
        if self._http is None or not self.logged_in:
            raise SessionMissing()
        return self._http

    def _jwt_expiry(self, cookie_name: str) -> float | None:
        token = next((c.get("value") for c in self._cookies if c.get("name") == cookie_name), None)
        if not token or "." not in str(token):
            return None
        try:
            payload = str(token).split(".")[1]
            payload += "=" * (-len(payload) % 4)
            decoded = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
            return float(decoded.get("exp")) if decoded.get("exp") is not None else None
        except Exception:
            return None

    def _access_token_expiry(self) -> float | None:
        return self._jwt_expiry("access_token_web")

    def _refresh_token_expiry(self) -> float | None:
        return self._jwt_expiry("refresh_token_web")

    def _access_token_value(self) -> str | None:
        return next((str(c.get("value")) for c in self._cookies if c.get("name") == "access_token_web" and c.get("value") is not None), None)

    def _ensure_access_token(self) -> None:
        if not self.auto_refresh:
            return
        expiry = self._access_token_expiry()
        if expiry is not None and expiry - time.time() > 60:
            return
        if expiry is None and self._access_token_value() is not None:
            # A malformed or opaque token: leave the first failure to the
            # server, then let a 401 trigger an explicit renewal attempt.
            return
        self.refresh()

    def _persist_session(self) -> None:
        if self._http is None:
            return
        records: list[dict[str, Any]] = []
        try:
            jar = list(self._http.cookies.jar)
        except Exception:
            jar = []
        for cookie in jar:
            domain = str(getattr(cookie, "domain", "") or "")
            if "vinted" not in domain:
                continue
            rest = getattr(cookie, "_rest", {}) or {}
            http_only = any(str(k).lower() == "httponly" for k in rest.keys())
            expires = getattr(cookie, "expires", None)
            records.append({
                "name": getattr(cookie, "name", None),
                "value": getattr(cookie, "value", None),
                "domain": domain,
                "path": getattr(cookie, "path", "/") or "/",
                "secure": bool(getattr(cookie, "secure", False)),
                "httpOnly": http_only,
                "expires": expires,
                "sameSite": getattr(cookie, "sameSite", None),
            })
        if not records:
            return
        source = self._session_source or "refresh"
        payload = {
            "domain": self.settings.domain,
            "cookies": [r for r in records if r.get("name") and r.get("value") is not None],
            "updated_at": datetime.now(UTC).isoformat(),
            "source": source,
        }
        target = self.settings.session_file
        # The refresh lock is held by the caller; secure_store writes atomically
        # and encrypts with the current Windows user's DPAPI key.
        secure_store.write_json(target, payload, protect=True)
        with self._session_lock:
            self._cookies = payload["cookies"]
            self._session_source = source
            self._session_updated_at = payload["updated_at"]
            self._session_mtime_ns = self._session_file_mtime()
            self._session_error = None
            self._me_cache = None
            self._health = None
        anon = next((c.get("value") for c in self._cookies if c.get("name") == "anon_id"), None)
        if anon:
            self._anon_id = str(anon)
            if self._http is not None:
                self._http.headers["X-Anon-Id"] = self._anon_id

    def _pace(self) -> None:
        with self._pace_lock:
            now = time.monotonic()
            wait = self._last_request + self.settings.rate_pace - now
            self._last_request = max(now, self._last_request + self.settings.rate_pace)
        if wait > 0:
            time.sleep(wait)

    def _url(self, base: str, path: str) -> str:
        if path.startswith("http"):
            return path
        root = {"core": self.core, "edge": self.edge, "web": self.web}.get(base, base.rstrip("/"))
        return root + (path if path.startswith("/") else "/" + path)

    # -- transport -----------------------------------------------------------

    def _decode(self, response: Any, *, want_json: bool, method: str, url: str) -> VintedResponse:
        text = response.text
        content_type = (response.headers.get("content-type") or "").lower()
        data: Any = None
        parsed = False
        if "json" in content_type or text[:1] in ("{", "["):
            try:
                data = json.loads(text)
                parsed = True
            except ValueError:
                parsed = False
        looks_html = "html" in content_type or text.lstrip()[:1] == "<"
        if response.status_code == 403:
            # A JSON/empty 403 is a Vinted denial, not an unknown gateway
            # outcome. It must fail the job and must never be retried as if the
            # listing might exist. A 403 HTML page is the anti-bot layer.
            if looks_html:
                raise AntiBotBlocked()
            kind = "JSON" if parsed else ("empty" if not text.strip() else "non-JSON")
            code = data.get("code") if isinstance(data, dict) else None
            detail = f"{kind} response"
            if type(code) is int and 0 <= code <= 999999:
                detail += f", service code {code}"
            if isinstance(data, dict) and isinstance(data.get("errors"), list):
                detail += f", {len(data['errors'])} field errors"
            raise VintiredProblem(
                code="vinted_forbidden",
                message=f"Vinted refused {method} (HTTP 403). Check your account and wardrobe before retrying.",
                status_code=403,
                retryable=False,
                outcome_uncertain=False,
                issues=[{"code": "upstream_403", "message": detail}],
            )
        if want_json and not parsed:
            if response.status_code == 401:
                if looks_html:
                    raise AntiBotBlocked()
                raise SessionExpired()
            if response.status_code >= 400:
                raise VintedAPIError(
                    f"Vinted returned HTTP {response.status_code} for {method} {url}.",
                    status_code=response.status_code,
                    code="http_error",
                )
            if looks_html:
                raise AntiBotBlocked(
                    "Vinted returned an HTML page where JSON was expected. Refresh the browser session and its anti-bot cookies."
                )
            raise VintedAPIError(f"Vinted did not return JSON for {method} {url}.", status_code=502)
        if response.status_code == 401:
            if looks_html:
                raise AntiBotBlocked()
            raise SessionExpired()
        if response.status_code >= 400:
            message = None
            code = None
            issues = []
            if isinstance(data, dict):
                code = data.get("code")
                message = data.get("message") or data.get("error")
                if isinstance(data.get("errors"), list):
                    for error in data["errors"]:
                        if not isinstance(error, dict):
                            continue
                        field = str(error.get("field", "") or "")
                        # Never persist the submitted value or the raw error
                        # object. The field pointer and Vinted's own message or
                        # message_code are enough to act on the failure.
                        detail = error.get("message") or error.get("message_code")
                        if not detail:
                            detail = "Vinted rejected this field." if field else "Vinted rejected the request."
                        issues.append({"field": field, "message": str(detail), "code": "vinted"})
            if response.status_code == 404:
                raise NotFound(f"Vinted {method} {url}")
            raise VintedAPIError(
                message or f"Vinted returned HTTP {response.status_code} for {method} {url}.",
                status_code=response.status_code if 400 <= response.status_code < 500 else 502,
                api_code=code,
                issues=issues,
                retryable=response.status_code in (429, 502, 503, 504),
            )
        if isinstance(data, dict):
            code = data.get("code")
            if isinstance(code, int) and code != 0:
                message = data.get("message") or "Vinted rejected the request."
                raise VintedAPIError(message, status_code=422, api_code=code)
            if isinstance(code, str) and code not in ("0", "ok", "OK", "") and data.get("message"):
                raise VintedAPIError(str(data.get("message")), status_code=422, api_code=code)
        return VintedResponse(
            status=response.status_code,
            data=data,
            text=text,
            headers=dict(response.headers),
            content_type=content_type,
            url=url,
        )

    def request(
        self,
        method: str,
        base: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        multipart: Any = None,
        headers: dict[str, str] | None = None,
        want_json: bool = True,
        accept: str | None = None,
        retry_auth: bool = True,
    ) -> VintedResponse:
        self._maybe_reload_session()
        session = self._require_session()
        if not str(path).endswith("/web/api/auth/refresh"):
            self._ensure_access_token()
        url = self._url(base, path)
        method = method.upper()
        safe = method == "GET"
        failed_access = self._access_token_value()
        if accept:
            headers = {**(headers or {}), "Accept": accept}
        last_error: Exception | None = None
        for attempt in range(MAX_RETRIES + 1):
            self._pace()
            try:
                response = session.request(
                    method,
                    url,
                    params=_clean_params(params),
                    json=json_body,
                    multipart=multipart,
                    headers=headers,
                    timeout=30,
                )
            except Exception as exc:
                last_error = exc
                if safe and attempt < MAX_RETRIES:
                    time.sleep(min(8.0, 0.5 * 2**attempt + random.random()))
                    continue
                if safe:
                    raise VintedAPIError(f"Network error calling {method} {url}: {exc}", status_code=503, retryable=True) from exc
                raise WriteOutcomeUnknown(f"{method} {url} may have reached Vinted: {exc}") from exc
            if safe and response.status_code in RETRYABLE_STATUSES and attempt < MAX_RETRIES:
                retry_after = response.headers.get("retry-after")
                try:
                    delay = float(retry_after) if retry_after else min(8.0, 0.5 * 2**attempt + random.random())
                except ValueError:
                    delay = min(8.0, 0.5 * 2**attempt + random.random())
                time.sleep(min(delay, 30.0))
                continue
            if response.status_code == 401 and retry_auth and self.auto_refresh:
                content_type = str(response.headers.get("content-type") or "").lower()
                text = str(getattr(response, "text", "") or "")
                if "html" not in content_type and text.lstrip()[:1] != "<":
                    self._renew_after_unauthorized(failed_access)
                    if safe:
                        return self.request(
                            method,
                            base,
                            path,
                            params=params,
                            json_body=json_body,
                            multipart=multipart,
                            headers=headers,
                            want_json=want_json,
                            accept=accept,
                            retry_auth=False,
                        )
                    # A write can have been rejected before Vinted applied it.
                    # Renew the session but never replay the write automatically.
                    raise SessionExpired(
                        "Vinted rejected the write with HTTP 401. The session was renewed; "
                        "check inventory and retry explicitly if needed."
                    )
            return self._decode(response, want_json=want_json, method=method, url=url)
        if last_error:
            raise VintedAPIError(f"Network error calling {method} {url}: {last_error}", status_code=503, retryable=True)
        raise VintedAPIError(f"Could not call {method} {url}.", status_code=503, retryable=True)

    def _json(self, method: str, base: str, path: str, **kwargs: Any) -> Any:
        return self.request(method, base, path, **kwargs).data

    def _html(self, path: str, *, query: dict[str, Any] | None = None) -> str:
        return self.request(
            "GET", "web", path, params=query, want_json=False,
            accept="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        ).text

    # -- account -------------------------------------------------------------

    def me(self, fresh: bool = False) -> dict[str, Any]:
        if self._me_cache is None or fresh:
            data = self._json("GET", "core", "/users/current")
            self._me_cache = data.get("user") or {}
        return self._me_cache

    def my_id(self) -> int:
        return int(self.me()["id"])

    def user(self, user_id: int) -> dict[str, Any]:
        data = self._json("GET", "core", f"/users/{int(user_id)}")
        return data.get("user") or {}

    def item_draft(self, item_id: int) -> dict[str, Any]:
        data = self._json("GET", "core", f"/item_upload/items/{int(item_id)}")
        return data.get("item") or {}

    def item_page(self, item_id: int) -> dict[str, Any]:
        from .parsers import item_details_from_page

        html = self._html(f"/items/{int(item_id)}")
        return item_details_from_page(html, int(item_id))

    def shipping_details(self, item_id: int) -> Any:
        return self._json("GET", "core", f"/items/{int(item_id)}/shipping_details")

    # -- wardrobe / catalogue -------------------------------------------------

    def wardrobe(self, user_id: int | None = None, *, page: int = 1, per_page: int = 96, order: str = "newest_first") -> dict[str, Any]:
        uid = int(user_id) if user_id is not None else self.my_id()
        return self._json("GET", "core", f"/wardrobe/{uid}/items", params={"page": page, "per_page": per_page, "order": order})

    def all_wardrobe(self, user_id: int | None = None) -> list[dict[str, Any]]:
        uid = int(user_id) if user_id is not None else self.my_id()
        items: list[dict[str, Any]] = []
        page = 1
        while True:
            data = self.wardrobe(uid, page=page, per_page=96)
            batch = data.get("items") or []
            items.extend(batch)
            pagination = data.get("pagination") or {}
            total_pages = int(pagination.get("total_pages") or page)
            if not batch or page >= total_pages:
                break
            page += 1
        return items

    def search(
        self,
        text: str = "",
        *,
        page: int = 1,
        per_page: int = 24,
        order: str = "relevance",
        price_from: float | None = None,
        price_to: float | None = None,
        currency: str = "EUR",
        catalog_ids: list[int] | None = None,
        brand_ids: list[int] | None = None,
        conditions: list[int] | None = None,
        size_ids: list[int] | None = None,
        color_ids: list[int] | None = None,
        material_ids: list[int] | None = None,
        attributes: dict[str, list[int]] | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "search_text": text,
            "page": page,
            "per_page": per_page,
            "order": order,
            "price_from": price_from,
            "price_to": price_to,
            "currency": currency if (price_from is not None or price_to is not None) else None,
        }
        resolved: dict[str, list[int]] = dict(attributes or {})
        if catalog_ids:
            resolved["catalog"] = catalog_ids
        if brand_ids:
            resolved["brand"] = brand_ids
        if conditions:
            resolved["status"] = conditions
        if size_ids:
            resolved["size"] = size_ids
        if color_ids:
            resolved["color"] = color_ids
        if material_ids:
            resolved["material"] = material_ids
        for code, ids in resolved.items():
            if ids:
                params[f"attribute_ids[{code}]"] = ",".join(str(i) for i in ids)
        return self._json("GET", "edge", "/svc-catalogue/items", params=params)

    def filters(self, text: str = "", catalog_ids: list[int] | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"search_text": text}
        if catalog_ids:
            params["attribute_ids[catalog]"] = ",".join(str(c) for c in catalog_ids)
        return self._json("GET", "edge", "/svc-filters/filters", params=params)

    def suggestions(self, text: str) -> dict[str, Any]:
        return self._json("GET", "edge", "/search-bar/v2/suggestions", params={"search_text": text})

    def categories_payload(self) -> dict[str, Any]:
        return self._json("GET", "core", "/item_upload/catalogs")

    def category_search(self, keyword: str) -> list[int]:
        data = self._json("GET", "core", "/item_upload/catalogs/search", params={"keyword": keyword})
        return [int(i) for i in data.get("catalog_ids") or []]

    def upload_attributes(self, category_id: int) -> list[dict[str, Any]]:
        data = self._json(
            "POST", "core", "/item_upload/attributes",
            json_body={"attributes": [{"code": "category", "value": [int(category_id)]}]},
        )
        return data.get("attributes") or []

    def brands(self, keyword: str, category_id: int | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"keyword": keyword}
        if category_id is not None:
            params["category_id"] = int(category_id)
        return self._json("GET", "core", "/item_upload/brands", params=params).get("brands") or []

    def colors(self) -> list[dict[str, Any]]:
        return self._json("GET", "core", "/item_upload/colors").get("colors") or []

    def package_sizes(self, category_id: int) -> Any:
        return self._json(
            "GET", "edge",
            f"/shipping-estimation/external/catalogs/{int(category_id)}/package_sizes",
            params={"upload_session_id": str(uuid.uuid4())},
        )

    # -- inbox ---------------------------------------------------------------

    def inbox(self, *, page: int = 1, per_page: int = 20, filters: str | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "per_page": per_page}
        if filters:
            params["filters"] = filters
        return self._json("GET", "edge", "/messaging/main/inbox", params=params)

    def conversation(self, conversation_id: str) -> dict[str, Any]:
        return self._json("GET", "edge", f"/messaging/main/conversations/{conversation_id}")

    def unread_messages(self) -> Any:
        return self._json("GET", "edge", "/messaging/main/users/unread_count")

    def start_conversation(self, item_id: int, seller_id: int) -> dict[str, Any]:
        return self._json(
            "POST", "edge", "/messaging/main/inquiries",
            json_body={"item_ids": [str(int(item_id))], "receiver_id": str(int(seller_id))},
        )

    def reply(self, conversation_id: str, text: str, photo_temp_uuids: list[str] | None = None) -> Any:
        payload = {
            "content": text or None,
            "is_personal_data_sharing_check_skipped": False,
            "photo_temp_uuids": photo_temp_uuids or None,
        }
        return self._json("POST", "edge", f"/messaging/main/conversations/{conversation_id}/replies", json_body=payload)

    def mark_read(self, conversation_id: str) -> Any:
        return self._json("POST", "edge", f"/messaging/main/conversations/{conversation_id}/mark_as_read")

    def delete_message(self, conversation_id: str, message_id: str) -> Any:
        return self._json("DELETE", "edge", f"/messaging/main/conversations/{conversation_id}/replies/{message_id}")

    def delete_conversation(self, conversation_id: str) -> Any:
        return self._json("DELETE", "edge", f"/messaging/main/conversations/{conversation_id}")

    # -- offers --------------------------------------------------------------

    def offer_constraints(self, item_id: int, price: float, seller_id: int, currency: str = "EUR") -> Any:
        return self._json(
            "POST", "core", "/offers/request_options",
            json_body={
                "price": {"amount": minor_to_vinted(int(round(price * 100))), "currency_code": currency},
                "item_ids": [int(item_id)],
                "seller_id": int(seller_id),
            },
        )

    def send_offer(self, transaction_id: int, price_minor: int, currency: str = "EUR") -> Any:
        return self._json(
            "POST", "core", f"/transactions/{int(transaction_id)}/offer_requests",
            json_body={"offer_request": {"price": minor_to_vinted(price_minor), "currency": currency}},
        )

    def respond_offer(self, transaction_id: int, offer_request_id: int, accept: bool) -> Any:
        action = "accept" if accept else "reject"
        return self._json("PUT", "core", f"/transactions/{int(transaction_id)}/offer_requests/{int(offer_request_id)}/{action}")

    def seller_offer(self, transaction_id: int, price_minor: int, currency: str = "EUR") -> Any:
        return self._json(
            "POST", "core", f"/transactions/{int(transaction_id)}/offers",
            json_body={"offer": {"price": minor_to_vinted(price_minor), "currency": currency}},
        )

    def reserve(self, transaction_id: int, reserved: bool) -> Any:
        return self._json("PUT", "core", f"/transactions/{int(transaction_id)}/reservation", json_body={"reserved": bool(reserved)})

    # -- notifications / wallet ----------------------------------------------

    def notifications(self, *, page: int = 1, per_page: int = 20) -> dict[str, Any]:
        return self._json("GET", "edge", "/inbox-notifications/v1/notifications", params={"page": page, "per_page": per_page})

    def notifications_unread(self) -> Any:
        return self._json("GET", "edge", "/inbox-notifications/v1/notifications/unread_count")

    def mark_notification_read(self, notification_id: str) -> Any:
        return self._json("POST", "edge", f"/inbox-notifications/v1/notifications/{notification_id}/read")

    def wallet(self) -> Any:
        return self._json("GET", "edge", "/ledger/wallet/balance")

    # -- items / upload ------------------------------------------------------

    def upload_photo(self, path: str | Path, temp_uuid: str, photo_type: str = "item") -> dict[str, Any]:
        path = Path(path)
        if not path.is_file():
            raise VintedAPIError(f"Photo not found: {path}", status_code=400)
        mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"
        mp = CurlMime()
        mp.addpart(name="photo[type]", data=photo_type.encode())
        if photo_type == "item":
            mp.addpart(name="photo[temp_uuid]", data=temp_uuid.encode())
        mp.addpart(name="photo[file]", content_type=mime, filename=path.name, local_path=str(path))
        try:
            data = self._json("POST", "core", "/photos", multipart=mp)
        except Exception:
            raise
        finally:
            mp.close()
        if not isinstance(data, dict) or not data.get("id"):
            raise VintedAPIError("Vinted did not return a photo id.", status_code=502)
        return data

    def delete_item(self, item_id: int) -> Any:
        return self._json("POST", "core", f"/items/{int(item_id)}/delete")

    def set_hidden(self, item_id: int, hidden: bool) -> Any:
        return self._json("PUT", "core", f"/items/{int(item_id)}/is_hidden", json_body={"is_hidden": bool(hidden)})

    @staticmethod
    def _upload_item(item: dict[str, Any]) -> dict[str, Any]:
        """Vinted's item write body uses a decimal price string, not the read model."""
        price = item.get("price")
        if isinstance(price, dict):
            amount = price.get("amount")
            if amount is None:
                raise VintedAPIError("The listing price is missing.", status_code=422)
            return {**item, "price": str(amount)}
        if price is not None:
            return {**item, "price": str(price)}
        return item

    def create_listing(self, item: dict[str, Any], upload_session_id: str) -> dict[str, Any]:
        return self._json(
            "POST", "core", "/item_upload/items",
            json_body={"item": self._upload_item(item), "push_up": False, "parcel": None, "upload_session_id": upload_session_id},
            headers={"X-Upload-Form": "true"},
        )

    def save_draft(self, item: dict[str, Any], upload_session_id: str) -> dict[str, Any]:
        return self._json(
            "POST", "core", "/item_upload/drafts",
            json_body={"draft": self._upload_item(item), "parcel": None, "upload_session_id": upload_session_id},
        )

    def complete_draft(self, draft_id: int, item: dict[str, Any], upload_session_id: str) -> dict[str, Any]:
        return self._json(
            "POST", "core", f"/item_upload/drafts/{int(draft_id)}/completion",
            json_body={"draft": self._upload_item(item), "push_up": False, "parcel": None, "upload_session_id": upload_session_id},
        )

    def update_listing(self, item_id: int, item: dict[str, Any], upload_session_id: str) -> dict[str, Any]:
        return self._json(
            "PUT", "core", f"/item_upload/items/{int(item_id)}",
            json_body={"item": self._upload_item(item), "push_up": False, "parcel": None, "upload_session_id": upload_session_id},
            headers={"X-Upload-Form": "true"},
        )

    def delete_draft(self, draft_id: int) -> Any:
        return self._json("DELETE", "core", f"/item_upload/drafts/{int(draft_id)}")

    # -- orders / labels -----------------------------------------------------

    def orders_page(self, kind: str = "sold") -> tuple[str, list[dict[str, Any]]]:
        order_type = "bought" if kind in ("purchased", "bought") else "sold"
        html = self._html("/my_orders", query={"order_type": order_type})
        return html, parse_orders_page(html)

    def shipment(self, order_id: int | str) -> dict[str, Any]:
        return self._json("GET", "core", f"/escrow_orders/{order_id}/shipment")

    def label_options(self, shipment_id: int | str) -> dict[str, Any]:
        return self._json("GET", "core", f"/shipments/{shipment_id}/label_options")

    def shipment_label_url(self, shipment_id: int | str) -> Any:
        return self._json("GET", "core", f"/shipments/{shipment_id}/label_url")

    def generate_shipment_label(self, order_id: int | str, label_type: str = "printable") -> Any:
        return self._json(
            "POST", "edge",
            f"/escrow-order-fulfilment/app/v1/escrow_orders/{order_id}/shipment/order",
            json_body={
                "pick_up_date": None,
                "drop_off_type": "point",
                "reusable_package_selected": False,
                "label_type": label_type,
            },
        )

    def fetch_url(self, url: str) -> tuple[bytes, str]:
        session = self._require_session()
        response = session.get(url, timeout=60)
        if response.status_code == 401:
            raise SessionExpired()
        if response.status_code == 403:
            raise VintiredProblem(
                code="vinted_forbidden",
                message="Vinted refused the file download (HTTP 403).",
                status_code=403,
                retryable=False,
                outcome_uncertain=False,
            )
        if response.status_code >= 400:
            raise VintedAPIError(f"Could not download {url}: HTTP {response.status_code}", status_code=502)
        return response.content, (response.headers.get("content-type") or "application/octet-stream").lower()

    def tracking(self, order_id: int | str) -> Any:
        try:
            return self._json("GET", "edge", f"/escrow-order-fulfilment/app/v1/escrow_orders/{order_id}/shipment_journey")
        except NotFound:
            return {"events": []}
        except VintedAPIError as exc:
            if exc.status_code == 404:
                return {"events": []}
            raise

    # -- upload body helpers -------------------------------------------------

    @staticmethod
    def assigned_photos(photo_ids: list[int], existing: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        by_id = {int(p.get("id")): p for p in existing or [] if p.get("id") is not None}
        out: list[dict[str, Any]] = []
        for pid in photo_ids:
            old = by_id.get(int(pid), {})
            orientation = 0
            hr = old.get("high_resolution") or {}
            if isinstance(hr, dict) and hr.get("orientation") is not None:
                try:
                    orientation = int(hr["orientation"])
                except (TypeError, ValueError):
                    orientation = 0
            out.append({
                "id": int(pid),
                "orientation": orientation,
                "ai_detected": False,
                "digital_source_type": [],
                "c2pa_read_error": "other",
            })
        return out

    def build_item(
        self,
        *,
        title: str,
        description: str,
        price_minor: int,
        category_id: int,
        attributes: dict[str, Any] | None,
        photo_ids: list[int],
        upload_session_id: str,
        currency: str = "EUR",
        observed_photos: list[dict[str, Any]] | None = None,
        item_id: int | None = None,
    ) -> dict[str, Any]:
        parsed = attr.parse_vinted_attributes(attributes)
        item_attributes = attr.item_attributes_from_api(attributes)
        item: dict[str, Any] = {
            "id": item_id,
            "currency": currency,
            "temp_uuid": upload_session_id,
            "title": title,
            "description": description,
            "brand_id": parsed["brandId"],
            "brand": parsed["brand"] or "",
            "catalog_id": int(category_id),
            "isbn": None,
            "ai_photo": False,
            "price": {"amount": minor_to_vinted(price_minor), "currency_code": currency},
            "package_size_id": parsed["packageSizeId"],
            "shipment_prices": {"domestic": None, "international": None},
            "color_ids": parsed["colorIds"],
            "assigned_photos": self.assigned_photos(photo_ids, observed_photos),
            "measurement_length": None,
            "measurement_width": None,
            "item_attributes": item_attributes,
            "manufacturer": None,
            "manufacturer_labelling": None,
        }
        if parsed["sizeId"] is not None:
            item["size_id"] = parsed["sizeId"]
        return item

    def _existing_photos(self, item: dict[str, Any]) -> list[int]:
        return [int(p["id"]) for p in item.get("photos") or [] if p.get("id") is not None]

    def build_item_from_draft(self, current: dict[str, Any], *, photo_ids: list[int] | None = None,
                              upload_session_id: str | None = None, **changes: Any) -> dict[str, Any]:
        attrs = attr.from_vinted_draft(current)
        if "attributes" in changes:
            attrs = changes["attributes"] or {}
        photos = photo_ids if photo_ids is not None else self._existing_photos(current)
        price_minor = None
        if "price_minor" in changes:
            price_minor = int(changes["price_minor"])
        else:
            price = current.get("price")
            if isinstance(price, dict):
                converted = price_to_minor(price)
                price_minor = converted[0] if converted else 0
            elif price is not None:
                converted = price_to_minor(price)
                price_minor = converted[0] if converted else 0
            else:
                price_minor = 0
        currency = (current.get("price") or {}).get("currency_code", "EUR") if isinstance(current.get("price"), dict) else current.get("currency", "EUR")
        return self.build_item(
            title=changes.get("title", current.get("title") or ""),
            description=changes.get("description", current.get("description") or ""),
            price_minor=price_minor or 0,
            category_id=int(changes.get("category_id", current.get("catalog_id"))),
            attributes=attrs,
            photo_ids=photos,
            upload_session_id=upload_session_id or str(uuid.uuid4()),
            currency=currency or "EUR",
            observed_photos=current.get("photos") or [],
            item_id=int(current["id"]) if current.get("id") is not None else None,
        )

    def _renew_after_unauthorized(self, failed_access: str | None) -> None:
        if not self.auto_refresh:
            raise SessionExpired()
        self.refresh(force=True, expected_access=failed_access)

    def refresh(self, force: bool = False, *, expected_access: str | None = None) -> bool:
        """Rotate the Vinted session and keep the rotated cookies on disk.

        Vinted refresh tokens are single-use. The in-process lock plus a
        cross-process lock prevent two API/helper instances from replaying the
        same token. The session file is re-read under the lock so an import or
        another process's successful rotation is adopted instead of overwritten.
        Transient network/5xx failures are not reported as a revoked session.
        """
        with self._refresh_lock:
            try:
                with session_lock(self.settings.session_file):
                    self._maybe_reload_session()
                    current_access = self._access_token_value()
                    if (
                        expected_access is not None
                        and current_access is not None
                        and current_access != expected_access
                    ):
                        expiry = self._access_token_expiry()
                        if expiry is None or expiry - time.time() > 30:
                            return True
                    if not force:
                        expiry = self._access_token_expiry()
                        if expiry is not None and expiry - time.time() > 60:
                            return True
                    if not any(c.get("name") == "refresh_token_web" for c in self._cookies):
                        raise SessionExpired(
                            "The Vinted session has no refresh token. Connect Vinted again."
                        )
                    session = self._http
                    if session is None:
                        raise SessionExpired()
                    self._pace()
                    try:
                        response = session.post(
                            f"{self.web}/web/api/auth/refresh",
                            headers={"Accept": "application/json, text/plain, */*"},
                            timeout=30,
                        )
                    except Exception as exc:
                        raise VintedAPIError(
                            "Vinted could not be reached while renewing the session. The stored session is unchanged; retry shortly.",
                            status_code=503,
                            retryable=True,
                        ) from exc
                    status = int(response.status_code)
                    content_type = str(response.headers.get("content-type") or "").lower()
                    text = str(getattr(response, "text", "") or "")
                    looks_html = "html" in content_type or text.lstrip()[:1] == "<"
                    if 200 <= status < 300:
                        before = current_access
                        self._persist_session()
                        after = self._access_token_value()
                        expiry = self._access_token_expiry()
                        if after is not None and (
                            after != before or (expiry is not None and expiry - time.time() > 60)
                        ):
                            return True
                        raise VintedAPIError(
                            "Vinted accepted the renewal request but did not return a usable session. The stored session was not replaced.",
                            status_code=502,
                            retryable=True,
                        )
                    if status == 403 and looks_html:
                        raise AntiBotBlocked()
                    if status in (400, 401, 403, 404):
                        raise SessionExpired(
                            "Vinted rejected the stored session while renewing it. Connect Vinted again."
                        )
                    if status == 429 or status >= 500:
                        raise VintedAPIError(
                            f"Vinted could not renew the session (HTTP {status}). The stored session is unchanged; retry shortly.",
                            status_code=status,
                            retryable=True,
                        )
                    raise VintedAPIError(
                        f"Vinted returned an unexpected HTTP {status} while renewing the session.",
                        status_code=502,
                        retryable=True,
                    )
            except TimeoutError as exc:
                raise VintedAPIError(
                    "Another process is renewing the Vinted session. Retry shortly.",
                    status_code=503,
                    retryable=True,
                ) from exc

    def maybe_maintain_session(self) -> bool:
        """Renew before the refresh token itself expires while the API runs.

        At most one request is made per ~6-7 days in normal operation. A revoked
        session is cached as expired and not retried by this background path.
        """
        if not self.auto_refresh or not self.logged_in or self._session_error:
            return False
        cached = self._health
        if cached and cached.get("state") in ("expired", "disconnected"):
            return False
        expiry = self._refresh_token_expiry()
        if expiry is None or expiry - time.time() > 36 * 3600:
            return False
        try:
            return self.refresh(force=True)
        except SessionExpired:
            with self._health_lock:
                self._health = {
                    "state": "expired",
                    "reason": "expired: The stored session was rejected while renewing. Connect Vinted again.",
                    "checkedAt": datetime.now(UTC).isoformat(),
                    "verifiedAt": None,
                    "source": self._session_source,
                    "refreshable": False,
                    "_next_check": float("inf"),
                }
            return False
        except VintiredProblem:
            return False

    def verify_connection(self, force: bool = False) -> dict[str, Any]:
        """Return a cached, live-verified connection state.

        A connected result is based on an actual /users/current response, never
        on mirrored inventory. A positive result is reused for a short TTL so
        desktop polling does not create an authentication request per poll.
        Expired results stay cached until the session file changes; a reconnect
        writes a new file and clears this cache.
        """
        self._maybe_reload_session()
        with self._health_lock:
            now_mono = time.monotonic()
            cached = self._health
            if not force and cached is not None and now_mono < cached.get("_next_check", 0):
                return {k: v for k, v in cached.items() if not k.startswith("_")}
            checked = datetime.now(UTC).isoformat()
            ttl = max(5, int(self.settings.account_verify_seconds))
            if self._session_error:
                result: dict[str, Any] = {
                    "state": "needs_attention",
                    "reason": f"invalid_session: {self._session_error}",
                    "checkedAt": checked,
                    "verifiedAt": None,
                    "source": self._session_source,
                    "refreshable": bool(self._cookies),
                    "_next_check": now_mono + 30,
                }
                self._health = result
                return {k: v for k, v in result.items() if not k.startswith("_")}
            if not self.logged_in:
                result = {
                    "state": "disconnected",
                    "reason": "disconnected: No Vinted session is connected.",
                    "checkedAt": checked,
                    "verifiedAt": None,
                    "source": self._session_source,
                    "refreshable": any(c.get("name") == "refresh_token_web" for c in self._cookies),
                    "_next_check": now_mono + ttl,
                }
                self._health = result
                return {k: v for k, v in result.items() if not k.startswith("_")}
            try:
                me = self.me(fresh=True)
            except SessionMissing:
                result = {
                    "state": "disconnected",
                    "reason": "disconnected: No Vinted session is connected.",
                    "checkedAt": checked,
                    "verifiedAt": None,
                    "source": self._session_source,
                    "refreshable": False,
                    "_next_check": now_mono + ttl,
                }
            except SessionExpired:
                self._health_failures = 0
                result = {
                    "state": "expired",
                    "reason": "expired: Vinted rejected the stored session. Connect Vinted to create a fresh API-owned session.",
                    "checkedAt": checked,
                    "verifiedAt": None,
                    "source": self._session_source,
                    "refreshable": any(c.get("name") == "refresh_token_web" for c in self._cookies),
                    "_next_check": float("inf"),
                }
            except AntiBotBlocked as exc:
                self._health_failures += 1
                result = {
                    "state": "needs_attention",
                    "reason": f"verification_required: {exc.message}",
                    "checkedAt": checked,
                    "verifiedAt": None,
                    "source": self._session_source,
                    "refreshable": bool(self._cookies),
                    "_next_check": now_mono + min(300, max(60, 30 * self._health_failures)),
                }
            except VintiredProblem as exc:
                self._health_failures += 1
                delay = min(120, 5 * (2 ** min(5, self._health_failures - 1)))
                result = {
                    "state": "needs_attention",
                    "reason": f"temporarily_unavailable: {exc.message}",
                    "checkedAt": checked,
                    "verifiedAt": None,
                    "source": self._session_source,
                    "refreshable": bool(self._cookies),
                    "_next_check": now_mono + delay,
                }
            else:
                self._health_failures = 0
                result = {
                    "state": "connected",
                    "reason": f"connected: Vinted session verified at {checked}.",
                    "checkedAt": checked,
                    "verifiedAt": checked,
                    "source": self._session_source,
                    "refreshable": any(c.get("name") == "refresh_token_web" for c in self._cookies),
                    "user": me,
                    "_next_check": now_mono + ttl,
                }
            self._health = result
            return {k: v for k, v in result.items() if not k.startswith("_")}

    def auth_status(self) -> dict[str, Any]:
        access = next((c for c in self._cookies if c.get("name") == "access_token_web"), None)
        return {
            "loggedIn": bool(self.logged_in),
            "hasAccessToken": bool(access),
            "cookieCount": len(self._cookies),
            "expiresAt": access.get("expires") if access else None,
            "canRefresh": any(c.get("name") == "refresh_token_web" for c in self._cookies),
            "source": self._session_source,
            "updatedAt": self._session_updated_at,
            "sessionError": self._session_error,
        }
