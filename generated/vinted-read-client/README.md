# Vinted Italia reads

Run `python api_client.py` for the current account as JSON. Errors go to stderr with a failing exit status. The local .deps directory contains the tested dependency. On another machine use Python 3.10+ and `python -m pip install -r requirements.txt`.

```python
from api_client import Vinted
from contextlib import closing

with closing(Vinted()) as api:
    items = list(api.iter_wardrobe())
    if items:
        draft = api.draft(items[0]["id"])
    results = api.search("nintendo 2ds", page=1)
    filters = api.filters("nintendo 2ds")
    suggestions = api.suggestions("nintendo")
    tree = api.categories()
    ids = api.category_search("console")["catalog_ids"]
    attributes = api.attributes(3026)
    brands = api.brands("nintendo")
    colors = api.colors()
    inbox = api.inbox()
    if inbox["conversations"]:
        messages = api.conversation(inbox["conversations"][0]["id"])["messages"]
    counts = api.unread_messages(), api.unread_notifications()
    alerts = api.notifications()
    wallet = api.balance()
```

Methods preserve the API JSON objects. wardrobe(page=1, per_page=96) resolves the current user first. iter_wardrobe checks pagination.total_pages and total_entries. Search defaults to 10 results, inbox and notifications to 20. Pass page and per_page for subsequent pages. Conversation returns the captured message window. The draft is the item upload representation. The attributes POST only queries category metadata.

## Session and verification

Use Vinted(session_file="path/to/private.env") or the adjacent .env. File values override environment variables. Use raw Cookie header strings for the WWW and API hosts separately, with matching CSRF and anonymous ID headers. Only use a trusted Vinted domain with its own cookies. Keep session files and JSON output private.

The client uses curl_cffi Chrome impersonation with captured Edge headers. It omits conditional cache validators. A 403 can indicate anti-bot protection even with valid cookies. Stop and check access in the browser. Session cookies update in memory only. No refresh or login request was captured. After expiry sign in through the browser, replace the local session values and reopen the client.

The first package install failed due to user directory permissions. Installing into .deps worked. Live current_user returned code zero and a numeric account ID. Offline checks matched all 17 routes against HAR responses using a substitute account ID, including four wardrobe items on one page and one conversation message. Error checks covered 403, non-JSON and nonzero codes. Other live routes and multi-page behavior remain unverified.

## Permission and limits

- **Permission** Public catalogue and own account via browser session. Written permission to confirm before you run it.
- **Terms and robots.txt** On 2027-01-01 www.vinted.it/robots.txt returned 403. API host rules, delays and terms were not read.
- **Pace** One request by default. _read spaces starts one second apart per instance. Library calls have no overall cap.
- **When it stops** 401, 403 and 429 raise immediately without retries or waiting for Retry-After.
- **How it presents itself** The UA constant sends the captured browser identifier naming browser vendors.
- **What it changes** It only reads.
- **Personal data** Profile, listings, correspondents, messages, alerts and balances. Retention to be decided.
