# Vintired API

A local, loopback-only service that implements the seller API contract in
[openapi.yaml](openapi.yaml). It mirrors a Vinted Italia account into SQLite,
exposes the contract's listings, drafts, conversations, offers, orders,
notifications and research endpoints, and performs account writes through a
session-aware adapter.

The service is designed to sit behind the Vintired Electron desktop app at
`http://127.0.0.1:8787/v1`.

> Unofficial integration. Vinted's terms prohibit unauthorized automation,
> scraping and reverse engineering; using this can restrict or close an account.
> Use it only on an account you control and accept that risk.

## Current state

- Read-side full sync verified live against the imported account.
- Vinted session state is API-owned, DPAPI-protected at rest, refreshed
  automatically, and exposed through a cached live health check. The desktop
  Connect flow uses the existing Zen/Gmail login, then removes only Vinted cookies
  from Zen so the API no longer shares a single-use refresh chain. The previous
  shared session was rejected by Vinted; reconnect through that flow when
  `/v1/account` says `expired`.
- Media upload, local draft lifecycle, job polling, idempotency replay/conflict,
  bearer authentication, category/requirements/choice reads, contract-schema
  validation, and read API responses verified.
- Write flows — publish, edit, hide/show, delete, send message, offers and
  labels — are implemented and exercised with isolated fake Vinted transports.
  Direct API publication was verified live on 2027-01-01 for the authorized
  repost of the 3D-printed cat: job `job_d77a540cecc446e1be1f` produced active
  listing `11391181259`; the draft is linked and published. Other live write
  kinds remain unverified.
- `POST /v1/account/connection` answers `501` because Vinted has no authorized
  OAuth route for this personal-account workspace. Connection is done with the
  desktop's Zen handoff flow or the local session importer below.
- Buyer-side acceptance of a seller offer is not automated: it requires checkout.
- The disputes endpoint returns an empty page and `disputes` is not advertised
  in `account.features`.
- Gmail/email ingestion is not part of this service.

## Run it

From this directory:

```powershell
uv venv
uv pip install -r requirements.txt
python -m vintired_api
```

The default service is `http://127.0.0.1:8787`; the contract base is
`http://127.0.0.1:8787/v1`.

The first start creates `.secrets/api-token.txt`. That token authenticates the
Vintired desktop client to this service. It is not a Vinted credential and does
not expose the Vinted session. It is read only by the Electron main process
(through the local helper) and the API; it never enters the app renderer. The
file is Windows-DPAPI protected for the current user. Retrieve it locally with:

```powershell
.venv\Scripts\python.exe scripts\desktop_token.py
```

The service binds loopback only. Do not expose port 8787 to a network.

### Connect the API to Vinted

**Preferred: the desktop Connect flow.** In Vintired, open **Settings → Vinted**
and choose **Connect Vinted**. Vintired opens Vinted in the user's Zen browser
so the existing Google/Gmail session can be used. After the Vinted sign-in
completes, the user must completely quit Zen and choose **Continue** in the
dialog. The local importer then verifies the Zen Vinted session, installs it into
the API with Windows DPAPI, and removes only the Vinted cookies from the closed
Zen profile. Google/Gmail cookies are left untouched: Zen stays signed in to
Gmail but is signed out of Vinted, while the API owns the Vinted session. The
app renderer, the Vinted page's preload, and the API HTTP interface never see
the cookies.

This is the intended use of the shared local Gmail login without recreating the
old shared-Vinted-session failure. Vinted refresh tokens are single-use; allowing
Zen to keep using the same Vinted session after import would rotate the chain and
invalidate the API's copy. That was the cause of the repeated `expired` state.
The importer refuses to delete cookies while any Zen process is running.

The CLI importer remains available for headless recovery:

```powershell
python scripts/import_session.py
```

It auto-detects Zen/Firefox profiles. For an explicit source:

```powershell
python scripts/import_session.py --cookies "C:\path\to\cookies.sqlite"
python scripts/import_session.py --storage-state "C:\path\to\storage-state.json"
python scripts/import_session.py --isolate-vinted --source zen
```

