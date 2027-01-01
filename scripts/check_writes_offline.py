import io
import shutil
import tempfile
import time
from dataclasses import replace
from pathlib import Path

from PIL import Image

from vintired_api.config import settings
from vintired_api.service import VintiredService


class FakeClient:
    web = 'https://www.vinted.it'

    def me(self, fresh=False):
        return {'id': 1, 'login': 'offline'}

    def upload_photo(self, path, session_id):
        return {'id': 900001, 'temp_uuid': session_id}

    def build_item(self, **kwargs):
        return {'title': kwargs['title'], 'photo_ids': kwargs['photo_ids']}

    def create_listing(self, item, session_id):
        return {'item': {'id': 777777777}, 'code': 0}

    def item_draft(self, item_id):
        return {
            'id': item_id,
            'title': 'Offline publish test',
            'description': 'No marketplace was called',
            'catalog_id': 3025,
            'brand_id': 77600,
            'brand_dto': {'title': 'Nintendo'},
            'price': {'amount': '1.0', 'currency_code': 'EUR'},
            'photos': [{'id': 900001, 'high_resolution': {'orientation': 0}}],
            'item_attributes': [{'code': 'condition', 'ids': [4]}],
        }

    def build_item_from_draft(self, current, **kwargs):
        return {'id': current['id'], 'title': kwargs.get('title', current['title'])}

    def update_listing(self, item_id, item, upload_session_id):
        return {'code': 0}

    def set_hidden(self, item_id, hidden):
        return {'code': 0}

    def delete_item(self, item_id):
        return {'code': 0}


def poll(svc, job_id):
    for _ in range(100):
        time.sleep(0.1)
        job = svc.get_job(job_id)
        if job['state'] in ('succeeded', 'failed', 'needs_review', 'cancelled'):
            return job
    return svc.get_job(job_id)


root = Path('data') / ('test-writes-' + next(tempfile._get_candidate_names()))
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
    job = poll(svc, svc.publish_draft(draft['id'], 1, None)['id'])
    print('publish', job['state'], job.get('resultId'))
    assert job['state'] == 'succeeded', job
    listing_id = job['resultId']
    edit_job = poll(svc, svc.update_listing(listing_id, {'expectedRevision': 1, 'changes': {'title': 'Updated title'}})['id'])
    print('edit', edit_job['state'], svc.get_listing(listing_id)['title'], svc.get_listing(listing_id)['revision'])
    assert edit_job['state'] == 'succeeded', edit_job
    assert svc.get_listing(listing_id)['title'] == 'Updated title'
    hide_job = poll(svc, svc.set_visibility(listing_id, 2, False)['id'])
    print('hide', hide_job['state'], svc.get_listing(listing_id)['state'])
    assert svc.get_listing(listing_id)['state'] == 'hidden'
    remove_job = poll(svc, svc.remove_listing(listing_id, 3)['id'])
    print('remove', remove_job['state'], svc.get_listing(listing_id)['state'])
    assert svc.get_listing(listing_id)['state'] == 'removed'
    print('OFFLINE WRITES OK')
    svc.shutdown()
finally:
    shutil.rmtree(root, ignore_errors=True)
