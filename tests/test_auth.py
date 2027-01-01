"""Offline tests for persistent Vinted authentication. No live Vinted calls."""
from __future__ import annotations

import base64
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from vintired_api import secure_store
from vintired_api.config import settings
from vintired_api.errors import SessionExpired, VintedAPIError, VintiredProblem
from vintired_api.service import VintiredService
from vintired_api.session_import import normalize_cookies, verify_and_store
from vintired_api.vinted import VintedClient


def make_jwt(exp: float, *, iat: float | None = None) -> str:
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    return part({"alg": "none", "typ": "JWT"}) + "." + part({
        "iat": int(iat or time.time()),
        "exp": int(exp),
    }) + ".offline"


def auth_cookies(*, access_exp: float | None = None, refresh_exp: float | None = None):
    now = time.time()
    access = make_jwt(access_exp if access_exp is not None else now + 3600, iat=now)
    refresh = make_jwt(refresh_exp if refresh_exp is not None else now + 7 * 86400, iat=now)
    return [
        {"name": "access_token_web", "value": access, "domain": ".vinted.it", "path": "/"},
        {"name": "refresh_token_web", "value": refresh, "domain": ".vinted.it", "path": "/"},
        {"name": "_vinted_fr_session", "value": "offline-session", "domain": ".vinted.it", "path": "/"},
    ]


class Response:
    def __init__(self, status, data=None, *, text=None, content_type="application/json"):
        self.status_code = status
        self.headers = {"content-type": content_type}
        self.text = text if text is not None else json.dumps(data or {})


class FakeSession:
    def __init__(self, access: str, refresh: str, *, valid: bool = True):
        self.lock = threading.Lock()
        self.valid = valid
        self.access = access
        self.refresh = refresh
        self.refresh_calls = 0
        self.get_calls = 0
        self.write_calls = 0
        self.network_error = False
        self.refresh_network_error = False
        self.refresh_fail = False
        self.refresh_delay = 0.0
        self.cookies = SimpleNamespace(jar=[])
        self._set_jar(access, refresh)

    def _set_jar(self, access, refresh):
        self.access, self.refresh = access, refresh
        self.cookies.jar = [
            SimpleNamespace(name=name, value=value, domain=".vinted.it", path="/", secure=True,
                            _rest={}, expires=None, sameSite=None)
            for name, value in (
                ("access_token_web", access),
                ("refresh_token_web", refresh),
                ("_vinted_fr_session", "offline-session"),
            )
        ]

    def request(self, method, url, **kwargs):
        with self.lock:
            if method == "GET":
                self.get_calls += 1
                if self.network_error:
                    raise TimeoutError("simulated network outage")
                if not self.valid:
                    return Response(401, {"code": "UNAUTHORIZED", "message": "Authorization failed."})
                return Response(200, {"user": {"id": 1, "login": "offline"}})
            self.write_calls += 1
            if not self.valid:
                return Response(401, {"code": "UNAUTHORIZED", "message": "Authorization failed."})
            return Response(200, {"item": {"id": 777777777}, "code": 0})

    def post(self, url, **kwargs):
        with self.lock:
            self.refresh_calls += 1
            if self.refresh_delay:
                time.sleep(self.refresh_delay)
            if self.refresh_network_error:
                raise TimeoutError("simulated refresh outage")
            if self.refresh_fail:
                return Response(400, text="")
            now = time.time()
            self._set_jar(make_jwt(now + 3600, iat=now), make_jwt(now + 7 * 86400, iat=now))
            self.valid = True
            return Response(200, {"ok": True})


def temp_settings(tmp_path: Path):
    return replace(
        settings,
        root=tmp_path,
        data_dir=tmp_path,
        media_dir=tmp_path / "media",
        session_file=tmp_path / "session.json",
        db_path=tmp_path / "db.sqlite3",
        token_file=tmp_path / "token.txt",
        api_token="test-token",
        auto_refresh=True,
        auto_sync_seconds=0,
        account_verify_seconds=60,
        rate_pace=0.0,
    )