`--isolate-vinted` requires a closed Zen process and removes only cookies whose
host contains `vinted`; Google/Gmail cookies remain. `--storage-state` is only
for a separate browser export and does not perform Zen cleanup.

Cookie values are never printed. The session file is
`.secrets/vinted-session.json`, is Windows-DPAPI protected, and is ignored by
git. The importer verifies with a read-only `/users/current` call before
atomically replacing the live file; a failed or revoked session leaves the old
file untouched. A stale browser login can never overwrite a working API session.

The service refreshes an API-owned session automatically
(`VINTED_AUTO_REFRESH=1`). A 401 on a safe read triggers one coordinated
renewal and retry; a 401 on a write renews but never replays the write. A
running service notices when the session file is replaced and reloads it on the
next request. The API and any helper share a cross-process session lock, so
concurrent renewals do not replay a single-use refresh token. Transient network
or 5xx renewal failures are reported as `needs_attention`, not `expired`.

`GET /v1/account` uses a cached live `/users/current` check
(`VINTIRED_ACCOUNT_VERIFY_SECONDS`, default 60). This prevents the desktop's
15-second local poll from causing frequent Vinted authentication requests. It
never derives `connected` from mirrored inventory. The existing `Account.reason`
field carries a stable prefix (`connected:`, `expired:`, `disconnected:`,
`temporarily_unavailable:`, `verification_required:`, `invalid_session:`) so
the desktop can show accurate health without changing the OpenAPI schema.

A background maintenance check refreshes the session when its refresh token is
within 36 hours of expiry while the API is running. This covers long idle
periods while the service is alive. It does not make authentication indefinite:
Vinted can still revoke a session, require verification, or expire it while the
machine/API is off. The API does not auto-import a browser session, and
`DELETE /v1/account/connection` remains an explicit disconnect.

## Authentication and idempotency

Every `/v1` call needs:

```http
Authorization: Bearer <value printed by scripts/desktop_token.py>
```

Every `POST` and `DELETE` additionally needs a fresh `Idempotency-Key` (UUID is
the intended format). Identical retries with the same key return the original
response; reusing a key for a different request returns
`409 idempotency_conflict`. The service retains the response for the lifetime
of the local database.

```powershell
$token = (.venv\Scripts\python.exe scripts\desktop_token.py).Trim()
$headers = @{ Authorization = "Bearer $token" }

Invoke-RestMethod -Uri "http://127.0.0.1:8787/v1/account" -Headers $headers

$body = @{ mode = "full"; resources = @("listing", "order", "conversation", "message", "offer", "notification") } | ConvertTo-Json
$key = [guid]::NewGuid().ToString()
$job = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8787/v1/sync" `
  -Headers @{ Authorization = "Bearer $token"; "Idempotency-Key" = $key } `
  -ContentType "application/json" -Body $body
```

Errors use the contract's `Problem` shape:

```json
{
  "code": "revision_conflict",
  "message": "Refresh the listing before editing.",
  "requestId": "req_...",
  "retryable": false,
  "currentRevision": 5
}
```

## First integration

1. `GET /v1/account`. If disconnected, import a session locally; the ownership
   consent callback is not available, so the endpoint stays `501`.
2. `POST /v1/sync` with `mode: "full"`, idempotency key, and resources.
3. Poll `GET /v1/jobs/{jobId}`. The spec returns `202`; use the returned `state`.
4. Read `GET /v1/sync/checkpoint`, then page `GET /v1/listings` and
   `GET /v1/orders`. Replay `GET /v1/sync/changes?after=<checkpoint>`.
5. For publishing, `POST /v1/media` (multipart), create or replace a draft,
   call `/drafts/{id}/validate`, then `/drafts/{id}/publish`, and poll the job.
   A successful job resolves to `resultType: listing` and a listing id.
6. Resume incremental sync with the last committed change cursor.

The API's background job executor allows one Vinted write at a time. Do not
substitute direct Vinted calls; the idempotency, revision and job state live in
this service.

## Using it from the desktop app

The Vintired shell in this workspace already calls the service through its
Electron main/preload bridge: `preload.js` exposes `window.desktop.api` and
`bridge.js` performs the loopback request using the bearer token. The renderer
never receives the Vinted session or the API token. Because those calls happen
in the main process, the existing CSP in `index.html` does not need
`connect-src` or an API image allowance for this path; the bridge converts
media to data URLs for the renderer.

