"""Offline publication tests. No Vinted requests are made."""
from __future__ import annotations

import io
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from vintired_api.attributes import from_vinted_draft
from vintired_api.config import settings
from vintired_api.errors import AntiBotBlocked, SessionExpired, VintedAPIError, VintiredProblem, WriteOutcomeUnknown
from vintired_api.service import VintiredService
from vintired_api.vinted import VintedClient


QUAKE = WriteOutcomeUnknown("The connection closed after the request was sent.")


def temp_settings(root: Path):
    return replace(
        settings,
        root=root,
        data_dir=root,
        media_dir=root / "media",
        session_file=root / "no-session.json",
        db_path=root / "test.sqlite3",
        token_file=root / "token.txt",
        api_token="test-token",
        workspace_id="ws_test",
        auto_sync_seconds=0,
        auto_refresh=False,
    )


class FakeVinted(VintedClient):
    """The real item builder and error types, with all transport faked."""

    def __init__(self, test_settings):
        super().__init__(test_settings)
        self.me_errors = []
        self.upload_error = None
        self.create_error = None
        self.created = []
        self.uploads = []
        self.create_id = 777777777
        self.brands_seen = []

    def me(self, fresh=False):
        if self.me_errors:
            error = self.me_errors.pop(0)
            if error is not None:
                raise error
        return {"id": 1, "login": "offline"}

    def upload_photo(self, path, session_id, photo_type="item"):
        if self.upload_error is not None:
            raise self.upload_error
        self.uploads.append((str(path), session_id))
        return {"id": 900000 + len(self.uploads), "temp_uuid": session_id}

    def create_listing(self, item, session_id):
        # Capture exactly what the real client would submit.
        self.created.append(self._upload_item(item))
        if self.create_error is not None:
            raise self.create_error
        return {"item": {"id": self.create_id}, "code": 0}

    def upload_attributes(self, category_id):
        return [
            {"code": "brand", "configuration": {}},
            {"code": "color", "configuration": {}},
            {
                "code": "condition",
                "configuration": {
                    "title": "Condizioni",
                    "required": True,
                    "display_type": "list",
                    "selection_type": "single",
                },
            },
        ]

    def package_sizes(self, category_id):
        return {"package_sizes": [{"id": 1, "title": "Piccola"}, {"id": 2, "title": "Media"}]}

    def colors(self):
        return [{"id": 3, "title": "Grigio"}, {"id": 4, "title": "Blu"}]

    def brands(self, q, category_id=None):
        self.brands_seen.append((q, category_id))
        return [{"id": 77600, "title": "Nintendo"}]


@pytest.fixture
def service_factory(tmp_path):
    services = []

    def factory():
        test_settings = temp_settings(tmp_path)
        service = VintiredService(test_settings)
        service.client = FakeVinted(test_settings)
        services.append(service)
        return service

    yield factory

    for service in services:
        service.shutdown()


def media_id(service):
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (10, 60, 90)).save(buf, format="PNG")
    return service.save_media(buf.getvalue())["id"]


def make_draft(service, *, attributes=None, **overrides):
    body = {
        "title": "Offline publish test",
        "description": "No marketplace was called",
        "price": {"amountMinor": 400, "currency": "EUR"},
        "categoryId": "cat_3822",
        "attributes": attributes
        if attributes is not None
        else {
            "brand": "brand_1",
            "colors": ["color_3"],
            "condition": "condition_2",
            "parcelSize": "parcel_1",
        },
        "photoIds": [media_id(service)],
    }
    body.update(overrides)
    return service.create_draft(body)


def wait_job(service, job_id, timeout=8):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        job = service.get_job(job_id)
        if job["state"] in ("succeeded", "failed", "needs_review", "cancelled"):
            return job
        time.sleep(0.02)
    raise AssertionError(f"job stayed {service.get_job(job_id)['state']}")


def test_successful_publication(service_factory):
    service = service_factory()
    fake = service.client
    draft = make_draft(service)
    job = wait_job(service, service.publish_draft(draft["id"], draft["revision"], None)["id"])
    assert job["state"] == "succeeded", job
    assert job["resultType"] == "listing"
    listing = service.get_listing(job["resultId"])
    assert listing["state"] == "active"
    assert listing["marketplaceId"] == "777777777"
    assert listing["attributes"]["brand"] == "brand_1"
    assert listing["attributes"]["colors"] == ["color_3"]
    assert service.get_draft(draft["id"])["state"] == "published"
    assert service.get_draft(draft["id"])["listingId"] == listing["id"]
    sent = fake.created[0]
    assert sent["price"] == "4"
    assert sent["currency"] == "EUR"
    assert sent["brand_id"] == 1
    assert sent["brand"] == ""
    assert sent["color_ids"] == [3]
    assert sent["catalog_id"] == 3822
    assert len(sent["assigned_photos"]) == 1


