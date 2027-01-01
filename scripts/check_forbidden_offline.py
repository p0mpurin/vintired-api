"""Offline regression checks for publishing errors. No marketplace requests."""
from types import SimpleNamespace

from vintired_api.errors import AntiBotBlocked, SessionExpired, VintedAPIError, VintiredProblem
from vintired_api.vinted import VintedClient

client = VintedClient()
for text, expected in [
    ('{"code":27,"message":"secret","errors":[{"value":"secret"}]}', 'JSON response, service code 27, 1 field errors'),
    ('', 'empty response'),
    ('secret', 'non-JSON response'),
]:
    response = SimpleNamespace(status_code=403, text=text, headers={})
    try:
        client._decode(response, want_json=True, method="POST", url="https://example.invalid/?secret")
    except VintiredProblem as exc:
        assert exc.status_code == 403 and not exc.retryable
        assert exc.code == 'vinted_forbidden'
        assert exc.issues[0]['message'] == expected
        assert 'secret' not in str(exc.to_dict("test"))
    else:
        raise AssertionError('403 accepted')

# A 403 carrying HTML is the anti-bot layer even when the first bytes do not
# contain a tag. HTML content type alone is sufficient.
for headers, text in [
    ({'content-type': 'text/html'}, 'blocked'),
    ({}, '<html>blocked</html>'),
]:
    try:
        client._decode(SimpleNamespace(status_code=403, text=text, headers=headers), want_json=True, method="POST", url="https://example.invalid")
    except AntiBotBlocked as exc:
        assert exc.status_code == 503 and exc.retryable
        assert exc.code == 'anti_bot_blocked'
    else:
        raise AssertionError('HTML 403 accepted as a JSON denial')

try:
    client._decode(SimpleNamespace(status_code=401, text='{"code":1}', headers={'content-type': 'application/json'}), want_json=True, method="GET", url="https://example.invalid")
except SessionExpired as exc:
    assert exc.code == 'session_expired'
else:
    raise AssertionError('401 accepted')

try:
    client._decode(
        SimpleNamespace(
            status_code=422,
            text='{"errors":[{"field":"[:item, :price]","value":"secret"}]}',
            headers={'content-type': 'application/json'},
        ),
        want_json=True,
        method="POST",
        url="https://example.invalid",
    )
except VintedAPIError as exc:
    assert exc.issues[0]['field'] == '[:item, :price]'
    assert exc.issues[0]['message'] == 'Vinted rejected this field.'
    assert 'secret' not in str(exc.to_dict("test"))
else:
    raise AssertionError('422 accepted')

print('Offline 403/401 checks passed')