The existing shell also has this CSP:

```html
default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'none'
```

A renderer-side client is available in
[examples/vintired-client.js](examples/vintired-client.js) for a different
integration. If it is used directly from a renderer, add at least:

```html
connect-src http://127.0.0.1:8787;
img-src 'self' data: http://127.0.0.1:8787;
```

The API allows the Electron `file://` origin (`null`) and local Vite origins
through `VINTIRED_ALLOW_ORIGINS`. Keep the bearer token in the Electron main
process or a safe preload bridge; do not embed it in `index.html` or the
renderer bundle.

The authentication fix did not add or change an API path or response schema.
The desktop's **Connect Vinted** action opens Vinted in the installed Zen
browser, then shows a modal instruction. The user signs in with the existing
Gmail session, completely quits Zen, and chooses Continue. The Electron main
process invokes the API project's local `scripts/import_session.py --isolate-vinted`
helper. That helper verifies the session, installs it in the API, and removes
only Vinted cookies from the closed Zen cookie database; Gmail/Google cookies
are preserved. The cookies never enter the app renderer and never cross the API
HTTP interface. The bearer token also stays in the main process.

The desktop account card shows the API's `state` and `reason`, including
`expired`, `disconnected`, `needs_attention`/`temporarily_unavailable`,
`needs_attention`/`verification_required`, and the **Connect Vinted** recovery
action.
The existing publication recovery flow still treats a server-confirmed `draft`
state as safe to reopen after a lost publish response or reconciled historical
job, and never makes `publishing`/`needs_review` drafts publishable.

Restart/reload the desktop app after this change to load the updated
`bridge.js`, `preload.js`, and `seller.js`. The Vinted sign-in happens in Zen,
not inside an Electron window; the app does not preload its renderer bridge into
Zen. The user must completely quit Zen after sign-in so the importer can remove
only Vinted cookies safely.

The service never sends the Vinted session cookie to the renderer. Keep that
boundary.

## Coverage

The provided [openapi.yaml](openapi.yaml) is the source of truth. The service
implements:

| Area | Status |
| --- | --- |
| Account, capabilities, job tracking, cancellation, checkpoint, change feed | Implemented |
| Full/incremental mirror sync, listing/draft/order/conversation/message/offer/notification resources | Implemented |
| Media upload/download and validation | Implemented |
| Catalog categories, requirements, choices, brand search | Implemented |
| Drafts: list/get/create/replace/delete/validate/publish/schedule | Implemented; authorized direct publication verified live (listing 11391181259) |
| Listings: list/get/edit/local/visibility/delete | Implemented; live Vinted writes not exercised |
| Inbox conversations, messages, offers, respond/counter | Implemented; live sends not exercised |
| Orders, local packing, labels, tracking | Labels implemented and offline-tested; tracking is best-effort |
| Notifications and mark-read | Implemented |
| Research comparables and sales report | Implemented |
| OAuth connection, buyer checkout, automatic disputes | Not available / deliberately not automated |

Features surfaced by `GET /v1/account` are limited to what is implemented. The
list is a capability declaration, not a guarantee that Vinted will accept a
given write.

### Vinted write details

The Vinted adapter derives from the web app's authenticated `www.vinted.it/api/v2`
and `api.vinted.it` calls. Highlights:

- Catalogue search, filters, messaging and notifications use `api.vinted.it`.
- Wardrobes, item uploads, transactions, escrow orders and labels use core APIs.
- `curl_cffi` with Chrome impersonation is required; plain HTTP clients receive
  anti-bot HTML.
- Photo uploads use `POST /api/v2/photos` with `photo[type]=item`,
  `photo[temp_uuid]` and `photo[file]`; all photos of one upload share a UUID.
- Publishing posts `{item, push_up:false, parcel, upload_session_id}` to
  `/api/v2/item_upload/items` with `X-Upload-Form: true`. The read model's
  `Money` object is converted to Vinted's decimal string
  (`item.price == "4.25"`) for every item write path, not only creation.
