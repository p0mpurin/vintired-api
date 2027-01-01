"""Service layer for Vintired's local contract API."""

from __future__ import annotations

import hashlib
import io
import json
import mimetypes
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Any

from PIL import Image

from . import attributes as attr
from .config import Settings, settings as default_settings
from .errors import (
    AntiBotBlocked,
    Conflict,
    NotFound,
    SessionExpired,
    SessionMissing,
    Unsupported,
    VintiredProblem,
    VintedAPIError,
    WriteOutcomeUnknown,
)
from .mappers import (
    draft_body,
    iso_from_ts,
    label_body_from_row,
    listing_body,
    listing_state,
    media_body,
    money,
    notification_title,
    resource_from_link,
)
from .parsers import flatten_catalogs, minor_to_vinted, price_to_minor
from .store import Store, decode_cursor, encode_cursor, filter_fingerprint, new_id, utc_now
from .vinted import VintedClient


ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}
MAX_MEDIA_BYTES = 12 * 1024 * 1024


def parse_int_id(value: str, prefix: str | None = None) -> int:
    text = str(value)
    if prefix and text.startswith(prefix + "_"):
        text = text[len(prefix) + 1 :]
    if text.isdigit():
        return int(text)
    raise VintiredProblem(code="invalid_id", message=f"{value!r} is not a valid {prefix or 'numeric'} identifier.", status_code=400)


def _norm_dt(value: str | None) -> str | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise VintiredProblem(code="invalid_datetime", message=f"{value!r} is not a valid RFC 3339 timestamp.", status_code=422)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _now_iso() -> str:
    return utc_now()


def _clean_optional(body: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in body.items() if v is not None}


def _strip_private(value: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in value.items() if not k.startswith("_")}


