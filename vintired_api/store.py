"""Durable local state for the API contract.

SQLite is intentionally simple: the marketplace is the source of truth, while
this database holds the mirror, local-only metadata, revisions, the change feed
and idempotency records.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator

from .errors import Conflict, VintiredProblem


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


def encode_cursor(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor: str) -> dict[str, Any]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        if not isinstance(payload, dict):
            raise ValueError
        return payload
    except Exception as exc:
        raise VintiredProblem(code="invalid_cursor", message="The cursor is invalid or no longer usable.", status_code=400) from exc


def filter_fingerprint(**parts: Any) -> str:
    raw = json.dumps({k: v for k, v in sorted(parts.items()) if v is not None}, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class Store:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA foreign_keys=ON")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def initialize(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS listings (
                    id TEXT PRIMARY KEY,
                    marketplace_id TEXT UNIQUE NOT NULL,
                    revision INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    state TEXT NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT,
                    category_id TEXT,
                    price_minor INTEGER,
                    currency TEXT,
                    attributes TEXT,
                    photo_ids TEXT,
                    local TEXT,
                    body TEXT NOT NULL,
                    marketplace_url TEXT,
                    listed_at TEXT,
                    last_seen_at TEXT,
                    views INTEGER,
                    favorites INTEGER,
                    sku TEXT,
                    q_text TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_listings_state ON listings(state);
                CREATE INDEX IF NOT EXISTS idx_listings_updated ON listings(updated_at);
                CREATE TABLE IF NOT EXISTS drafts (
                    id TEXT PRIMARY KEY,
                    revision INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    state TEXT NOT NULL,
                    listing_id TEXT,
                    title TEXT,
                    category_id TEXT,
                    body TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_drafts_state ON drafts(state);
                CREATE TABLE IF NOT EXISTS orders (
                    id TEXT PRIMARY KEY,
                    marketplace_id TEXT,
                    revision INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    state TEXT NOT NULL,
                    placed_at TEXT,
                    ship_by TEXT,
                    conversation_id TEXT,
                    packing TEXT,
                    label_id TEXT,
                    needs_review INTEGER NOT NULL DEFAULT 0,
                    source TEXT,
                    body TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_orders_state ON orders(state);
                CREATE INDEX IF NOT EXISTS idx_orders_updated ON orders(updated_at);
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY,
                    revision INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    participant TEXT,
                    unread_count INTEGER NOT NULL DEFAULT 0,
                    last_message_at TEXT,
                    listing_ids TEXT,
                    order_id TEXT,
                    meta TEXT,
                    body TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_conversations_updated ON conversations(updated_at);
                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    sent_at TEXT,
                    sender TEXT,
                    body TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id, sent_at);
                CREATE TABLE IF NOT EXISTS offers (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT,
                    revision INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    state TEXT,
                    direction TEXT,
                    body TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_offers_conv ON offers(conversation_id);
                CREATE TABLE IF NOT EXISTS notifications (
                    id TEXT PRIMARY KEY,
                    revision INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    read INTEGER NOT NULL DEFAULT 0,
                    body TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS labels (
                    id TEXT PRIMARY KEY,
                    order_id TEXT,
                    revision INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    state TEXT,
                    format TEXT,
                    body TEXT NOT NULL,
                    file_path TEXT,
                    content_type TEXT
                );
                CREATE TABLE IF NOT EXISTS media (
                    id TEXT PRIMARY KEY,
                    path TEXT,
                    remote_url TEXT,
                    content_type TEXT NOT NULL,
                    width INTEGER,
                    height INTEGER,
                    bytes INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    expires_at TEXT,
                    vinted_photo_id TEXT,
                    upload_session_id TEXT
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    revision INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    state TEXT NOT NULL,
                    action TEXT NOT NULL,
                    scheduled_at TEXT,
                    created_at TEXT NOT NULL,
                    idempotency_key TEXT,
                    body TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_jobs_state ON jobs(state);
                CREATE TABLE IF NOT EXISTS changes (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT UNIQUE NOT NULL,
                    occurred_at TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    resource_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    parent_id TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_changes_resource ON changes(resource, resource_id);
                CREATE TABLE IF NOT EXISTS idempotency (
                    key TEXT NOT NULL,
                    method TEXT NOT NULL,
                    path TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    status_code INTEGER NOT NULL,
                    content_type TEXT,
                    body TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (key, method, path)
                );
                CREATE TABLE IF NOT EXISTS brand_cache (
                    id INTEGER PRIMARY KEY,
                    label TEXT NOT NULL
                );
                """
            )

    # -- generic helpers ----------------------------------------------------

    @staticmethod
    def _safe_identifier(name: str) -> str:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError(f"unsafe SQL identifier: {name}")
        return name

    def one(self, sql: str, params: tuple[Any, ...] | dict[str, Any] = ()) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def query(self, sql: str, params: tuple[Any, ...] | dict[str, Any] = ()) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def execute(self, sql: str, params: tuple[Any, ...] | dict[str, Any] = ()) -> int:
        with self.connect() as conn:
            cursor = conn.execute(sql, params)
            return int(cursor.lastrowid or 0)

    def upsert(self, table: str, data: dict[str, Any], key: str = "id") -> None:
        table = self._safe_identifier(table)
        key = self._safe_identifier(key)
        columns = [self._safe_identifier(k) for k in data.keys()]
        placeholders = ", ".join("?" for _ in columns)
        updates = ", ".join(f"{c}=excluded.{c}" for c in columns if c != key)
        sql = (
            f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders}) "
            f"ON CONFLICT({key}) DO UPDATE SET {updates}"
        )
        with self.connect() as conn:
            conn.execute(sql, tuple(data[c] for c in columns))

    def delete(self, table: str, key: str, value: Any) -> None:
        table = self._safe_identifier(table)
        key = self._safe_identifier(key)
        with self.connect() as conn:
            conn.execute(f"DELETE FROM {table} WHERE {key}=?", (value,))

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self.one("SELECT value FROM settings WHERE key=?", (key,))
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def json_setting(self, key: str, default: Any = None) -> Any:
        raw = self.get_setting(key)
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except ValueError:
            return default

    def set_json_setting(self, key: str, value: Any) -> None:
        self.set_setting(key, json.dumps(value, ensure_ascii=False))

    # -- changes ------------------------------------------------------------

    def emit_change(self, resource: str, resource_id: str, revision: int, kind: str = "upsert", parent_id: str | None = None) -> None:
        self.execute(
            "INSERT INTO changes(event_id,occurred_at,resource,resource_id,revision,kind,parent_id) VALUES(?,?,?,?,?,?,?)",
            (new_id("evt"), utc_now(), resource, str(resource_id), int(revision), kind, parent_id),
        )

    def change_checkpoint(self) -> tuple[str, str]:
        row = self.one("SELECT COALESCE(MAX(seq),0) AS seq FROM changes")
        seq = int(row["seq"]) if row else 0
        return encode_cursor({"s": seq}), utc_now()

    def list_changes(self, after: str, limit: int = 100) -> tuple[list[dict[str, Any]], str, bool]:
        payload = decode_cursor(after)
        seq = int(payload.get("s", 0))
        rows = self.query(
            "SELECT * FROM changes WHERE seq > ? ORDER BY seq ASC LIMIT ?",
            (seq, limit + 1),
        )
        has_more = len(rows) > limit
        rows = rows[:limit]
        last_seq = int(rows[-1]["seq"]) if rows else seq
        events = [
            {
                "eventId": r["event_id"],
                "occurredAt": r["occurred_at"],
                "resource": r["resource"],
                "resourceId": r["resource_id"],
                "revision": r["revision"],
                "kind": r["kind"],
                **({"parentId": r["parent_id"]} if r.get("parent_id") else {}),
            }
            for r in rows
        ]
        return events, encode_cursor({"s": last_seq}), has_more

    # -- jobs ---------------------------------------------------------------

    def create_job(self, *, action: str, state: str, scheduled_at: str | None, idempotency_key: str | None, body: dict[str, Any]) -> dict[str, Any]:
        job_id = new_id("job")
        now = utc_now()
        job = {
            "id": job_id,
            "revision": 1,
            "updatedAt": now,
            "action": action,
            "state": state,
            **({"scheduledAt": scheduled_at} if scheduled_at else {}),
            "pollAfterSeconds": 2,
        }
        job.update(body)
        self.upsert("jobs", {
            "id": job_id,
            "revision": 1,
            "updated_at": now,
            "state": state,
            "action": action,
            "scheduled_at": scheduled_at,
            "created_at": now,
            "idempotency_key": idempotency_key,
            "body": json.dumps(job, ensure_ascii=False),
        })
        return job

    def update_job(self, job_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        row = self.one("SELECT * FROM jobs WHERE id=?", (job_id,))
        if not row:
            raise VintiredProblem(code="not_found", message="Job not found.", status_code=404)
        job = json.loads(row["body"])
        job.update(patch)
        job["revision"] = int(row["revision"]) + 1
        job["updatedAt"] = utc_now()
        self.upsert("jobs", {
            "id": job_id,
            "revision": job["revision"],
            "updated_at": job["updatedAt"],
            "state": job.get("state", row["state"]),
            "action": job.get("action", row["action"]),
            "scheduled_at": job.get("scheduledAt"),
            "created_at": row["created_at"],
            "idempotency_key": row["idempotency_key"],
            "body": json.dumps(job, ensure_ascii=False),
        })
        return job

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        row = self.one("SELECT body FROM jobs WHERE id=?", (job_id,))
        return json.loads(row["body"]) if row else None

    # -- idempotency --------------------------------------------------------

    def find_idempotency(self, key: str, method: str, path: str) -> dict[str, Any] | None:
        return self.one(
            "SELECT * FROM idempotency WHERE key=? AND method=? AND path=?",
            (key, method, path),
        )

    def save_idempotency(self, key: str, method: str, path: str, request_hash: str, status_code: int, content_type: str, body: str) -> None:
        self.execute(
            "INSERT INTO idempotency(key,method,path,request_hash,status_code,content_type,body,created_at) "
            "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(key,method,path) DO UPDATE SET "
            "request_hash=excluded.request_hash,status_code=excluded.status_code,content_type=excluded.content_type,body=excluded.body,created_at=excluded.created_at",
            (key, method, path, request_hash, status_code, content_type, body, utc_now()),
        )

    # -- brands -------------------------------------------------------------

    def cache_brand(self, brand_id: int, label: str) -> None:
        if not label:
            return
        self.execute(
            "INSERT INTO brand_cache(id,label) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET label=excluded.label",
            (int(brand_id), label),
        )

    def brand_label(self, brand_id: int) -> str | None:
        row = self.one("SELECT label FROM brand_cache WHERE id=?", (int(brand_id),))
        return row["label"] if row else None

    # -- revision conflict helper ------------------------------------------

    def assert_revision(self, current: int, expected: int) -> None:
        if int(current) != int(expected):
            raise Conflict(
                "revision_conflict",
                "Refresh the resource before editing; the submitted revision is stale.",
                current_revision=int(current),
            )
