import io
import json
import hashlib
import shutil
import tempfile
import time
from dataclasses import replace
from pathlib import Path

from PIL import Image

from vintired_api.config import settings
from vintired_api.service import VintiredService
from vintired_api.vinted import VintedClient
from vintired_api.errors import Conflict, VintiredProblem


class CaptureClient(VintedClient):
    def _json(self, *args, **kwargs):
        return kwargs["json_body"]


client = CaptureClient()
for cents, expected in [(400, "4"), (425, "4.25")]:
    item = client.build_item(
        title="Test", description="Test", price_minor=cents, category_id=3822,
        attributes={"condition": "condition_2", "parcelSize": "parcel_1"},
        photo_ids=[1, 2], upload_session_id="offline",
    )
    payload = client.create_listing(item, "offline")
    assert payload["item"]["price"] == expected
    assert payload["item"]["currency"] == "EUR"
    assert isinstance(item["price"], dict)


class FakeClient:
    web = 'https://www.vinted.it'

    def me(self, fresh=False):
        return {'id': 1, 'login': 'offline'}

    def upload_photo(self, path, session_id):
        return {'id': 900001, 'temp_uuid': session_id}

    def build_item(self, **kwargs):
        return {
            'title': kwargs['title'],
            'description': kwargs['description'],
            'price': kwargs['price_minor'],
            'photo_ids': kwargs['photo_ids'],
        }

    def create_listing(self, item, session_id):
        return {'item': {'id': 777777777}, 'code': 0}


root = Path('data') / ('test-publish-' + next(tempfile._get_candidate_names()))
root.mkdir(parents=True, exist_ok=True)
try:
    temp_settings = replace(
        settings,
        root=root,
        data_dir=root,
        media_dir=root / 'media',
        session_file=root / 'no-session.json',
        db_path=root / 'test.sqlite3',
        token_file=root / 'token.txt',
        api_token='test-token',
    )
    svc = VintiredService(temp_settings)
    class Denied:
        logged_in = True
        def me(self, fresh):
            raise VintiredProblem("vinted_forbidden", "Forbidden", 403)
        def verify_connection(self, force=False):
            return {"state": "needs_attention", "reason": "temporarily_unavailable: Forbidden"}
    svc.client = Denied()
    assert svc.account()["state"] == "needs_attention"
    svc.client = FakeClient()
    svc.requirements = lambda category_id: {
        'categoryId': f'cat_{category_id}',
        'fields': [{'key': 'condition', 'label': 'Condition', 'required': True, 'kind': 'choice'}],
        'minPhotos': 1,
        'maxPhotos': 20,
    }
    buf = io.BytesIO()
    Image.new('RGB', (32, 32), (10, 60, 90)).save(buf, format='PNG')
    media = svc.save_media(buf.getvalue())
    draft = svc.create_draft({
        'title': 'Offline publish test',
        'description': 'No marketplace was called',
        'price': {'amountMinor': 100, 'currency': 'EUR'},
        'categoryId': 'cat_3025',
        'attributes': {'brand': 'brand_77600', 'brandName': 'Nintendo', 'condition': 'condition_4'},
        'photoIds': [media['id']],
    })
    copy = svc.save_media(buf.getvalue())
    svc.store.set_setting("retiredListings", json.dumps([{
        "draftId": "retired", "listingId": "previous",
        "photoIds": [copy["id"]], "hashes": [hashlib.sha256(buf.getvalue()).hexdigest()]
    }]))
    assert svc.validate_draft(draft["id"])["errors"][0]["code"] == "retired_listing"
    try:
        svc.publish_draft(draft["id"], 1, None)
    except Conflict as exc:
        assert exc.code == "retired_listing"
    else:
        raise AssertionError("Re-uploaded photo was not blocked")
    assert not svc.store.query("SELECT id FROM jobs")
    svc.store.set_setting("retiredListings", "[]")
    job = svc.publish_draft(draft['id'], 1, None)
    try:
        svc.publish_draft(draft['id'], 1, None)
    except Conflict:
        pass
    else:
        raise AssertionError("Duplicate submission accepted")
    print('job', job['id'], job['state'])
    for _ in range(50):
        time.sleep(0.1)
        job = svc.get_job(job['id'])
        if job['state'] in ('succeeded', 'failed', 'needs_review', 'cancelled'):
            break
    print('result', job)
    print('draft', svc.get_draft(draft['id']))
    listing = svc.get_listing('lst_777777777')
    print('listing', listing)
    assert job['state'] == 'succeeded', job
    assert svc.get_draft(draft['id'])['state'] == 'published'
    assert listing['marketplaceId'] == '777777777'
    print('OFFLINE PUBLISH OK')
    svc.shutdown()
finally:
    shutil.rmtree(root, ignore_errors=True)