def make_client(tmp_path: Path, *, access_exp=None, refresh_exp=None, valid=True):
    cookies = auth_cookies(access_exp=access_exp, refresh_exp=refresh_exp)
    client = VintedClient(temp_settings(tmp_path))
    fake = FakeSession(cookies[0]["value"], cookies[1]["value"], valid=valid)
    client._http = fake
    client._cookies = cookies
    client._session_mtime_ns = None
    client.auto_refresh = True
    return client, fake


def test_remove_vinted_cookies_preserves_google(tmp_path):
    import sqlite3
    from scripts.import_session import remove_vinted_cookies

    path = tmp_path / "cookies.sqlite"
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE moz_cookies (id INTEGER PRIMARY KEY, host TEXT, name TEXT, value TEXT)"
        )
        connection.executemany(
            "INSERT INTO moz_cookies(host,name,value) VALUES (?,?,?)",
            [
                (".vinted.it", "access_token_web", "vinted-secret"),
                ("www.vinted.it", "_vinted_fr_session", "vinted-session"),
                (".google.com", "SID", "gmail-session"),
                ("accounts.google.com", "AEC", "google-auth"),
            ],
        )
        connection.commit()
    finally:
        connection.close()

    removed = remove_vinted_cookies(path)
    assert removed == 2
    connection = sqlite3.connect(path)
    try:
        hosts = {row[0] for row in connection.execute("SELECT host FROM moz_cookies")}
    finally:
        connection.close()
    assert hosts == {".google.com", "accounts.google.com"}


def test_api_token_is_dpapi_protected(tmp_path, monkeypatch):
    from vintired_api.config import _load_or_create_token

    monkeypatch.delenv("VINTIRED_API_TOKEN", raising=False)
    path = tmp_path / "api-token.txt"
    first = _load_or_create_token(path)
    assert len(first) > 20
    assert secure_store.is_protected(path)
    assert first not in path.read_text(encoding="utf-8")
    assert _load_or_create_token(path) == first

    legacy = tmp_path / "legacy-token.txt"
    legacy.write_text("legacy-token", encoding="utf-8")
    assert _load_or_create_token(legacy) == "legacy-token"
    assert secure_store.is_protected(legacy)


def test_dpapi_round_trip_and_plaintext_compatibility(tmp_path):
    path = tmp_path / "session.json"
    payload = {"domain": "it", "cookies": auth_cookies(), "source": "test"}
    secure_store.write_json(path, payload)
    raw = path.read_text(encoding="utf-8")
    assert secure_store.is_protected(path)
    assert payload["cookies"][0]["value"] not in raw
    assert secure_store.read_json(path) == payload

    plain = tmp_path / "plain.json"
    plain.write_text(json.dumps(payload), encoding="utf-8")
    assert secure_store.read_json(plain) == payload


def test_valid_session_survives_client_restart(tmp_path):
    secure_store.write_json(temp_settings(tmp_path).session_file, {
        "domain": "it",
        "cookies": auth_cookies(),
        "source": "electron",
        "updated_at": "2027-01-01T00:00:00+00:00",
    })
    client = VintedClient(temp_settings(tmp_path))
    assert client.logged_in
    assert {c["name"] for c in client._cookies} >= {"access_token_web", "refresh_token_web"}
    assert client._session_source == "electron"
    client._http = FakeSession(client._access_token_value(), next(
        c["value"] for c in client._cookies if c["name"] == "refresh_token_web"
    ))
    assert client.verify_connection(force=True)["state"] == "connected"