- Brand id 1 is Vinted's "List without brand" choice. It is offered through the
  brand choice endpoint and survives draft/listing round trips as `brand_1`;
  the upload body keeps `brand_id: 1` with an empty brand name. A category that
  supports color also requires its colour selection locally.
- A non-HTML HTTP 403 (JSON, empty or plain text) is a definitive
  `vinted_forbidden` failure. An HTML 403 is `anti_bot_blocked`. Neither is
  treated as an unknown write. Only an error from the final listing-creation
  request (or a lost response after it) can make a publication job
  `needs_review`; a preflight, validation or photo-upload failure resets the
  draft and fails the job without creating a listing.
- If the service stops while a publication is running, startup recovery keeps
  both the job and the draft locked for reconciliation. It marks a job
  `succeeded` if the listing and draft link were already durably saved. A draft
  that was publishing without an active job is never silently made retryable.
- A newly created listing can be temporarily hidden by Vinted while it is being
  processed. The local publish job is still successful; the public item page and
  inventory sync reflect it after Vinted finishes and the seller runs a sync.
- Offers, messages and label generation have separate write methods. Unknown
  write outcomes are never automatically retried; the job becomes
  `needs_review`.

## Testing and checks

Live checks (they need the local API token and a connected session):

```powershell
python scripts/smoke_api.py
python scripts/smoke_media.py
node examples/smoke-client.cjs
```

Offline checks use isolated temporary databases and fake Vinted transports:

```powershell
python -m pytest -q
python scripts/check_forbidden_offline.py
python scripts/check_publish_offline.py
python scripts/check_writes_offline.py
python scripts/check_labels_offline.py
python scripts/validate_contract.py
```

`pytest` requires the development dependencies:
`uv pip install -r requirements-dev.txt`. The auth suite is
[`tests/test_auth.py`](tests/test_auth.py); it uses mocked Vinted transports and
covers DPAPI storage, restart persistence, renewal, concurrent requests,
transient failures, revoked/invalid sessions, recovery, health caching,
background maintenance, write non-replay, and local import verification.

`validate_contract.py` validates stored resources and the account response
against the component schemas in [openapi.yaml](openapi.yaml).

## Reverse-engineering evidence

The read transport was captured with a Playwright recorder and generated with
[reverse-api-engineer](https://github.com/kalil0321/reverse-api-engineer)
(RAE 0.20.0). RAE's `engineer` run used the Codex backend because the local
Claude Code subscription was unavailable. It produced the sanitized read-only
client in [generated/vinted-read-client](generated/vinted-read-client); its
captured `.env` was removed before the directory was copied. RAE's own live
verification covered `GET /api/v2/users/current`; the remaining generated routes
were checked offline against the recording.

The runtime adapter was then extended for the contract's write operations,
token rotation, normalization and error handling. Other endpoint research
references:

- [vinted-mcp endpoint notes](https://github.com/zoli211/vinted-mcp/blob/main/docs/ENDPOINTS.md)
- [vinted-cli docs](https://github.com/Microck/vinted-cli/tree/main/docs)

## Project layout

```
openapi.yaml                 provided contract
vintired_api/
  main.py                    FastAPI routes and schemas
  service.py                 application/service layer
  sync.py                    Vinted -> SQLite reconciliation
  vinted.py                  session transport and Vinted operations
  secure_store.py            Windows DPAPI-protected session storage
  session_lock.py            cross-process renewal/import lock
  session_import.py          verified local session import
  store.py                   SQLite mirror, revisions, job/change storage
  guard.py                   local bearer auth + idempotency ASGI middleware
  attributes.py              Vinted field/upload mapping
  parsers.py                 item/order page parsers
  mappers.py                 contract response shaping
  config.py                  environment-driven settings
scripts/import_session.py    safe browser-session import
scripts/                     live and offline checks
generated/                   RAE read-only reference client
examples/vintired-client.js  renderer-side fetch wrapper
```

Private files (`.secrets/`, `data/`, the Vinted browser profile, recordings)
are gitignored. Do not commit them. `DELETE /v1/account/connection` cancels
queued/scheduled jobs and removes the local session file; it never deletes
marketplace listings.