def test_validation_failure_resets_draft(service_factory):
    service = service_factory()
    draft = make_draft(service, attributes={"condition": "condition_2", "parcelSize": "parcel_1"})
    job = wait_job(service, service.publish_draft(draft["id"], draft["revision"], None)["id"])
    assert job["state"] == "failed"
    assert job["problem"]["code"] == "validation_error"
    assert service.get_draft(draft["id"])["state"] == "draft"
    assert service.client.created == []
    assert not service.store.query("SELECT id FROM listings")


def test_expired_session_blocks_before_claim(service_factory):
    service = service_factory()
    service.client.me_errors = [SessionExpired()]
    draft = make_draft(service)
    with pytest.raises(SessionExpired):
        service.publish_draft(draft["id"], draft["revision"], None)
    assert service.get_draft(draft["id"])["state"] == "draft"
    assert service.get_draft(draft["id"])["revision"] == draft["revision"]
    assert not service.store.query("SELECT id FROM jobs")
    assert service.client.created == []


def test_dup_check_and_create_timeout_are_needs_review(service_factory):
    service = service_factory()
    service.client.create_error = QUAKE
    draft = make_draft(service)
    job = wait_job(service, service.publish_draft(draft["id"], draft["revision"], None)["id"])
    assert job["state"] == "needs_review"
    assert service.get_draft(draft["id"])["state"] == "needs_review"
    with pytest.raises(VintiredProblem) as caught:
        service.publish_draft(draft["id"], service.get_draft(draft["id"])["revision"], None)
    assert caught.value.code == "draft_needs_review"
    assert len(service.client.created) == 1


def test_photo_timeout_is_definitive_and_retryable(service_factory):
    service = service_factory()
    service.client.upload_error = QUAKE
    draft = make_draft(service)
    job = wait_job(service, service.publish_draft(draft["id"], draft["revision"], None)["id"])
    assert job["state"] == "failed"
    assert job["problem"]["code"] == "publication_not_attempted"
    assert service.get_draft(draft["id"])["state"] == "draft"
    assert service.client.created == []


def test_403_fails_without_entering_needs_review(service_factory):
    service = service_factory()
    service.client.create_error = VintiredProblem(
        code="vinted_forbidden",
        message="Vinted refused POST (HTTP 403).",
        status_code=403,
        outcome_uncertain=False,
    )
    draft = make_draft(service)
    job = wait_job(service, service.publish_draft(draft["id"], draft["revision"], None)["id"])
    assert job["state"] == "failed"
    assert job["problem"]["code"] == "vinted_forbidden"
    assert service.get_draft(draft["id"])["state"] == "draft"


def test_session_expiring_during_job_is_failed_and_reset(service_factory):
    service = service_factory()
    service.client.me_errors = [None, SessionExpired()]
    draft = make_draft(service)
    job = wait_job(service, service.publish_draft(draft["id"], draft["revision"], None)["id"])
    assert job["state"] == "failed"
    assert job["problem"]["code"] == "session_expired"
    assert service.get_draft(draft["id"])["state"] == "draft"
    assert service.client.created == []


def test_concurrent_publication_claims_only_once(service_factory):
    service = service_factory()
    draft = make_draft(service)
    barrier = __import__("threading").Barrier(2)

    def attempt():
        barrier.wait()
        try:
            return ("job", service.publish_draft(draft["id"], draft["revision"], None))
        except VintiredProblem as exc:
            return ("error", exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))
    jobs = [value for kind, value in results if kind == "job"]
    errors = [value for kind, value in results if kind == "error"]
    assert len(jobs) == 1
    assert len(errors) == 1 and errors[0].code in ("draft_already_submitted", "revision_conflict")
    assert len(service.store.query("SELECT id FROM jobs WHERE action='publish_draft'")) == 1
    wait_job(service, jobs[0]["id"])


def test_crash_recovery_locks_unlinked_publish_draft(service_factory):
    service = service_factory()
    draft = make_draft(service)
    publishing = service._set_draft_state(draft["id"], "publishing")
    job = service.store.create_job(
        action="publish_draft",
        state="running",
        scheduled_at=None,
        idempotency_key=None,
        body={"_payload": {"draftId": draft["id"], "expectedRevision": publishing["revision"], "publishAt": None}},
    )
    restarted = VintiredService(service.settings)
    try:
        restarted._recover_jobs()
        recovered = restarted.store.get_job(job["id"])
        assert recovered["state"] == "needs_review"
        assert restarted.get_draft(draft["id"])["state"] == "needs_review"
    finally:
        restarted.shutdown()


def test_retired_file_rule_still_blocks(service_factory):
    service = service_factory()
    draft = make_draft(service)
    path = service.settings.data_dir / "retired-listings.json"
    path.write_text(json.dumps([{
        "draftId": draft["id"],
        "listingId": "11390946721",
        "photoIds": draft["photoIds"],
        "hashes": [],
    }]), encoding="utf-8")
    validation = service.validate_draft(draft["id"])
    assert validation["valid"] is False
    assert validation["errors"][0]["code"] == "retired_listing"
    with pytest.raises(VintiredProblem) as caught:
        service.publish_draft(draft["id"], draft["revision"], None)
    assert caught.value.code == "retired_listing"


