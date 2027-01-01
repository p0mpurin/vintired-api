import io
import uuid
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from vintired_api.config import settings
from vintired_api.main import app

token = settings.api_token
auth = {'Authorization': f'Bearer {token}'}
buf = io.BytesIO()
Image.new('RGB', (64, 64), (40, 120, 160)).save(buf, format='PNG')
png = buf.getvalue()
boundary = '----vintired-smoke-boundary'
body = (
    f'--{boundary}\r\n'
    'Content-Disposition: form-data; name="file"; filename="smoke.png"\r\n'
    'Content-Type: image/png\r\n\r\n'
).encode() + png + f'\r\n--{boundary}--\r\n'.encode()

with TestClient(app) as client:
    key = str(uuid.uuid4())
    headers = {
        **auth,
        'Content-Type': f'multipart/form-data; boundary={boundary}',
        'Idempotency-Key': key,
    }
    r = client.post('/v1/media', headers=headers, content=body)
    print('upload', r.status_code, r.json())
    assert r.status_code == 201, r.text
    media = r.json()
    replay = client.post('/v1/media', headers=headers, content=body)
    print('replay', replay.status_code, replay.headers.get('idempotent-replay'), replay.json().get('id'))
    assert replay.json().get('id') == media['id']
    got = client.get(f"/v1/media/{media['id']}", headers=auth)
    print('download', got.status_code, got.headers.get('content-type'), len(got.content))
    assert got.status_code == 200
    assert got.content == png
    print('MEDIA OK')