class VintiredService:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or default_settings
        self.store = Store(self.settings.db_path)
        self.client = VintedClient(self.settings)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vintired-job")
        self._inflight: set[str] = set()
        self._inflight_lock = Lock()
        self._stop = Event()
        self._scheduler: Thread | None = None
        self._catalogs: list[dict[str, Any]] | None = None
        self._catalog_map: dict[str, dict[str, Any]] = {}
        self._catalog_children: dict[str | None, list[dict[str, Any]]] = {}
        self._requirements_cache: dict[int, tuple[float, dict[str, Any]]] = {}
        self._last_maintenance = 0.0
        self._media_root = self.settings.media_dir
        self._labels_root = self._media_root / "labels"
        self._labels_root.mkdir(parents=True, exist_ok=True)

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        self._recover_jobs()
        self._scheduler = Thread(target=self._scheduler_loop, name="vintired-scheduler", daemon=True)
        self._scheduler.start()

    def shutdown(self) -> None:
        self._stop.set()
        self._executor.shutdown(wait=False, cancel_futures=False)

    def _recover_jobs(self) -> None:
        for row in self.store.query("SELECT id, action, body FROM jobs WHERE state='running' ORDER BY created_at"):
            job = json.loads(row["body"])
            payload = job.get("_payload") or {}
            draft_id = payload.get("draftId") if job.get("action") == "publish_draft" else None
            if draft_id:
                try:
                    latest = self._draft_row(draft_id)
                except Exception:
                    latest = None
                if latest and latest["state"] == "published" and latest["listing_id"]:
                    # The listing and its local link were committed before the
                    # process stopped; only the job row was left running.
                    self.store.update_job(row["id"], {
                        "state": "succeeded",
                        "completedAt": utc_now(),
                        "resultType": "listing",
                        "resultId": latest["listing_id"],
                    })
                    continue
            problem = VintiredProblem(
                code="interrupted",
                message="The service stopped while this action was running. Check the marketplace before retrying.",
                status_code=503,
                outcome_uncertain=True,
            )
            self.store.update_job(row["id"], {
                "state": "needs_review",
                "completedAt": utc_now(),
                "problem": problem.to_dict(row["id"]),
            })
            if draft_id:
                try:
                    latest = self._draft_row(draft_id)
                    if latest["state"] in ("publishing", "scheduled"):
                        self._set_draft_state(draft_id, "needs_review")
                except Exception:
                    pass

        # A claim can outlive its job row after a crash, and a failed/running
        # publish can leave the draft without a terminal state. Keep such drafts
        # locked for reconciliation rather than silently making them publishable.
        active: set[str] = set()
        for row in self.store.query("SELECT action, body FROM jobs WHERE state IN ('queued','scheduled')"):
            job = json.loads(row["body"])
            if job.get("action") == "publish_draft":
                draft_id = (job.get("_payload") or {}).get("draftId")
                if draft_id:
                    active.add(draft_id)
        for row in self.store.query("SELECT id, state FROM drafts WHERE state IN ('publishing','scheduled')"):
            if row["id"] not in active:
                try:
                    self._set_draft_state(row["id"], "needs_review")
                except Exception:
                    pass
        for row in self.store.query("SELECT id FROM jobs WHERE state='queued' ORDER BY created_at"):
            self._submit(row["id"])

    def _scheduler_loop(self) -> None:
        while not self._stop.wait(1.0):
            try:
                rows = self.store.query(
                    "SELECT id FROM jobs WHERE state='scheduled' AND scheduled_at IS NOT NULL AND scheduled_at <= ? ORDER BY scheduled_at",
                    (utc_now(),),
                )
                for row in rows:
                    self._submit(row["id"])
                if self.client.logged_in and self.settings.auto_sync_seconds and not self._any_sync_job():
                    self.enqueue_job("sync", {"mode": "incremental", "resources": ["listing", "order", "conversation", "message", "offer", "notification"]})
                now = time.monotonic()
                if now - self._last_maintenance >= 300:
                    self._last_maintenance = now
                    try:
                        self.client.maybe_maintain_session()
                    except Exception:
                        pass
            except Exception:
                continue

    def _any_sync_job(self) -> bool:
        row = self.store.one("SELECT id FROM jobs WHERE action='sync' AND state IN ('queued','scheduled','running') LIMIT 1")
        return bool(row)

    # -- jobs ---------------------------------------------------------------

    def enqueue_job(self, action: str, payload: dict[str, Any], *, scheduled_at: str | None = None) -> dict[str, Any]:
        state = "scheduled" if scheduled_at else "queued"
        job = self.store.create_job(action=action, state=state, scheduled_at=scheduled_at, idempotency_key=None, body={})
        job["action"] = action
        # Store the work payload in the job object, away from the public fields.
        job["_payload"] = payload
        self.store.update_job(job["id"], {"_payload": payload})
        if not scheduled_at:
            self._submit(job["id"])
        return self._public_job(job)

    def _public_job(self, job: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in job.items() if not k.startswith("_")}

    def _submit(self, job_id: str) -> None:
        with self._inflight_lock:
            if job_id in self._inflight:
                return
            self._inflight.add(job_id)
        self._executor.submit(self._run_job, job_id)

    def _run_job(self, job_id: str) -> None:
        job = self.store.get_job(job_id)
        try:
            if not job or job.get("state") not in ("queued", "scheduled"):
                return
            job = self.store.update_job(job_id, {"state": "running", "pollAfterSeconds": 2})
            try:
                result = self._dispatch(job)
                patch: dict[str, Any] = {
                    "state": "succeeded",
                    "completedAt": utc_now(),
                    "pollAfterSeconds": 1,
                }
                if result:
                    result = {k: v for k, v in result.items() if v is not None}
                    patch.update(result)
                self.store.update_job(job_id, patch)
            except VintiredProblem as exc:
                action = job.get("action")
                if exc.outcome_uncertain is not None:
                    uncertain = bool(exc.outcome_uncertain)
                else:
                    uncertain = isinstance(exc, WriteOutcomeUnknown) or (
                        action != "sync" and exc.code not in ("anti_bot_blocked", "session_expired", "session_missing") and exc.status_code >= 500
                    )
                state = "needs_review" if uncertain else "failed"
                self.store.update_job(job_id, {
                    "state": state,
                    "completedAt": utc_now(),
                    "problem": exc.to_dict(job_id),
                })
            except Exception as exc:
                problem = VintiredProblem(
                    code="internal_error",
                    message=f"{type(exc).__name__}: {exc}",
                    status_code=503,
                )
                self.store.update_job(job_id, {
                    "state": "failed",
                    "completedAt": utc_now(),
                    "problem": problem.to_dict(job_id),
                })
        finally:
            with self._inflight_lock:
                self._inflight.discard(job_id)

    def _dispatch(self, job: dict[str, Any]) -> dict[str, Any] | None:
        action = job.get("action")
        payload = job.get("_payload") or {}
        if action == "sync":
            from .sync import run_sync
            return run_sync(self, payload, job["id"])
        handlers = {
            "publish_draft": self._publish_draft,
            "edit_listing": self._edit_listing,
            "remove_listing": self._remove_listing,
            "set_visibility": self._set_visibility,
            "send_message": self._send_message,
            "create_offer": self._create_offer,
            "respond_offer": self._respond_offer,
            "request_label": self._request_label,
        }
        handler = handlers.get(action)
        if not handler:
            raise VintiredProblem(code="unknown_job", message=f"Unknown job action {action!r}.", status_code=422)
        return handler(payload, job["id"])

    def list_jobs(self, *, cursor: str | None, limit: int, state: str | None) -> dict[str, Any]:
        offset = 0
        if cursor:
            payload = decode_cursor(cursor)
            offset = int(payload.get("o", 0))
        where = ""
        params: list[Any] = []
        if state:
            where = "WHERE state=?"
            params.append(state)
        rows = self.store.query(
            f"SELECT body FROM jobs {where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            (*params, limit + 1, offset),
        )
        has_more = len(rows) > limit
        rows = rows[:limit]
        items = [self._public_job(json.loads(row["body"])) for row in rows]
        next_cursor = encode_cursor({"o": offset + limit}) if has_more else None
        return _clean_optional({"items": items, "nextCursor": next_cursor})

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        job = self.store.get_job(job_id)
        return self._public_job(job) if job else None

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        job = self.store.get_job(job_id)
        if not job:
            raise NotFound("Job")
        if job.get("state") not in ("queued", "scheduled"):
            raise Conflict("job_not_cancellable", "Only queued or scheduled jobs can be cancelled.")
        job = self.store.update_job(job_id, {"state": "cancelled", "completedAt": utc_now()})
        if job.get("action") == "publish_draft":
            draft_id = (job.get("_payload") or {}).get("draftId")
            row = self.store.one("SELECT * FROM drafts WHERE id=?", (draft_id,)) if draft_id else None
            if row and row["state"] in ("publishing", "scheduled"):
                self._set_draft_state(draft_id, "draft")
        return self._public_job(job)

    # -- account ------------------------------------------------------------

    def account(self) -> dict[str, Any]:
        features = [
            "inventory", "sync", "schedule", "upload", "catalog", "publish", "edit", "visibility",
            "delete", "messages", "offers", "orders", "labels", "tracking", "notifications",
            "research", "reports",
        ]
        if self.settings.auto_sync_seconds > 0:
            features.append("autoSync")
        base: dict[str, Any] = {
            "workspaceId": self.settings.workspace_id,
            "country": "IT",
            "locale": self.settings.locale,
            "currency": "EUR",
            "features": features,
        }
        last_sync = self.store.get_setting("lastSuccessfulSyncAt")
        if last_sync:
            base["lastSuccessfulSyncAt"] = last_sync
        health = self.client.verify_connection()
        state = health.get("state")
        if state == "connected":
            me = health.get("user") or {}
            if not me.get("id"):
                base.update({
                    "state": "needs_attention",
                    "features": [],
                    "reason": "connected: Vinted accepted the session but did not return a seller identity.",
                })
                return base
            base.update({"state": "connected"})
            if health.get("reason"):
                base["reason"] = str(health["reason"])
            if me.get("login"):
                base["displayName"] = str(me["login"])
            if me.get("profile_url"):
                base["profileUrl"] = str(me["profile_url"])
            elif me.get("id"):
                base["profileUrl"] = f"{self.client.web}/member/{me['id']}"
            return base
        if state == "disconnected":
            base.update({
                "state": "disconnected",
                "features": [],
                "reason": str(health.get("reason") or "disconnected: No Vinted session is connected."),
            })
            return base
        if state == "expired":
            base.update({
                "state": "expired",
                "features": [],
                "reason": str(health.get("reason") or "expired: Vinted rejected the stored session."),
            })
            return base
        base.update({
            "state": "needs_attention",
            "features": features,
            "reason": str(health.get("reason") or "temporarily_unavailable: Vinted could not be verified."),
        })
        return base

    def disconnect(self) -> None:
        """Revoke the local connection without touching marketplace listings."""
        for row in self.store.query("SELECT id FROM jobs WHERE state IN ('queued','scheduled')"):
            self.store.update_job(row["id"], {"state": "cancelled", "completedAt": utc_now()})
        self.store.set_setting("accountDisconnectedAt", utc_now())
        try:
            self.settings.session_file.unlink(missing_ok=True)
        except OSError:
            pass
        self.client.reload_session()

    # -- sync / changes -----------------------------------------------------

    def start_sync(self, body: dict[str, Any]) -> dict[str, Any]:
        return self.enqueue_job("sync", {"mode": body.get("mode", "full"), "resources": body.get("resources")})

    def checkpoint(self) -> dict[str, Any]:
        cursor, as_of = self.store.change_checkpoint()
        return {"cursor": cursor, "asOf": as_of}

    def changes(self, *, after: str, limit: int) -> dict[str, Any]:
        events, cursor, has_more = self.store.list_changes(after, limit)
        return {"events": events, "cursor": cursor, "hasMore": has_more}

    # -- catalog ------------------------------------------------------------

    def _load_catalogs(self) -> list[dict[str, Any]]:
        if self._catalogs is not None:
            return self._catalogs
        payload = self.client.categories_payload()
        flat = flatten_catalogs(payload.get("catalogs") or [])
        self._catalogs = flat
        self._catalog_map = {str(item["id"]): item for item in flat}
        children: dict[str | None, list[dict[str, Any]]] = {}
        for item in flat:
            children.setdefault(item.get("parentId"), []).append(item)
        self._catalog_children = children
        return flat

    def _category_public(self, raw: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": f"cat_{raw['id']}",
            "name": raw["title"],
            "leaf": bool(raw["leaf"]),
        }
        if raw.get("parentId"):
            out["parentId"] = f"cat_{raw['parentId']}"
        return out

    def list_categories(self, *, cursor: str | None, limit: int, parent: str | None, q: str | None) -> dict[str, Any]:
        flat = self._load_catalogs()
        if q:
            try:
                ids = self.client.category_search(q)
            except VintiredProblem:
                ids = []
            if ids:
                wanted = {str(x) for x in ids}
                items = [self._catalog_map[x] for x in wanted if x in self._catalog_map]
            else:
                needle = q.lower()
                items = [c for c in flat if needle in c["title"].lower() and c["leaf"]]
        elif parent:
            child = parent[len("cat_") :] if parent.startswith("cat_") else parent
            items = list(self._catalog_children.get(child, []))
        else:
            items = list(self._catalog_children.get(None, []))
        if q and parent:
            needle = parent[len("cat_") :] if parent.startswith("cat_") else parent
            allowed = {c["id"] for c in self._catalog_children.get(needle, [])}
            items = [c for c in items if c["id"] in allowed]
        fingerprint = filter_fingerprint(parent=parent, q=q)
        page_items, next_cursor = self._paginate(items, cursor, limit, fingerprint)
        return _clean_optional({"items": [self._category_public(c) for c in page_items], "nextCursor": next_cursor})

    def _paginate(self, items: list[Any], cursor: str | None, limit: int, fingerprint: str) -> tuple[list[Any], str | None]:
        offset = 0
        if cursor:
            payload = decode_cursor(cursor)
            if payload.get("f") != fingerprint:
                raise VintiredProblem(code="invalid_cursor", message="The cursor belongs to different filters.", status_code=400)
            offset = int(payload.get("o", 0))
        page = items[offset : offset + limit]
        next_cursor = encode_cursor({"o": offset + limit, "f": fingerprint}) if offset + limit < len(items) else None
        return page, next_cursor

    @staticmethod
    def _flatten_options(options: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for option in options:
            children = option.get("options") or []
            if children:
                out.extend(VintiredService._flatten_options(children))
            elif option.get("id") is not None:
                out.append(option)
        return out

    @staticmethod
    def _field_kind(config: dict[str, Any]) -> str:
        selection = str(config.get("selection_type") or "").lower()
        display = str(config.get("display_type") or "").lower()
        if selection == "multiple":
            return "multiple_choice"
        if config.get("options"):
            return "choice"
        if "text" in display or "string" in display:
            return "text"
        if "number" in display or "integer" in display:
            return "integer"
        if any(token in display for token in ("boolean", "checkbox", "toggle")):
            return "boolean"
        return "choice"

    def _choice_id(self, code: str, raw_id: Any) -> str:
        if code in ("condition", "conditions"):
            return f"condition_{raw_id}"
        if code == "brand":
            return f"brand_{raw_id}"
        if code == "size":
            return f"size_{raw_id}"
        if code in ("color", "colors"):
            return f"color_{raw_id}"
        return f"attr_{code}_{raw_id}"

    def _package_size_choices(self, category_id: int) -> list[dict[str, str]]:
        try:
            payload = self.client.package_sizes(category_id)
        except VintiredProblem:
            return []
        if isinstance(payload, list):
            sizes = payload
        elif isinstance(payload, dict):
            sizes = payload.get("package_sizes") or payload.get("sizes") or payload.get("packageSizes") or []
        else:
            sizes = []
        out: list[dict[str, str]] = []
        for size in sizes:
            if not isinstance(size, dict) or size.get("id") is None:
                continue
            label = size.get("title") or size.get("name") or size.get("label") or str(size.get("id"))
            out.append({"id": f"parcel_{size['id']}", "label": str(label)})
        return out

    def requirements(self, category_id: int) -> dict[str, Any]:
        cached = self._requirements_cache.get(category_id)
        if cached and time.monotonic() - cached[0] < 300:
            return cached[1]
        attributes = self.client.upload_attributes(category_id)
        fields: list[dict[str, Any]] = []
        seen: set[str] = set()
        has_native_color = False
        for raw in attributes:
            code = raw.get("code")
            config = raw.get("configuration") or {}
            if not code:
                continue
            if code == "color":
                has_native_color = True
            # Brand and color are carried by dedicated fields in Vinted's
            # upload form even though they appear in the attribute list.
            if code in ("brand", "color"):
                continue
            field_key = "colors" if code == "color" else code
            seen.add(field_key)
            default_label = {"size": "Taglia", "condition": "Condizioni", "colors": "Colori"}.get(field_key, code)
            label = config.get("title") or default_label
            kind = self._field_kind(config)
            field: dict[str, Any] = {
                "key": field_key,
                "label": str(label),
                "required": bool(config.get("required")),
                "kind": kind,
            }
            options = self._flatten_options(config.get("options") or [])
            if options:
                field["choices"] = [
                    {"id": self._choice_id(field_key, o["id"]), "label": str(o.get("title") or o["id"])}
                    for o in options
                ]
            fields.append(field)
        if "brand" not in seen:
            fields.append({"key": "brand", "label": "Brand", "required": True, "kind": "choice"})
        if "condition" not in seen:
            fields.append({
                "key": "condition",
                "label": "Condizioni",
                "required": True,
                "kind": "choice",
                "choices": [
                    {"id": f"condition_{i}", "label": label}
                    for i, label in attr.CONDITION_LABELS.items()
                ],
            })
        if "size" not in seen:
            fields.append({"key": "size", "label": "Taglia", "required": False, "kind": "choice"})
        if "colors" not in seen and "color" not in seen:
            try:
                colors = self.client.colors()
            except VintiredProblem:
                colors = []
            fields.append({
                "key": "colors",
                "label": "Colori",
                "required": has_native_color,
                "kind": "multiple_choice",
                "choices": [{"id": f"color_{c['id']}", "label": str(c.get("title") or c["id"])} for c in colors],
            })
        if "parcelSize" not in seen and "package_size" not in seen:
            fields.append({
                "key": "parcelSize",
                "label": "Dimensione pacco",
                "required": False,
                "kind": "choice",
                "choices": self._package_size_choices(category_id),
            })
        result: dict[str, Any] = {
            "categoryId": f"cat_{category_id}",
            "fields": fields,
            "minPhotos": 1,
            "maxPhotos": 20,
            "maxTitleLength": 255,
            "maxDescriptionLength": 3000,
        }
        self._requirements_cache[category_id] = (time.monotonic(), result)
        return result

    def list_choices(self, category_id: int, field_key: str, *, cursor: str | None, limit: int, q: str | None) -> dict[str, Any]:
        choices: list[dict[str, Any]] = []
        if field_key == "brand":
            # Vinted's dedicated "List without brand" option is brand id 1.
            # It is not returned by the brand search endpoint, so expose it
            # explicitly. Do not cache its display label as a real brand name:
            # the upload body for an unbranded item has brand_id=1, brand="".
            choices.append({"id": "brand_1", "label": "List without brand"})
            for brand in self.client.brands(q or "", category_id):
                label = str(brand.get("title") or brand["id"])
                self.store.cache_brand(int(brand["id"]), label)
                choices.append({"id": f"brand_{brand['id']}", "label": label})
        elif field_key in ("colors", "color"):
            for color in self.client.colors():
                label = str(color.get("title") or color["id"])
                if q and q.lower() not in label.lower():
                    continue
                choices.append({"id": f"color_{color['id']}", "label": label})
        elif field_key == "condition":
            choices = [{"id": f"condition_{i}", "label": label} for i, label in attr.CONDITION_LABELS.items()]
        else:
            requirements = self.requirements(category_id)
            wanted = {
                "parcelSize": {"parcelSize", "packageSize", "package_size"},
                "packageSize": {"parcelSize", "packageSize", "package_size"},
                "package_size": {"parcelSize", "packageSize", "package_size"},
                "size": {"size"},
            }.get(field_key, {field_key})
            for field in requirements.get("fields", []):
                if field.get("key") in wanted:
                    choices = list(field.get("choices") or [])
                    break
        if q:
            needle = q.lower()
            choices = [c for c in choices if needle in c["label"].lower()]
        fingerprint = filter_fingerprint(category=category_id, field=field_key, q=q)
        page, next_cursor = self._paginate(choices, cursor, limit, fingerprint)
        return _clean_optional({"items": page, "nextCursor": next_cursor})

    # -- media --------------------------------------------------------------

    def _media_path(self, media_id: str, content_type: str) -> Path:
        ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}.get(content_type, ".bin")
        return self._media_root / f"{media_id}{ext}"

    def save_media(self, data: bytes, content_type: str | None = None, filename: str | None = None) -> dict[str, Any]:
        if len(data) > MAX_MEDIA_BYTES:
            raise VintiredProblem(code="media_too_large", message="The photo exceeds the 12 MB limit.", status_code=413)
        try:
            with Image.open(io.BytesIO(data)) as image:
                image.verify()
            with Image.open(io.BytesIO(data)) as image:
                width, height = image.size
                detected = (image.format or "").lower()
        except Exception as exc:
            raise VintiredProblem(code="invalid_media", message="The uploaded file is not a valid image.", status_code=422) from exc
        mime = {"jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}.get(detected)
        if not mime:
            raise VintiredProblem(code="unsupported_media", message="Only JPEG, PNG and WebP photos are supported.", status_code=415)
        media_id = new_id("img")
        path = self._media_path(media_id, mime)
        path.write_bytes(data)
        self.store.upsert("media", {
            "id": media_id,
            "path": str(path),
            "remote_url": None,
            "content_type": mime,
            "width": width,
            "height": height,
            "bytes": len(data),
            "created_at": utc_now(),
            "expires_at": None,
            "vinted_photo_id": None,
            "upload_session_id": None,
        })
        return self.get_media(media_id)

    def get_media_row(self, media_id: str) -> dict[str, Any]:
        row = self.store.one("SELECT * FROM media WHERE id=?", (media_id,))
        if not row:
            raise NotFound("Media")
        return row

    def get_media(self, media_id: str) -> dict[str, Any]:
        return media_body(self.get_media_row(media_id))

    def read_media_bytes(self, media_id: str) -> tuple[bytes, str, dict[str, Any]]:
        row = self.get_media_row(media_id)
        path = Path(row["path"]) if row.get("path") else None
        if path and path.is_file():
            return path.read_bytes(), row["content_type"], row
        if row.get("remote_url"):
            data, content_type = self.client.fetch_url(row["remote_url"])
            try:
                with Image.open(io.BytesIO(data)) as image:
                    width, height = image.size
                    detected = (image.format or "").lower()
            except Exception:
                width, height, detected = row.get("width"), row.get("height"), ""
            mime = {"jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}.get(detected) or content_type
            if mime not in ALLOWED_IMAGE_TYPES:
                mime = row.get("content_type") or "image/jpeg"
            local = self._media_path(media_id, mime)
            local.write_bytes(data)
            self.store.upsert("media", {
                **row,
                "path": str(local),
                "content_type": mime,
                "width": width,
                "height": height,
                "bytes": len(data),
            })
            row = self.get_media_row(media_id)
            return data, row["content_type"], row
        raise NotFound("Media file")

    def _ensure_local_media(self, media_id: str) -> Path:
        row = self.get_media_row(media_id)
        if row.get("path") and Path(row["path"]).is_file():
            return Path(row["path"])
        data, _mime, row = self.read_media_bytes(media_id)
        return Path(row["path"])

    def _remote_media_from_vinted_photo(self, photo: dict[str, Any]) -> str | None:
        vinted_id = photo.get("id")
        url = photo.get("url") or photo.get("full_size_url") or next(
            (thumb.get("url") for thumb in photo.get("thumbnails") or [] if thumb.get("url")), None
        )
        if not url:
            return None
        if vinted_id is None:
            media_id = new_id("img")
        else:
            media_id = f"img_v_{vinted_id}"
        existing = self.store.one("SELECT id, path FROM media WHERE id=?", (media_id,))
        if existing:
            return media_id
        suffix = Path(urlsplit_path(url)).suffix.lower()
        content_type = mimetypes.guess_type(f"x{suffix}")[0] or "image/jpeg"
        if content_type not in ALLOWED_IMAGE_TYPES:
            content_type = "image/jpeg"
        width = photo.get("width")
        height = photo.get("height")
        self.store.upsert("media", {
            "id": media_id,
            "path": None,
            "remote_url": url,
            "content_type": content_type,
            "width": width,
            "height": height,
            "bytes": 1,
            "created_at": utc_now(),
            "expires_at": None,
            "vinted_photo_id": str(vinted_id) if vinted_id is not None else None,
            "upload_session_id": None,
        })
        return media_id

    # -- drafts -------------------------------------------------------------

    def _draft_ids(self, photo_ids: list[str] | None) -> list[str] | None:
        if photo_ids is None:
            return None
        for media_id in photo_ids:
            self.get_media_row(media_id)
        return list(photo_ids)

    def _draft_from_input(self, input_body: dict[str, Any]) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        for key in ("title", "description", "price", "attributes", "local"):
            if key in input_body and input_body[key] is not None:
                fields[key] = input_body[key]
        if "categoryId" in input_body and input_body["categoryId"] is not None:
            fields["category_id"] = input_body["categoryId"]
        if "photoIds" in input_body and input_body["photoIds"] is not None:
            fields["photo_ids"] = self._draft_ids(input_body["photoIds"])
        return fields

    def _draft_row(self, draft_id: str) -> dict[str, Any]:
        row = self.store.one("SELECT * FROM drafts WHERE id=?", (draft_id,))
        if not row:
            raise NotFound("Draft")
        return row

    def get_draft(self, draft_id: str) -> dict[str, Any]:
        return json.loads(self._draft_row(draft_id)["body"])

    def list_drafts(self, *, cursor: str | None, limit: int, state: str | None) -> dict[str, Any]:
        where = "WHERE state=?" if state else ""
        params: list[Any] = [state] if state else []
        rows = self.store.query(f"SELECT body FROM drafts {where} ORDER BY updated_at DESC, id DESC", tuple(params))
        items = [json.loads(row["body"]) for row in rows]
        fingerprint = filter_fingerprint(state=state)
        page, next_cursor = self._paginate(items, cursor, limit, fingerprint)
        return _clean_optional({"items": page, "nextCursor": next_cursor})

    def create_draft(self, input_body: dict[str, Any]) -> dict[str, Any]:
        fields = self._draft_from_input(input_body)
        if not fields:
            raise VintiredProblem(
                code="empty_draft",
                message="Provide at least one draft field.",
                status_code=422,
            )
        now = utc_now()
        draft_id = new_id("drf")
        body = draft_body(draft_id=draft_id, revision=1, updated_at=now, state="draft", **fields)
        revision = 1
        self._save_draft_row(body, revision, now, "draft", None)
        self.store.emit_change("draft", draft_id, revision)
        return body

    def _save_draft_row(self, body: dict[str, Any], revision: int, now: str, state: str, listing_id: str | None) -> None:
        self.store.upsert("drafts", {
            "id": body["id"],
            "revision": revision,
            "updated_at": now,
            "state": state,
            "listing_id": listing_id,
            "title": body.get("title"),
            "category_id": body.get("categoryId"),
            "body": json.dumps(body, ensure_ascii=False),
        })

    def replace_draft(self, draft_id: str, expected_revision: int, input_body: dict[str, Any]) -> dict[str, Any]:
        row = self._draft_row(draft_id)
        self.store.assert_revision(int(row["revision"]), expected_revision)
        if row["state"] in ("publishing", "published"):
            raise Conflict("draft_locked", "A draft that is publishing or already published cannot be replaced.")
        fields = self._draft_from_input(input_body)
        now = utc_now()
        body = draft_body(
            draft_id=draft_id,
            revision=int(row["revision"]) + 1,
            updated_at=now,
            state=row["state"],
            listing_id=row["listing_id"],
            **fields,
        )
        self._save_draft_row(body, body["revision"], now, row["state"], row["listing_id"])
        self.store.emit_change("draft", draft_id, body["revision"])
        return body

    def delete_draft(self, draft_id: str, expected_revision: int) -> None:
        row = self._draft_row(draft_id)
        self.store.assert_revision(int(row["revision"]), expected_revision)
        if row["state"] in ("publishing", "published"):
            raise Conflict("draft_locked", "A draft that is publishing or already published cannot be deleted.")
        self.store.delete("drafts", "id", draft_id)
        self.store.emit_change("draft", draft_id, int(row["revision"]), kind="deleted")

    def _retired_rules(self) -> list[dict[str, Any]]:
        rules: list[dict[str, Any]] = []
        try:
            stored = json.loads(self.store.get_setting("retiredListings", "[]"))
            if isinstance(stored, list):
                rules.extend(rule for rule in stored if isinstance(rule, dict))
        except (TypeError, ValueError):
            pass
        path = self.settings.data_dir / "retired-listings.json"
        try:
            file_rules = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            file_rules = []
        if isinstance(file_rules, list):
            indexed = {str(rule.get("listingId")) for rule in rules if rule.get("listingId")}
            for rule in file_rules:
                if isinstance(rule, dict) and str(rule.get("listingId")) not in indexed:
                    rules.append(rule)
        return rules

    def _retired_listing(self, draft: dict[str, Any]) -> str | None:
        rules = self._retired_rules()
        if not rules:
            return None
        for rule in rules:
            if draft["id"] == rule.get("draftId") or set(draft.get("photoIds") or []) & set(rule.get("photoIds") or []):
                return str(rule.get("listingId") or "deleted")
        for photo_id in draft.get("photoIds") or []:
            media = self.store.one("SELECT path FROM media WHERE id=?", (photo_id,))
            if not media or not media["path"] or not Path(media["path"]).is_file():
                continue
            digest = hashlib.sha256(Path(media["path"]).read_bytes()).hexdigest()
            for rule in rules:
                if digest in (rule.get("hashes") or []):
                    return str(rule.get("listingId") or "deleted")
        return None

    def validate_draft(self, draft_id: str, expected_revision: int | None = None) -> dict[str, Any]:
        draft = self.get_draft(draft_id)
        if expected_revision is not None and int(draft["revision"]) != int(expected_revision):
            raise Conflict("revision_conflict", "Refresh the draft before validating it.", current_revision=int(draft["revision"]))
        errors: list[dict[str, Any]] = []
        warnings: list[dict[str, Any]] = []
        retired = self._retired_listing(draft)
        if retired:
            errors.append({"field": "/photoIds", "code": "retired_listing",
                           "message": f"These photos belong to deleted listing {retired}. Reposting is blocked."})
            return {"revision": draft["revision"], "valid": False, "errors": errors, "warnings": []}
        if not draft.get("title"):
            errors.append({"field": "/title", "message": "Title is required.", "code": "required"})
        if draft.get("description") is None:
            warnings.append({"field": "/description", "message": "A description is recommended.", "code": "recommended"})
        price = draft.get("price") or {}
        if not price.get("amountMinor"):
            errors.append({"field": "/price", "message": "A positive price is required.", "code": "required"})
        photo_ids = draft.get("photoIds") or []
        if len(photo_ids) < 1:
            errors.append({"field": "/photoIds", "message": "At least one photo is required.", "code": "required"})
        if len(photo_ids) > 20:
            errors.append({"field": "/photoIds", "message": "At most 20 photos are allowed.", "code": "max_items"})
        for media_id in photo_ids:
            try:
                self.get_media_row(media_id)
            except NotFound:
                errors.append({"field": "/photoIds", "message": f"Unknown media {media_id}.", "code": "not_found"})
        category = draft.get("categoryId")
        if not category:
            errors.append({"field": "/categoryId", "message": "A category is required.", "code": "required"})
        else:
            try:
                category_id = parse_int_id(category, "cat")
                requirements = self.requirements(category_id)
                provided = draft.get("attributes") or {}
                for field in requirements.get("fields", []):
                    if field.get("required") and field["key"] not in provided:
                        errors.append({
                            "field": f"/attributes/{field['key']}",
                            "message": f"{field['label']} is required.",
                            "code": "required",
                        })
                parsed = attr.parse_vinted_attributes(provided)
                if parsed["conditionId"] is None:
                    warnings.append({"field": "/attributes/condition", "message": "Condition was not selected.", "code": "recommended"})
            except VintiredProblem as exc:
                errors.append({"field": "/categoryId", "message": exc.message, "code": exc.code})
        return {
            "revision": int(draft["revision"]),
            "valid": not errors,
            "errors": errors,
            "warnings": warnings,
        }

    def _set_draft_state(self, draft_id: str, state: str) -> dict[str, Any]:
        row = self._draft_row(draft_id)
        body = json.loads(row["body"])
        now = utc_now()
        body["revision"] = int(row["revision"]) + 1
        body["updatedAt"] = now
        body["state"] = state
        self._save_draft_row(body, body["revision"], now, state, row["listing_id"])
        self.store.emit_change("draft", draft_id, body["revision"])
        return body

    def publish_draft(self, draft_id: str, expected_revision: int, publish_at: str | None) -> dict[str, Any]:
        row = self._draft_row(draft_id)
        self.store.assert_revision(int(row["revision"]), expected_revision)
        if row["state"] in ("published", "publishing", "scheduled"):
            raise Conflict("draft_already_submitted", "This draft has already been submitted for publication.")
        if row["state"] == "needs_review":
            raise Conflict("draft_needs_review", "The previous outcome is uncertain. Reconcile the draft before trying again.")
        now = utc_now()
        new_revision = int(row["revision"]) + 1
        scheduled = _norm_dt(publish_at) if publish_at else None
        state = "scheduled" if scheduled and scheduled > now else "publishing"
        body = self.get_draft(draft_id)
        if self._retired_listing(body):
            raise Conflict("retired_listing", "This listing was deleted. Reposting is blocked.")
        # Fail before claiming the draft or creating a job. This is a read, so
        # an expired/blocked session cannot leave a half-submitted publication.
        self.client.me(fresh=True)
        body.update({"revision": new_revision, "updatedAt": now, "state": state})
        with self.store.connect() as conn:
            claimed = conn.execute(
                "UPDATE drafts SET state=?,revision=?,updated_at=?,body=? WHERE id=? AND revision=? AND state='draft'",
                (state, new_revision, now, json.dumps(body, ensure_ascii=False), draft_id, expected_revision),
            )
            if claimed.rowcount != 1:
                raise Conflict("draft_already_submitted", "Draft changed or already submitted. Refresh Studio.")
        self.store.emit_change("draft", draft_id, new_revision)
        job = self.enqueue_job(
            "publish_draft",
            {"draftId": draft_id, "expectedRevision": new_revision, "publishAt": scheduled},
            scheduled_at=scheduled if state == "scheduled" else None,
        )
        return job

    # -- listings (local reads/writes) --------------------------------------

    def _listing_row(self, listing_id: str) -> dict[str, Any]:
        row = self.store.one("SELECT * FROM listings WHERE id=?", (listing_id,))
        if not row and listing_id.isdigit():
            row = self.store.one("SELECT * FROM listings WHERE marketplace_id=?", (listing_id,))
        if not row:
            raise NotFound("Listing")
        return row

    def _save_listing_body(self, body: dict[str, Any], *, q_text: str | None = None, sku: str | None = None) -> None:
        price = body.get("price") or {}
        local = body.get("local") or {}
        text = " ".join(str(x or "") for x in (body.get("title"), body.get("description"), sku or local.get("sku"), body.get("marketplaceId")))
        self.store.upsert("listings", {
            "id": body["id"],
            "marketplace_id": body["marketplaceId"],
            "revision": int(body["revision"]),
            "updated_at": body["updatedAt"],
            "state": body["state"],
            "title": body["title"],
            "description": body.get("description"),
            "category_id": body.get("categoryId"),
            "price_minor": price.get("amountMinor"),
            "currency": price.get("currency"),
            "attributes": json.dumps(body.get("attributes"), ensure_ascii=False) if body.get("attributes") is not None else None,
            "photo_ids": json.dumps(body.get("photoIds"), ensure_ascii=False) if body.get("photoIds") is not None else None,
            "local": json.dumps(local, ensure_ascii=False) if local else None,
            "body": json.dumps(body, ensure_ascii=False),
            "marketplace_url": body.get("marketplaceUrl"),
            "listed_at": body.get("listedAt"),
            "last_seen_at": body.get("lastSeenAt"),
            "views": body.get("views"),
            "favorites": body.get("favorites"),
            "sku": sku if sku is not None else local.get("sku"),
            "q_text": text.lower(),
        })

    def list_listings(self, *, cursor: str | None, limit: int, state: str | None, q: str | None,
                      updated_since: str | None, sku: str | None) -> dict[str, Any]:
        conditions: list[str] = []
        params: list[Any] = []
        if state:
            conditions.append("state=?")
            params.append(state)
        if q:
            conditions.append("q_text LIKE ?")
            params.append(f"%{q.lower()}%")
        if updated_since:
            conditions.append("updated_at >= ?")
            params.append(_norm_dt(updated_since))
        if sku:
            conditions.append("sku=?")
            params.append(sku)
        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        offset = 0
        fingerprint = filter_fingerprint(state=state, q=q, updatedSince=updated_since, sku=sku)
        if cursor:
            payload = decode_cursor(cursor)
            if payload.get("f") != fingerprint:
                raise VintiredProblem(code="invalid_cursor", message="The cursor belongs to different filters.", status_code=400)
            offset = int(payload.get("o", 0))
        rows = self.store.query(
            f"SELECT body FROM listings {where} ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
            (*params, limit + 1, offset),
        )
        has_more = len(rows) > limit
        rows = rows[:limit]
        items = [json.loads(row["body"]) for row in rows]
        next_cursor = encode_cursor({"o": offset + limit, "f": fingerprint}) if has_more else None
        return _clean_optional({"items": items, "nextCursor": next_cursor})

    def get_listing(self, listing_id: str) -> dict[str, Any]:
        return json.loads(self._listing_row(listing_id)["body"])

    def update_listing(self, listing_id: str, body: dict[str, Any]) -> dict[str, Any]:
        row = self._listing_row(listing_id)
        expected_revision = int(body.get("expectedRevision", 0))
        self.store.assert_revision(int(row["revision"]), expected_revision)
        changes = body.get("changes") or {}
        if not changes:
            raise VintiredProblem(code="empty_changes", message="At least one listing field must be supplied.", status_code=422)
        allowed = {"title", "description", "price", "categoryId", "attributes", "photoIds"}
        unknown = set(changes) - allowed
        if unknown:
            raise VintiredProblem(
                code="unsupported_fields",
                message=f"Unsupported listing fields: {', '.join(sorted(unknown))}.",
                status_code=422,
            )
        if "photoIds" in changes:
            self._draft_ids(changes["photoIds"])
        return self.enqueue_job("edit_listing", {
            "listingId": row["id"],
            "expectedRevision": int(row["revision"]),
            "changes": changes,
        })

    def remove_listing(self, listing_id: str, expected_revision: int) -> dict[str, Any]:
        row = self._listing_row(listing_id)
        self.store.assert_revision(int(row["revision"]), expected_revision)
        if row["state"] == "removed":
            raise Conflict("already_removed", "This listing is already removed.")
        return self.enqueue_job("remove_listing", {
            "listingId": row["id"],
            "expectedRevision": int(row["revision"]),
        })

    def set_local_details(self, listing_id: str, expected_revision: int, local: dict[str, Any]) -> dict[str, Any]:
        row = self._listing_row(listing_id)
        self.store.assert_revision(int(row["revision"]), expected_revision)
        body = json.loads(row["body"])
        now = utc_now()
        body["local"] = local
        body["revision"] = int(row["revision"]) + 1
        body["updatedAt"] = now
        self._save_listing_body(body, sku=local.get("sku"))
        self.store.emit_change("listing", body["id"], body["revision"])
        return body

    def set_visibility(self, listing_id: str, expected_revision: int, visible: bool) -> dict[str, Any]:
        row = self._listing_row(listing_id)
        self.store.assert_revision(int(row["revision"]), expected_revision)
        return self.enqueue_job("set_visibility", {
            "listingId": row["id"],
            "expectedRevision": int(row["revision"]),
            "visible": bool(visible),
        })

    # -- orders -------------------------------------------------------------

    def _order_row(self, order_id: str) -> dict[str, Any]:
        row = self.store.one("SELECT * FROM orders WHERE id=?", (order_id,))
        if not row and order_id.startswith("ord_"):
            row = self.store.one("SELECT * FROM orders WHERE marketplace_id=?", (order_id[4:],))
        if not row:
            raise NotFound("Order")
        return row

    def list_orders(self, *, cursor: str | None, limit: int, state: str | None,
                    updated_since: str | None, ship_before: str | None) -> dict[str, Any]:
        conditions: list[str] = []
        params: list[Any] = []
        if state:
            conditions.append("state=?")
            params.append(state)
        if updated_since:
            conditions.append("updated_at >= ?")
            params.append(_norm_dt(updated_since))
        if ship_before:
            conditions.append("ship_by IS NOT NULL AND ship_by < ?")
            params.append(_norm_dt(ship_before))
        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        offset = 0
        fingerprint = filter_fingerprint(state=state, updatedSince=updated_since, shipBefore=ship_before)
        if cursor:
            payload = decode_cursor(cursor)
            if payload.get("f") != fingerprint:
                raise VintiredProblem(code="invalid_cursor", message="The cursor belongs to different filters.", status_code=400)
            offset = int(payload.get("o", 0))
        rows = self.store.query(
            f"SELECT body FROM orders {where} ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
            (*params, limit + 1, offset),
        )
        has_more = len(rows) > limit
        rows = rows[:limit]
        next_cursor = encode_cursor({"o": offset + limit, "f": fingerprint}) if has_more else None
        return _clean_optional({"items": [json.loads(row["body"]) for row in rows], "nextCursor": next_cursor})

    def get_order(self, order_id: str) -> dict[str, Any]:
        return json.loads(self._order_row(order_id)["body"])

    def set_packing(self, order_id: str, expected_revision: int, packing: str) -> dict[str, Any]:
        row = self._order_row(order_id)
        self.store.assert_revision(int(row["revision"]), expected_revision)
        body = json.loads(row["body"])
        body["packing"] = packing
        body["revision"] = int(row["revision"]) + 1
        body["updatedAt"] = utc_now()
        self.store.upsert("orders", {
            "id": body["id"], "marketplace_id": body.get("marketplaceId"), "revision": body["revision"],
            "updated_at": body["updatedAt"], "state": body["state"], "placed_at": body.get("placedAt"),
            "ship_by": body.get("shipBy"), "conversation_id": body.get("conversationId"),
            "packing": packing, "label_id": body.get("labelId"), "needs_review": 1 if body.get("needsReview") else 0,
            "source": body.get("source"), "body": json.dumps(body, ensure_ascii=False),
        })
        self.store.emit_change("order", body["id"], body["revision"])
        return body

    # -- conversations / messages / offers ----------------------------------

    def _conversation_row(self, conversation_id: str) -> dict[str, Any]:
        row = self.store.one("SELECT * FROM conversations WHERE id=?", (conversation_id,))
        if not row:
            raise NotFound("Conversation")
        return row

    def list_conversations(self, *, cursor: str | None, limit: int, unread_only: bool | None,
                           listing_id: str | None) -> dict[str, Any]:
        rows = self.store.query("SELECT * FROM conversations ORDER BY last_message_at DESC, id DESC")
        if unread_only:
            rows = [r for r in rows if int(r.get("unread_count") or 0) > 0]
        if listing_id:
            wanted = listing_id
            rows = [r for r in rows if wanted in (json.loads(r.get("listing_ids") or "[]"))]
        items = [json.loads(r["body"]) for r in rows]
        fingerprint = filter_fingerprint(unreadOnly=unread_only, listingId=listing_id)
        page, next_cursor = self._paginate(items, cursor, limit, fingerprint)
        return _clean_optional({"items": page, "nextCursor": next_cursor})

    def get_conversation(self, conversation_id: str) -> dict[str, Any]:
        return json.loads(self._conversation_row(conversation_id)["body"])

    def list_messages(self, conversation_id: str, *, cursor: str | None, limit: int) -> dict[str, Any]:
        self._conversation_row(conversation_id)
        rows = self.store.query(
            "SELECT body FROM messages WHERE conversation_id=? ORDER BY sent_at ASC, id ASC",
            (conversation_id,),
        )
        items = [json.loads(r["body"]) for r in rows]
        fingerprint = filter_fingerprint(conversationId=conversation_id)
        page, next_cursor = self._paginate(items, cursor, limit, fingerprint)
        return _clean_optional({"items": page, "nextCursor": next_cursor})

    def get_message(self, conversation_id: str, message_id: str) -> dict[str, Any]:
        row = self.store.one(
            "SELECT body FROM messages WHERE id=? AND conversation_id=?",
            (message_id, conversation_id),
        )
        if not row:
            raise NotFound("Message")
        return json.loads(row["body"])

    def send_message(self, conversation_id: str, body: dict[str, Any]) -> dict[str, Any]:
        self._conversation_row(conversation_id)
        text = body.get("text")
        if not text or not str(text).strip():
            raise VintiredProblem(code="empty_message", message="A reply must contain text.", status_code=422)
        photo_ids = body.get("photoIds") or []
        for photo_id in photo_ids:
            self.get_media_row(photo_id)
        return self.enqueue_job("send_message", {
            "conversationId": conversation_id,
            "text": str(text),
            "photoIds": photo_ids,
            "replyTo": body.get("replyTo"),
        })

    def list_offers(self, *, cursor: str | None, limit: int, conversation_id: str | None, state: str | None) -> dict[str, Any]:
        conditions: list[str] = []
        params: list[Any] = []
        if conversation_id:
            conditions.append("conversation_id=?")
            params.append(conversation_id)
        if state:
            conditions.append("state=?")
            params.append(state)
        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        rows = self.store.query(
            f"SELECT body FROM offers {where} ORDER BY updated_at DESC, id DESC",
            tuple(params),
        )
        items = [_strip_private(json.loads(r["body"])) for r in rows]
        fingerprint = filter_fingerprint(conversationId=conversation_id, state=state)
        page, next_cursor = self._paginate(items, cursor, limit, fingerprint)
        return _clean_optional({"items": page, "nextCursor": next_cursor})

    def _offer_row(self, offer_id: str) -> dict[str, Any]:
        row = self.store.one("SELECT body FROM offers WHERE id=?", (offer_id,))
        if not row:
            raise NotFound("Offer")
        return json.loads(row["body"])

    def get_offer(self, offer_id: str) -> dict[str, Any]:
        return _strip_private(self._offer_row(offer_id))

    def create_offer(self, conversation_id: str, listing_ids: list[str], price: dict[str, Any]) -> dict[str, Any]:
        self._conversation_row(conversation_id)
        return self.enqueue_job("create_offer", {
            "conversationId": conversation_id,
            "listingIds": listing_ids,
            "price": price,
        })

    def respond_to_offer(self, offer_id: str, body: dict[str, Any]) -> dict[str, Any]:
        offer = self._offer_row(offer_id)
        expected_revision = int(body.get("expectedRevision", 0))
        self.store.assert_revision(int(offer["revision"]), expected_revision)
        if offer.get("state") != "pending":
            raise Conflict("offer_not_pending", "Only a pending offer can be answered.")
        action = body.get("action")
        if offer.get("direction") == "outgoing" and action in ("accept", "decline"):
            raise Conflict("not_your_offer", "An outgoing offer must be answered by the other party.")
        if offer.get("direction") == "outgoing" and action == "counter":
            raise Conflict("not_your_offer", "Make a new offer instead of countering your own outgoing offer.")
        if action == "counter" and not body.get("price"):
            raise VintiredProblem(code="price_required", message="A counteroffer requires a price.", status_code=422)
        return self.enqueue_job("respond_offer", {
            "offerId": offer_id,
            "expectedRevision": int(offer["revision"]),
            "action": action,
            "price": body.get("price"),
        })

    # -- notifications ------------------------------------------------------

    def list_notifications(self, *, cursor: str | None, limit: int, unread_only: bool | None) -> dict[str, Any]:
        rows = self.store.query("SELECT * FROM notifications ORDER BY updated_at DESC, id DESC")
        if unread_only:
            rows = [r for r in rows if not int(r.get("read") or 0)]
        items = [json.loads(r["body"]) for r in rows]
        fingerprint = filter_fingerprint(unreadOnly=unread_only)
        page, next_cursor = self._paginate(items, cursor, limit, fingerprint)
        return _clean_optional({"items": page, "nextCursor": next_cursor})

    def get_notification(self, notification_id: str) -> dict[str, Any]:
        row = self.store.one("SELECT body FROM notifications WHERE id=?", (notification_id,))
        if not row:
            raise NotFound("Notification")
        return json.loads(row["body"])

    def mark_notification_read(self, notification_id: str) -> dict[str, Any]:
        row = self.store.one("SELECT id, revision, updated_at, read, body FROM notifications WHERE id=?", (notification_id,))
        if not row:
            raise NotFound("Notification")
        try:
            self.client.mark_notification_read(notification_id)
        except VintiredProblem:
            pass
        body = json.loads(row["body"])
        body["revision"] = int(row["revision"]) + 1
        body["updatedAt"] = utc_now()
        body["read"] = True
        self.store.upsert("notifications", {
            "id": notification_id,
            "revision": body["revision"],
            "updated_at": body["updatedAt"],
            "read": 1,
            "body": json.dumps(body, ensure_ascii=False),
        })
        self.store.emit_change("notification", notification_id, body["revision"])
        return body

    # -- labels -------------------------------------------------------------

    def _label_row(self, label_id: str) -> dict[str, Any]:
        row = self.store.one("SELECT * FROM labels WHERE id=?", (label_id,))
        if not row:
            raise NotFound("Label")
        return row

    def request_label(self, order_id: str, expected_revision: int, fmt: str) -> dict[str, Any]:
        row = self._order_row(order_id)
        self.store.assert_revision(int(row["revision"]), expected_revision)
        if fmt not in ("pdf", "qr"):
            raise VintiredProblem(code="unsupported_format", message="Only pdf and qr labels are supported.", status_code=422)
        return self.enqueue_job("request_label", {
            "orderId": row["id"],
            "expectedRevision": int(row["revision"]),
            "format": fmt,
        })

    def get_label(self, label_id: str) -> dict[str, Any]:
        return label_body_from_row(self._label_row(label_id))

    def read_label_file(self, label_id: str) -> tuple[bytes, str, str]:
        row = self._label_row(label_id)
        path = Path(row["file_path"]) if row.get("file_path") else None
        if not path or not path.is_file():
            raise NotFound("Label file")
        return path.read_bytes(), row.get("content_type") or "application/pdf", row["state"]

    def mark_label_printed(self, label_id: str, expected_revision: int) -> dict[str, Any]:
        row = self._label_row(label_id)
        self.store.assert_revision(int(row["revision"]), expected_revision)
        stored = json.loads(row["body"]) if row.get("body") else {}
        stored["printedAt"] = utc_now()
        stored["revision"] = int(row["revision"]) + 1
        stored["updatedAt"] = utc_now()
        self.store.upsert("labels", {
            "id": label_id, "order_id": row["order_id"], "revision": stored["revision"],
            "updated_at": stored["updatedAt"], "state": row["state"], "format": row["format"],
            "body": json.dumps(stored, ensure_ascii=False), "file_path": row["file_path"],
            "content_type": row["content_type"],
        })
        self.store.emit_change("label", label_id, stored["revision"])
        return label_body_from_row(self._label_row(label_id))

    def tracking(self, order_id: str) -> dict[str, Any]:
        row = self._order_row(order_id)
        order = json.loads(row["body"])
        marketplace_id = order.get("marketplaceId")
        events: list[dict[str, Any]] = []
        carrier = order.get("carrier")
        tracking_number = order.get("trackingNumber")
        tracking_url = None
        if marketplace_id:
            try:
                payload = self.client.tracking(marketplace_id)
                raw_events = payload.get("events") if isinstance(payload, dict) else payload
                if isinstance(raw_events, list):
                    for event in raw_events:
                        if not isinstance(event, dict):
                            continue
                        at = event.get("created_at") or event.get("occurred_at") or event.get("date") or event.get("at")
                        status = event.get("status") or event.get("title") or event.get("event") or "unknown"
                        detail = event.get("detail") or event.get("description") or event.get("message")
                        if at:
                            events.append(_clean_optional({"at": at, "status": str(status), "detail": str(detail) if detail else None}))
                if isinstance(payload, dict):
                    carrier = payload.get("carrier") or carrier
                    tracking_number = payload.get("tracking_number") or tracking_number
                    tracking_url = payload.get("tracking_url") or tracking_url
            except VintiredProblem:
                pass
        result: dict[str, Any] = {"orderId": order["id"], "events": events}
        if carrier:
            result["carrier"] = str(carrier)
        if tracking_number:
            result["trackingNumber"] = str(tracking_number)
        if tracking_url:
            result["trackingUrl"] = tracking_url
        return result

    def list_disputes(self, order_id: str, *, cursor: str | None, limit: int) -> dict[str, Any]:
        self._order_row(order_id)
        fingerprint = filter_fingerprint(orderId=order_id)
        page, next_cursor = self._paginate([], cursor, limit, fingerprint)
        return _clean_optional({"items": page, "nextCursor": next_cursor})

    # -- research / reports -------------------------------------------------

    def research(self, *, q: str, category_id: str | None, condition: str | None, currency: str) -> dict[str, Any]:
        catalog_ids = [parse_int_id(category_id, "cat")] if category_id else None
        conditions = None
        if condition:
            cid = attr.condition_id(condition)
            if cid is not None:
                conditions = [cid]
        data = self.client.search(
            q,
            page=1,
            per_page=24,
            order="relevance",
            catalog_ids=catalog_ids,
            conditions=conditions,
        )
        matches: list[dict[str, Any]] = []
        observed = utc_now()
        prices: list[int] = []
        for item in data.get("items") or []:
            price = price_to_minor(item.get("price"))
            if not price or price[0] is None:
                continue
            prices.append(price[0])
            title = item.get("title") or "Articolo"
            url = item.get("url") or f"{self.client.web}/items/{item.get('id')}"
            if isinstance(url, str) and url.startswith("/"):
                url = self.client.web + url
            status = item.get("status") if isinstance(item.get("status"), str) else None
            second = ((item.get("item_box") or {}).get("second_line") or "")
            if not status and "·" in second:
                status = second.split("·")[-1].strip()
            comparable: dict[str, Any] = {
                "title": title,
                "price": money(price[0], price[1] or currency),
                "basis": "asking",
                "source": "Vinted Italia",
                "sourceUrl": url,
                "observedAt": observed,
            }
            if status:
                comparable["condition"] = status
            matches.append(comparable)
        result: dict[str, Any] = {
            "matches": matches,
            "confidence": "high" if len(matches) >= 12 else "medium" if len(matches) >= 5 else "low",
            "asOf": observed,
        }
        if len(prices) >= 3:
            ordered = sorted(prices)
            median = ordered[len(ordered) // 2] if len(ordered) % 2 else (ordered[len(ordered) // 2 - 1] + ordered[len(ordered) // 2]) // 2
            result["suggested"] = money(int(round(median / 100.0) * 100), currency)
        return result

    def report(self, *, from_date: str, to_date: str, currency: str) -> dict[str, Any]:
        start = _norm_dt(from_date)
        end = _norm_dt(to_date)
        if not start or not end or start >= end:
            raise VintiredProblem(code="invalid_range", message="'from' must be before 'to'.", status_code=422)
        orders = self.store.query("SELECT body FROM orders ORDER BY updated_at")
        completed = 0
        gross = 0
        costs = 0
        missing = 0
        refunds = 0
        for row in orders:
            order = json.loads(row["body"])
            if order.get("state") != "completed":
                continue
            placed = order.get("placedAt") or order.get("paidAt") or order.get("updatedAt")
            if not placed or not (start <= placed < end):
                continue
            sale = order.get("saleTotal") or {}
            if sale.get("currency") != currency:
                continue
            completed += 1
            gross += int(sale.get("amountMinor") or 0)
            for line in order.get("items") or []:
                listing = self.store.one("SELECT local FROM listings WHERE id=?", (line.get("listingId"),))
                if not listing or not listing.get("local"):
                    missing += 1
                    continue
                local = json.loads(listing["local"])
                cost = local.get("purchaseCost") or {}
                if cost.get("currency") == currency and cost.get("amountMinor") is not None:
                    costs += int(cost["amountMinor"])
                else:
                    missing += 1
        net = gross - refunds - costs
        return {
            "from": start,
            "to": end,
            "completedOrders": completed,
            "gross": money(gross, currency),
            "net": money(net, currency),
            "costs": money(costs, currency),
            "missingCostCount": missing,
            "refunds": money(refunds, currency),
        }

    # -- write job handlers -------------------------------------------------

    @staticmethod
    def _prep_failure(exc: Exception, stage: str) -> VintiredProblem:
        """Classify a failure that happened before the listing-create request."""
        if isinstance(exc, VintiredProblem):
            exc.outcome_uncertain = False
            message = f"{stage} failed before the listing was submitted. {exc.message}"
            if isinstance(exc, WriteOutcomeUnknown) or exc.status_code >= 500:
                issues = [{"code": exc.code, "message": exc.message}, *exc.issues]
                return VintiredProblem(
                    code="publication_not_attempted",
                    message=message,
                    status_code=502,
                    retryable=exc.retryable,
                    issues=issues,
                    outcome_uncertain=False,
                )
            return VintiredProblem(
                code=exc.code,
                message=message,
                status_code=exc.status_code,
                retryable=exc.retryable,
                issues=list(exc.issues),
                current_revision=exc.current_revision,
                outcome_uncertain=False,
            )
        return VintiredProblem(
            code="publication_not_attempted",
            message=f"{stage} failed before the listing was submitted. No listing was created by this action.",
            status_code=502,
            outcome_uncertain=False,
        )

    def _publish_draft(self, payload: dict[str, Any], job_id: str) -> dict[str, Any]:
        draft_id = payload["draftId"]
        row = self._draft_row(draft_id)
        if int(row["revision"]) != int(payload.get("expectedRevision", row["revision"])):
            raise Conflict("revision_conflict", "The draft changed after publication was submitted.", current_revision=int(row["revision"]))
        if row["state"] not in ("publishing", "scheduled"):
            raise Conflict("draft_not_publishing", "The draft is no longer in a publishable state.")
        if row["state"] == "scheduled":
            now = utc_now()
            scheduled_body = json.loads(row["body"])
            scheduled_body["state"] = "publishing"
            self._save_draft_row(scheduled_body, int(row["revision"]), now, "publishing", row["listing_id"])
            row = self._draft_row(draft_id)
        draft = self.get_draft(draft_id)
        try:
            self.client.me(fresh=True)
            validation = self.validate_draft(draft_id)
        except VintiredProblem as exc:
            self._set_draft_state(draft_id, "draft")
            raise self._prep_failure(exc, "Account preflight") from exc
        except Exception as exc:
            self._set_draft_state(draft_id, "draft")
            raise self._prep_failure(exc, "Account preflight") from exc
        if not validation["valid"]:
            self._set_draft_state(draft_id, "draft")
            raise VintiredProblem(
                code="validation_error",
                message="The draft is not publishable.",
                status_code=422,
                issues=validation["errors"],
            )
        session_id = str(uuid.uuid4())
        photo_ids: list[int] = []
        media_rows: list[tuple[str, dict[str, Any]]] = []
        try:
            for media_id in draft.get("photoIds") or []:
                local_path = self._ensure_local_media(media_id)
                uploaded = self.client.upload_photo(local_path, session_id)
                photo_ids.append(int(uploaded["id"]))
                media_rows.append((media_id, uploaded))
            category_id = parse_int_id(draft["categoryId"], "cat")
            attributes = draft.get("attributes") or {}
            parsed = attr.parse_vinted_attributes(attributes)
            brand_title = parsed["brand"]
            if not brand_title and parsed["brandId"] not in (None, 1):
                brand_title = self.store.brand_label(int(parsed["brandId"])) or ""
            item = self.client.build_item(
                title=draft["title"],
                description=draft.get("description") or "",
                price_minor=int((draft.get("price") or {}).get("amountMinor") or 0),
                category_id=category_id,
                attributes=attributes,
                photo_ids=photo_ids,
                upload_session_id=session_id,
            )
            if not item.get("brand") and brand_title:
                item["brand"] = brand_title
        except VintiredProblem as exc:
            self._set_draft_state(draft_id, "draft")
            raise self._prep_failure(exc, "Photo upload or item preparation") from exc
        except Exception as exc:
            self._set_draft_state(draft_id, "draft")
            raise self._prep_failure(exc, "Photo upload or item preparation") from exc
        try:
            result = self.client.create_listing(item, session_id)
        except VintiredProblem as exc:
            uncertain = isinstance(exc, WriteOutcomeUnknown) or (
                exc.code not in ("anti_bot_blocked", "session_expired", "session_missing") and exc.status_code >= 500
            )
            self._set_draft_state(draft_id, "needs_review" if uncertain else "draft")
            raise
        except Exception as exc:
            # The final write may have reached Vinted before an unexpected
            # client error. Do not let the outer generic handler mark it failed.
            self._set_draft_state(draft_id, "needs_review")
            raise WriteOutcomeUnknown(
                "Vinted publication returned an unexpected response. Check inventory before retrying."
            ) from exc
        new_id = _extract_created_item_id(result)
        if new_id is None:
            self._set_draft_state(draft_id, "needs_review")
            raise WriteOutcomeUnknown("Vinted accepted the publish request but did not return the new listing id.")
        try:
            now = utc_now()
            marketplace = str(new_id)
            listing = listing_body(
                marketplace_id=marketplace,
                revision=1,
                updated_at=now,
                title=draft["title"],
                state="active",
                description=draft.get("description"),
                price=draft.get("price"),
                category_id=draft.get("categoryId"),
                attributes=draft.get("attributes"),
                photo_ids=draft.get("photoIds"),
                local=draft.get("local"),
                marketplace_url=f"{self.client.web}/items/{marketplace}",
                listed_at=now,
                last_seen_at=now,
                views=0,
                favorites=0,
                editable_fields=["title", "description", "price", "categoryId", "attributes", "photoIds"],
            )
            self._save_listing_body(listing, sku=(draft.get("local") or {}).get("sku"))
            for media_id, uploaded in media_rows:
                media = self.get_media_row(media_id)
                self.store.upsert("media", {
                    **media,
                    "vinted_photo_id": str(uploaded.get("id")),
                    "upload_session_id": session_id,
                })
            draft_rev = int(row["revision"]) + 1
            draft.update({"revision": draft_rev, "updatedAt": now, "state": "published", "listingId": listing["id"]})
            self._save_draft_row(draft, draft_rev, now, "published", listing["id"])
        except Exception as exc:
            try:
                latest = self._draft_row(draft_id)
                if latest["state"] == "published" and latest["listing_id"]:
                    # The listing and draft link are both durable; only a
                    # best-effort side effect was interrupted.
                    return {"resultType": "listing", "resultId": latest["listing_id"]}
                self._set_draft_state(draft_id, "needs_review")
            except Exception:
                pass
            raise WriteOutcomeUnknown(
                "Vinted created the listing but the local confirmation could not be completed. Reconcile inventory before retrying."
            ) from exc
        try:
            self.store.emit_change("listing", listing["id"], 1)
            self.store.emit_change("draft", draft_id, draft_rev)
        except Exception:
            # The marketplace confirmation and both local records are already
            # durable. A missed change-feed notification must not turn a
            # successful publication into an uncertain job.
            pass
        return {"resultType": "listing", "resultId": listing["id"]}

    def _listing_photo_ids_for_vinted(self, media_ids: list[str], session_id: str) -> tuple[list[int], list[tuple[str, dict[str, Any]]]]:
        photo_ids: list[int] = []
        uploaded: list[tuple[str, dict[str, Any]]] = []
        for media_id in media_ids:
            media = self.get_media_row(media_id)
            if media.get("vinted_photo_id"):
                photo_ids.append(int(media["vinted_photo_id"]))
                continue
            path = self._ensure_local_media(media_id)
            response = self.client.upload_photo(path, session_id)
            photo_ids.append(int(response["id"]))
            uploaded.append((media_id, response))
        return photo_ids, uploaded

    def _edit_listing(self, payload: dict[str, Any], job_id: str) -> dict[str, Any]:
        row = self._listing_row(payload["listingId"])
        if int(row["revision"]) != int(payload["expectedRevision"]):
            raise Conflict("revision_conflict", "The listing changed before the edit ran.", current_revision=int(row["revision"]))
        if row["state"] in ("removed", "sold"):
            raise Conflict("listing_not_editable", "Removed or sold listings cannot be edited.")
        marketplace_id = int(row["marketplace_id"])
        current = self.client.item_draft(marketplace_id)
        changes = payload.get("changes") or {}
        kwargs: dict[str, Any] = {}
        if "title" in changes:
            kwargs["title"] = changes["title"]
        if "description" in changes:
            kwargs["description"] = changes["description"]
        if "price" in changes:
            kwargs["price_minor"] = int(changes["price"].get("amountMinor") or 0)
        if "categoryId" in changes:
            kwargs["category_id"] = parse_int_id(changes["categoryId"], "cat")
        if "attributes" in changes:
            attrs = dict(changes["attributes"] or {})
            if "brand" in attrs and "brandName" not in attrs:
                brand_id = attr.parse_vinted_attributes(attrs)["brandId"]
                if brand_id is not None:
                    if int(current.get("brand_id") or 0) == int(brand_id):
                        label = (current.get("brand_dto") or {}).get("title")
                    else:
                        label = None
                    label = label or self.store.brand_label(int(brand_id))
                    if label:
                        attrs["brandName"] = label
            changes["attributes"] = attrs
            kwargs["attributes"] = attrs
        session_id = str(uuid.uuid4())
        if "photoIds" in changes:
            photo_ids, uploaded = self._listing_photo_ids_for_vinted(changes["photoIds"], session_id)
            kwargs["photo_ids"] = photo_ids
        else:
            photo_ids, uploaded = [], []
        item = self.client.build_item_from_draft(current, upload_session_id=session_id, **kwargs)
        self.client.update_listing(marketplace_id, item, session_id)
        for media_id, response in uploaded:
            media = self.get_media_row(media_id)
            self.store.upsert("media", {**media, "vinted_photo_id": str(response["id"]), "upload_session_id": session_id})
        body = json.loads(row["body"])
        now = utc_now()
        if "title" in changes:
            body["title"] = changes["title"]
        if "description" in changes:
            body["description"] = changes["description"]
        if "price" in changes:
            body["price"] = changes["price"]
        if "categoryId" in changes:
            body["categoryId"] = changes["categoryId"]
        if "attributes" in changes:
            body["attributes"] = changes["attributes"]
        if "photoIds" in changes:
            body["photoIds"] = changes["photoIds"]
        body["revision"] = int(row["revision"]) + 1
        body["updatedAt"] = now
        body["lastSeenAt"] = now
        self._save_listing_body(body)
        self.store.emit_change("listing", body["id"], body["revision"])
        return {"resultType": "listing", "resultId": body["id"]}

    def _remove_listing(self, payload: dict[str, Any], job_id: str) -> dict[str, Any]:
        row = self._listing_row(payload["listingId"])
        if int(row["revision"]) != int(payload["expectedRevision"]):
            raise Conflict("revision_conflict", "The listing changed before removal ran.", current_revision=int(row["revision"]))
        self.client.delete_item(int(row["marketplace_id"]))
        body = json.loads(row["body"])
        now = utc_now()
        body["state"] = "removed"
        body["revision"] = int(row["revision"]) + 1
        body["updatedAt"] = now
        self._save_listing_body(body)
        self.store.emit_change("listing", body["id"], body["revision"], kind="deleted")
        return {"resultType": "listing", "resultId": body["id"]}

    def _set_visibility(self, payload: dict[str, Any], job_id: str) -> dict[str, Any]:
        row = self._listing_row(payload["listingId"])
        if int(row["revision"]) != int(payload["expectedRevision"]):
            raise Conflict("revision_conflict", "The listing changed before visibility ran.", current_revision=int(row["revision"]))
        visible = bool(payload["visible"])
        self.client.set_hidden(int(row["marketplace_id"]), not visible)
        body = json.loads(row["body"])
        now = utc_now()
        body["state"] = "active" if visible else "hidden"
        body["revision"] = int(row["revision"]) + 1
        body["updatedAt"] = now
        self._save_listing_body(body)
        self.store.emit_change("listing", body["id"], body["revision"])
        return {"resultType": "listing", "resultId": body["id"]}

    def _send_message(self, payload: dict[str, Any], job_id: str) -> dict[str, Any]:
        conversation_id = payload["conversationId"]
        text = payload["text"]
        temp_uuids: list[str] = []
        for media_id in payload.get("photoIds") or []:
            path = self._ensure_local_media(media_id)
            uploaded = self.client.upload_photo(path, "", photo_type="user_msg")
            temp_uuid = uploaded.get("temp_uuid")
            if temp_uuid:
                temp_uuids.append(str(temp_uuid))
        self.client.reply(conversation_id, text, photo_temp_uuids=temp_uuids or None)
        self._sync_conversation(conversation_id)
        latest = self.store.one(
            "SELECT id FROM messages WHERE conversation_id=? ORDER BY sent_at DESC, id DESC LIMIT 1",
            (conversation_id,),
        )
        if latest:
            return {"resultType": "message", "resultId": latest["id"]}
        return {"resultType": "conversation", "resultId": conversation_id}

    def _create_offer(self, payload: dict[str, Any], job_id: str) -> dict[str, Any]:
        conversation_id = payload["conversationId"]
        conv = self.client.conversation(conversation_id)
        transaction_id = (conv.get("data") or {}).get("transaction_id") or (conv.get("data") or {}).get("id")
        if not transaction_id:
            raise VintiredProblem(code="no_transaction", message="This conversation has no offerable transaction.", status_code=422)
        side = (conv.get("data") or {}).get("current_user_side") or self._conversation_side(conversation_id)
        price = payload["price"]
        amount = int(price.get("amountMinor") or 0)
        currency = price.get("currency") or "EUR"
        if amount <= 0:
            raise VintiredProblem(code="invalid_price", message="The offer price must be positive.", status_code=422)
        if side == "buyer":
            self.client.send_offer(int(transaction_id), amount, currency)
        else:
            self.client.seller_offer(int(transaction_id), amount, currency)
        self._sync_conversation(conversation_id)
        offer = self.store.one(
            "SELECT id FROM offers WHERE conversation_id=? ORDER BY updated_at DESC, id DESC LIMIT 1",
            (conversation_id,),
        )
        if offer:
            return {"resultType": "offer", "resultId": offer["id"]}
        return {"resultType": "conversation", "resultId": conversation_id}

    def _respond_offer(self, payload: dict[str, Any], job_id: str) -> dict[str, Any]:
        offer = self._offer_row(payload["offerId"])
        if int(offer["revision"]) != int(payload["expectedRevision"]):
            raise Conflict("revision_conflict", "The offer changed before the decision ran.", current_revision=int(offer["revision"]))
        meta = offer.get("_meta") or {}
        if not meta.get("isBuyerOffer"):
            raise Unsupported(
                "Answering a seller offer is deliberately not automated because acceptance would require checkout.",
                code="buyer_checkout_required",
            )
        transaction_id = meta.get("transactionId")
        offer_request_id = meta.get("offerRequestId")
        if not transaction_id or not offer_request_id:
            raise VintiredProblem(code="missing_offer_reference", message="The offer cannot be mapped back to Vinted.", status_code=422)
        action = payload["action"]
        if action == "accept":
            self.client.respond_offer(int(transaction_id), int(offer_request_id), True)
        elif action == "decline":
            self.client.respond_offer(int(transaction_id), int(offer_request_id), False)
        elif action == "counter":
            price = payload.get("price") or {}
            self.client.seller_offer(int(transaction_id), int(price.get("amountMinor") or 0), price.get("currency") or "EUR")
        else:
            raise VintiredProblem(code="invalid_action", message="Action must be accept, decline or counter.", status_code=422)
        self._sync_conversation(offer["conversationId"])
        return {"resultType": "offer", "resultId": offer["id"]}

    def _request_label(self, payload: dict[str, Any], job_id: str) -> dict[str, Any]:
        row = self._order_row(payload["orderId"])
        if int(row["revision"]) != int(payload["expectedRevision"]):
            raise Conflict("revision_conflict", "The order changed before label generation ran.", current_revision=int(row["revision"]))
        order = json.loads(row["body"])
        order_market = str(order.get("marketplaceId") or "")
        if not order_market or order_market.startswith("ord_"):
            raise VintiredProblem(code="missing_order_reference", message="The order has no marketplace reference.", status_code=422)
        existing = self.store.one(
            "SELECT * FROM labels WHERE order_id=? AND format=? AND state='ready'",
            (order["id"], payload["format"]),
        )
        if existing:
            return {"resultType": "label", "resultId": existing["id"]}
        shipment = self.client.shipment(order_market)
        shipment_id = shipment.get("id")
        if not shipment_id:
            raise VintiredProblem(code="missing_shipment", message="Vinted did not return a shipment for this order.", status_code=502)
        label_type = "printable" if payload["format"] == "pdf" else "digital"
        label_url = (self.client.shipment_label_url(shipment_id) or {}).get("label_url")
        if not label_url:
            self.client.generate_shipment_label(order_market, label_type=label_type)
            label_url = (self.client.shipment_label_url(shipment_id) or {}).get("label_url")
        if not label_url:
            raise VintiredProblem(code="label_not_available", message="Vinted has not made this label available yet.", status_code=503, retryable=True)
        data, content_type = self.client.fetch_url(str(label_url))
        label_id = new_id("lbl")
        suffix = ".pdf" if payload["format"] == "pdf" else ".png"
        path = self._labels_root / f"{label_id}{suffix}"
        path.write_bytes(data)
        now = utc_now()
        label = {
            "id": label_id,
            "revision": 1,
            "updatedAt": now,
            "orderId": order["id"],
            "format": payload["format"],
            "state": "ready",
        }
        self.store.upsert("labels", {
            "id": label_id, "order_id": order["id"], "revision": 1, "updated_at": now,
            "state": "ready", "format": payload["format"], "body": json.dumps(label, ensure_ascii=False),
            "file_path": str(path), "content_type": content_type,
        })
        self.store.emit_change("label", label_id, 1, parent_id=order["id"])
        order["labelId"] = label_id
        order["revision"] = int(row["revision"]) + 1
        order["updatedAt"] = now
        self.store.upsert("orders", {
            "id": order["id"], "marketplace_id": order.get("marketplaceId"), "revision": order["revision"],
            "updated_at": now, "state": order["state"], "placed_at": order.get("placedAt"),
            "ship_by": order.get("shipBy"), "conversation_id": order.get("conversationId"),
            "packing": order.get("packing") or "unpacked", "label_id": label_id,
            "needs_review": 1 if order.get("needsReview") else 0, "source": order.get("source"),
            "body": json.dumps(order, ensure_ascii=False),
        })
        self.store.emit_change("order", order["id"], order["revision"])
        return {"resultType": "label", "resultId": label_id}

    def _conversation_side(self, conversation_id: str) -> str:
        row = self.store.one("SELECT meta FROM conversations WHERE id=?", (conversation_id,))
        if row and row.get("meta"):
            try:
                return str(json.loads(row["meta"]).get("side") or "seller")
            except ValueError:
                pass
        return "seller"

    def _sync_conversation(self, conversation_id: str) -> None:
        from .sync import sync_one_conversation
        sync_one_conversation(self, conversation_id)

    # -- extra helper for reading a complete data export -------------------

    def sync_meta(self, **kwargs: Any) -> None:
        self.store.set_json_setting("sync", kwargs)


def _extract_created_item_id(data: Any) -> int | None:
    if not isinstance(data, dict):
        return None
    candidates: list[Any] = []
    item = data.get("item")
    if isinstance(item, dict):
        candidates.append(item.get("id"))
    candidates.extend([data.get("id"), data.get("item_id"), data.get("listing_id")])
    nested = data.get("data")
    if isinstance(nested, dict):
        candidates.append(nested.get("id"))
        if isinstance(nested.get("item"), dict):
            candidates.append(nested["item"].get("id"))
    for candidate in candidates:
        if candidate is not None:
            try:
                number = int(candidate)
            except (TypeError, ValueError):
                continue
            if number > 0:
                return number
    return None


def urlsplit_path(url: str) -> str:
    from urllib.parse import urlsplit
    return urlsplit(url).path


__all__ = ["VintiredService", "parse_int_id"]