def test_supported_renewal_updates_memory_and_disk(tmp_path):
    client, fake = make_client(tmp_path, access_exp=time.time() - 10)
    old = client._access_token_value()
    me = client.me(fresh=True)
    assert me["login"] == "offline"
    assert fake.refresh_calls == 1
    assert fake.get_calls == 1
    assert client._access_token_value() != old
    stored = secure_store.read_json(temp_settings(tmp_path).session_file)
    assert stored["cookies"][0]["value"] == client._access_token_value()
    assert client._access_token_expiry() > time.time() + 3000


def test_concurrent_requests_share_one_refresh(tmp_path):
    client, fake = make_client(tmp_path, access_exp=time.time() - 10)
    fake.refresh_delay = 0.2
    barrier = threading.Barrier(2)

    def call():
        barrier.wait()
        return client.me(fresh=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: call(), range(2)))
    assert [r["login"] for r in results] == ["offline", "offline"]
    assert fake.refresh_calls == 1
    assert fake.get_calls == 2


def test_401_renews_and_retries_safe_request_once(tmp_path):
    client, fake = make_client(tmp_path, valid=False)
    assert client.me(fresh=True)["login"] == "offline"
    assert fake.get_calls == 2
    assert fake.refresh_calls == 1


def test_write_401_renews_but_never_replays_write(tmp_path):
    client, fake = make_client(tmp_path, valid=False)
    with pytest.raises(SessionExpired):
        client.request("POST", "core", "/item_upload/items", json_body={"item": {}})
    assert fake.write_calls == 1
    assert fake.refresh_calls == 1
    assert fake.get_calls == 0
    assert fake.valid is True


def test_transient_network_failure_is_not_reported_as_expired(tmp_path, monkeypatch):
    monkeypatch.setattr("vintired_api.vinted.time.sleep", lambda _: None)
    client, fake = make_client(tmp_path)
    fake.network_error = True
    health = client.verify_connection(force=True)
    assert health["state"] == "needs_attention"
    assert health["reason"].startswith("temporarily_unavailable:")
    assert fake.get_calls == 4
    assert client.logged_in


def test_refresh_network_failure_is_transient_not_revoked(tmp_path):
    client, fake = make_client(tmp_path, access_exp=time.time() - 10)
    fake.refresh_network_error = True
    health = client.verify_connection(force=True)
    assert health["state"] == "needs_attention"
    assert health["reason"].startswith("temporarily_unavailable:")
    assert fake.refresh_calls == 1
    assert fake.get_calls == 0


def test_revoked_session_is_expired_and_cached_until_file_changes(tmp_path):
    client, fake = make_client(tmp_path, valid=False)
    fake.refresh_fail = True
    first = client.verify_connection(force=True)
    assert first["state"] == "expired"
    assert first["reason"].startswith("expired:")
    assert fake.get_calls == 1
    assert fake.refresh_calls == 1
    second = client.verify_connection()
    assert second["state"] == "expired"
    assert fake.get_calls == 1
    assert fake.refresh_calls == 1


def test_invalid_session_file_is_reported_not_silently_disconnected(tmp_path):
    path = temp_settings(tmp_path).session_file
    path.write_text("{this is not json", encoding="utf-8")
    client = VintedClient(temp_settings(tmp_path))
    health = client.verify_connection(force=True)
    assert health["state"] == "needs_attention"
    assert health["reason"].startswith("invalid_session:")
    assert not client.logged_in


def test_recovery_after_new_session_is_installed(tmp_path):
    client, fake = make_client(tmp_path, valid=False)
    fake.refresh_fail = True
    assert client.verify_connection(force=True)["state"] == "expired"

    secure_store.write_json(temp_settings(tmp_path).session_file, {
        "domain": "it",
        "cookies": auth_cookies(),
        "source": "electron",
    })
    client.reload_session()
    replacement = FakeSession(
        client._access_token_value(),
        next(c["value"] for c in client._cookies if c["name"] == "refresh_token_web"),
    )
    client._http = replacement
    health = client.verify_connection(force=True)
    assert health["state"] == "connected"
    assert health["verifiedAt"] is not None