def test_no_brand_round_trip_and_choices(service_factory):
    service = service_factory()
    requirements = service.requirements(3822)
    fields = {field["key"]: field for field in requirements["fields"]}
    assert fields["brand"]["required"] is True
    assert fields["colors"]["required"] is True

    choices = service.list_choices(3822, "brand", cursor=None, limit=100, q=None)["items"]
    assert choices[0] == {"id": "brand_1", "label": "List without brand"}
    assert service.store.brand_label(1) is None

    client = service.client
    attrs = from_vinted_draft({"brand_id": 1, "brand_dto": {"title": ""}})
    assert attrs["brand"] == "brand_1"
    item = client.build_item(
        title="Cat",
        description="Cat",
        price_minor=400,
        category_id=3822,
        attributes={"brand": "brand_1", "colors": ["color_3"], "condition": "condition_2"},
        photo_ids=[1],
        upload_session_id="offline",
    )
    assert item["brand_id"] == 1
    assert item["brand"] == ""
    assert item["color_ids"] == [3]
    assert client._upload_item(item)["price"] == "4"


def test_price_is_a_string_for_every_item_write(tmp_path):
    class Capture(VintedClient):
        def _json(self, *args, **kwargs):
            return kwargs["json_body"]

    client = Capture(temp_settings(tmp_path))
    item = client.build_item(
        title="Test",
        description="Test",
        price_minor=425,
        category_id=3822,
        attributes={"brand": "brand_1", "colors": ["color_3"], "condition": "condition_2"},
        photo_ids=[1, 2],
        upload_session_id="offline",
    )
    assert isinstance(item["price"], dict)
    for payload in (
        client.create_listing(item, "offline"),
        client.save_draft(item, "offline"),
        client.complete_draft(1, item, "offline"),
        client.update_listing(1, item, "offline"),
    ):
        body = payload["item"] if "item" in payload else payload["draft"]
        assert body["price"] == "4.25"
        assert body["currency"] == "EUR"
    assert isinstance(item["price"], dict)


def test_decode_403_401_and_sanitized_422(tmp_path):
    client = VintedClient(temp_settings(tmp_path))
    for text, message in [
        ('{"code":27,"message":"secret","errors":[{"value":"secret"}]}', "JSON response, service code 27, 1 field errors"),
        ("", "empty response"),
        ("secret", "non-JSON response"),
    ]:
        with pytest.raises(VintiredProblem) as caught:
            client._decode(SimpleNamespace(status_code=403, text=text, headers={}), want_json=True, method="POST", url="https://example.invalid/?secret")
        assert caught.value.code == "vinted_forbidden"
        assert caught.value.status_code == 403
        assert caught.value.retryable is False
        assert caught.value.issues[0]["message"] == message
        assert "secret" not in str(caught.value.to_dict("test"))

    with pytest.raises(AntiBotBlocked):
        client._decode(SimpleNamespace(status_code=403, text="blocked", headers={"content-type": "text/html"}), want_json=True, method="POST", url="https://example.invalid")
    with pytest.raises(AntiBotBlocked):
        client._decode(SimpleNamespace(status_code=403, text="<html>blocked</html>", headers={}), want_json=True, method="POST", url="https://example.invalid")
    with pytest.raises(SessionExpired):
        client._decode(SimpleNamespace(status_code=401, text='{"code":1}', headers={"content-type": "application/json"}), want_json=True, method="GET", url="https://example.invalid")
    with pytest.raises(VintedAPIError) as caught:
        client._decode(
            SimpleNamespace(status_code=422, text='{"errors":[{"field":"[:item, :price]","value":"secret"}]}', headers={"content-type": "application/json"}),
            want_json=True,
            method="POST",
            url="https://example.invalid",
        )
    assert caught.value.issues[0]["field"] == "[:item, :price]"
    assert caught.value.issues[0]["message"] == "Vinted rejected this field."
    assert "secret" not in str(caught.value.to_dict("test"))


def test_session_file_replacement_is_adopted(tmp_path):
    path = tmp_path / "no-session.json"
    path.write_text(json.dumps({"domain": "it", "cookies": [
        {"name": "access_token_web", "value": "first", "domain": ".vinted.it", "path": "/"}
    ]}), encoding="utf-8")
    client = VintedClient(temp_settings(tmp_path))
    assert client.logged_in
    assert client._cookies[0]["value"] == "first"
    path.write_text(json.dumps({"domain": "it", "cookies": [
        {"name": "access_token_web", "value": "second", "domain": ".vinted.it", "path": "/"}
    ]}), encoding="utf-8")
    stamp = time.time() + 2
    os.utime(path, (stamp, stamp))
    client._maybe_reload_session()
    assert client.logged_in
    assert client._cookies[0]["value"] == "second"
