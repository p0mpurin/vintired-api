import json
import shutil
import tempfile
import time
from dataclasses import replace
from pathlib import Path

from vintired_api.config import settings
from vintired_api.service import VintiredService
from vintired_api.store import utc_now


class LabelClient:
    def shipment(self, order_id):
        return {'id': 456, 'carrier': {'name': 'Fake Carrier'}}

    def shipment_label_url(self, shipment_id):
        return {'label_url': 'https://example.invalid/label.pdf'}

    def generate_shipment_label(self, order_id, label_type='printable'):
        return {'code': 0}

    def fetch_url(self, url):
        return b'%PDF-1.4\n% fake label\n', 'application/pdf'


root = Path('data') / ('test-labels-' + next(tempfile._get_candidate_names()))
root.mkdir(parents=True, exist_ok=True)
try:
    temp_settings = replace(
        settings, root=root, data_dir=root, media_dir=root / 'media',
        session_file=root / 'no-session.json', db_path=root / 'test.sqlite3',
        token_file=root / 'token.txt', api_token='test-token',
    )
    svc = VintiredService(temp_settings)
    svc.client = LabelClient()
    now = utc_now()
    order = {
        'id': 'ord_123', 'revision': 1, 'updatedAt': now, 'marketplaceId': '123',
        'state': 'paid', 'items': [{'listingId': 'lst_1', 'title': 'Test', 'quantity': 1,
                                    'lineTotal': {'amountMinor': 100, 'currency': 'EUR'}}],
        'saleTotal': {'amountMinor': 100, 'currency': 'EUR'}, 'placedAt': now,
        'source': 'marketplace', 'needsReview': False, 'conversationId': 'conv_1',
        'packing': 'unpacked',
    }
    svc.store.upsert('orders', {
        'id': order['id'], 'marketplace_id': '123', 'revision': 1, 'updated_at': now,
        'state': 'paid', 'placed_at': now, 'ship_by': None, 'conversation_id': 'conv_1',
        'packing': 'unpacked', 'label_id': None, 'needs_review': 0, 'source': 'marketplace',
        'body': json.dumps(order),
    })
    job = svc.request_label('ord_123', 1, 'pdf')
    for _ in range(100):
        time.sleep(0.1)
        job = svc.get_job(job['id'])
        if job['state'] in ('succeeded', 'failed', 'needs_review', 'cancelled'):
            break
    print('label job', job)
    assert job['state'] == 'succeeded', job
    label_id = job['resultId']
    label = svc.get_label(label_id)
    print('label', label)
    data, content_type, state = svc.read_label_file(label_id)
    print('file', content_type, state, data[:12])
    assert state == 'ready'
    printed = svc.mark_label_printed(label_id, 1)
    print('printed', printed.get('printedAt'), printed.get('revision'))
    assert printed.get('printedAt')
    svc.shutdown()
    print('LABEL OK')
finally:
    shutil.rmtree(root, ignore_errors=True)