def test_connected_health_is_cached_across_polls(tmp_path):
    client, fake = make_client(tmp_path)
    assert client.verify_connection()["state"] == "connected"
    assert client.verify_connection()["state"] == "connected"
    assert fake.get_calls == 1
    assert client.verify_connection(force=True)["state"] == "connected"
    assert fake.get_calls == 2


def test_sleep_wake_with_expired_access_renews_on_next_request(tmp_path):
    client, fake = make_client(tmp_path, access_exp=time.time() - 7200)
    assert client.verify_connection(force=True)["state"] == "connected"
    assert fake.refresh_calls == 1
    assert client._access_token_expiry() > time.time() + 3000


def test_local_import_rejects_invalid_and_installs_verified(tmp_path, monkeypatch):
    base = temp_settings(tmp_path)
    target = base.session_file
    valid = normalize_cookies(auth_cookies())
    assert len(valid) == 3
    with pytest.raises(VintiredProblem):
        normalize_cookies([{"name": "anon_id", "value": "x", "domain": ".vinted.it"}])

    class ImportClient:
        def __init__(self, _settings):
            self._http = None
            self.settings = _settings

        def me(self, fresh=True):
            return {"id": 1, "login": "offline"}

    monkeypatch.setattr("vintired_api.session_import.VintedClient", ImportClient)
    verify_and_store(auth_cookies(), target=target, domain="it", source="electron", base_settings=base)
    stored = secure_store.read_json(target)
    assert stored["source"] == "electron"
    assert secure_store.is_protected(target)

    class RevokedClient:
        def __init__(self, _settings):
            self._http = None

        def me(self, fresh=True):
            raise SessionExpired("revoked")

    monkeypatch.setattr("vintired_api.session_import.VintedClient", RevokedClient)
    before = target.read_bytes()
    with pytest.raises(SessionExpired):
        verify_and_store(auth_cookies(), target=target, domain="it", source="electron", base_settings=base)
    assert target.read_bytes() == before


def test_proactive_refresh_before_refresh_token_expiry(tmp_path):
    client, fake = make_client(tmp_path, refresh_exp=time.time() + 11 * 3600)
    assert client.maybe_maintain_session() is True
    assert fake.refresh_calls == 1
    assert client._refresh_token_expiry() > time.time() + 6 * 86400


def test_maintenance_skips_a_healthy_refresh_token(tmp_path):
    client, fake = make_client(tmp_path)
    assert client.maybe_maintain_session() is False
    assert fake.refresh_calls == 0


def test_maintenance_caches_revoked_session_without_looping(tmp_path):
    client, fake = make_client(tmp_path, refresh_exp=time.time() + 11 * 3600, valid=False)
    fake.refresh_fail = True
    assert client.maybe_maintain_session() is False
    assert fake.refresh_calls == 1
    assert client.verify_connection()["state"] == "expired"
    assert client.maybe_maintain_session() is False
    assert fake.refresh_calls == 1


def test_account_reports_health_states_without_inventory_assumptions(tmp_path):
    class Stub:
        web = "https://www.vinted.it"
        def verify_connection(self, force=False):
            return {
                "state": "connected",
                "reason": "connected: verified",
                "user": {"id": 1, "login": "offline"},
            }

    service = VintiredService(temp_settings(tmp_path))
    try:
        service.client = Stub()
        account = service.account()
        assert account["state"] == "connected"
        assert account["reason"].startswith("connected:")
        assert account["features"]
        assert account["displayName"] == "offline"

        for state, expected in (
            ("expired", "expired"),
            ("disconnected", "disconnected"),
            ("needs_attention", "needs_attention"),
        ):
            class StateStub:
                web = "https://www.vinted.it"
                def verify_connection(self, force=False):
                    return {"state": state, "reason": state + ": test", "user": None}
            service.client = StateStub()
            result = service.account()
            assert result["state"] == expected
            if state != "needs_attention":
                assert result["features"] == []
    finally:
        service.shutdown()
