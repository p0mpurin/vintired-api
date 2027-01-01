import json
import os
import time
import uuid
from pathlib import Path

from fastapi.testclient import TestClient

from vintired_api.config import settings
from vintired_api.main import app

token = settings.api_token
auth = {'Authorization': f'Bearer {token}'}

with TestClient(app) as client:
    r = client.get('/health')
    assert r.status_code == 200, r.text
    r = client.get('/v1/account', headers=auth)
    print('account', r.status_code, r.json())
    r = client.get('/v1/listings', headers=auth)
    print('listings', r.status_code, len(r.json().get('items', [])))
    assert r.status_code == 200
    r = client.get('/v1/listings')
    print('no auth', r.status_code, r.json())
    r = client.post('/v1/sync', headers=auth, json={'mode': 'incremental', 'resources': ['notification']})
    print('no key', r.status_code, r.json())
    r = client.get('/v1/orders', headers=auth)
    print('orders', r.status_code, len(r.json().get('items', [])))
    r = client.get('/v1/conversations', headers=auth)
    print('conversations', r.status_code, len(r.json().get('items', [])))
    r = client.get('/v1/offers', headers=auth)
    print('offers', r.status_code, len(r.json().get('items', [])))
    r = client.get('/v1/notifications', headers=auth)
    print('notifications', r.status_code, len(r.json().get('items', [])))
    r = client.get('/v1/catalog/categories', headers=auth)
    print('categories', r.status_code, len(r.json().get('items', [])), r.json().get('nextCursor'))
    r = client.get('/v1/catalog/categories/cat_3025/requirements', headers=auth)
    print('requirements', r.status_code, [f['key'] for f in r.json().get('fields', [])][:10])
    r = client.get('/v1/catalog/categories/cat_3025/fields/brand/choices?q=nintendo', headers=auth)
    print('brand choices', r.status_code, r.json().get('items', [])[:3])
    listings = client.get('/v1/listings', headers=auth).json()['items']
    media_id = next((m for item in listings for m in item.get('photoIds', [])), None)
    print('media_id', media_id)
    # Invalid body, valid idempotency key.
    r = client.post('/v1/drafts', headers={**auth, 'Idempotency-Key': str(uuid.uuid4())}, json={})
    print('empty draft', r.status_code, r.json().get('code'), r.json().get('issues'))
    key = str(uuid.uuid4())
    draft_body = {
        'title': 'Smoke test draft',
        'description': 'Local draft only',
        'price': {'amountMinor': 100, 'currency': 'EUR'},
        'categoryId': 'cat_3025',
        'attributes': {
            'brand': 'brand_77600',
            'brandName': 'Nintendo',
            'condition': 'condition_4',
            'video_game_platform': ['1264'],
        },
        'photoIds': [media_id] if media_id else [],
    }
    r = client.post('/v1/drafts', headers={**auth, 'Idempotency-Key': key}, json=draft_body)
    print('create draft', r.status_code, r.json())
    assert r.status_code == 201, r.text
    replay = client.post('/v1/drafts', headers={**auth, 'Idempotency-Key': key}, json=draft_body)
    print('draft replay', replay.status_code, replay.headers.get('idempotent-replay'), replay.json().get('id'))
    conflict = client.post('/v1/drafts', headers={**auth, 'Idempotency-Key': key}, json={**draft_body, 'title': 'Changed'})
    print('draft conflict', conflict.status_code, conflict.json().get('code'))
    draft = r.json()
    r = client.post(f"/v1/drafts/{draft['id']}/validate", headers={**auth, 'Idempotency-Key': str(uuid.uuid4())}, json={'expectedRevision': 1})
    print('validate', r.status_code, r.json())
    r = client.post(f"/v1/drafts/{draft['id']}/replace", headers={**auth, 'Idempotency-Key': str(uuid.uuid4())}, json={'expectedRevision': 1, 'draft': {**draft_body, 'title': 'Smoke test draft v2'}})
    print('replace', r.status_code, r.json().get('revision'), r.json().get('title'))
    r = client.delete(f"/v1/drafts/{draft['id']}?expectedRevision=2", headers={**auth, 'Idempotency-Key': str(uuid.uuid4())})
    print('delete draft', r.status_code)
    # Idempotent sync job.
    key = str(uuid.uuid4())
    sync = client.post('/v1/sync', headers={**auth, 'Idempotency-Key': key}, json={'mode': 'incremental', 'resources': ['notification']})
    print('sync job', sync.status_code, sync.json().get('id'), sync.json().get('state'))
    sync_replay = client.post('/v1/sync', headers={**auth, 'Idempotency-Key': key}, json={'mode': 'incremental', 'resources': ['notification']})
    print('sync replay', sync_replay.status_code, sync_replay.headers.get('idempotent-replay'), sync_replay.json().get('id'))
    job_id = sync.json()['id']
    for _ in range(30):
        time.sleep(0.5)
        job = client.get(f'/v1/jobs/{job_id}', headers=auth).json()
        if job.get('state') in ('succeeded', 'failed', 'needs_review', 'cancelled'):
            break
    print('sync result', job)
    print('SMOKE OK')
