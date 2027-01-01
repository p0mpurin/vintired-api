"""Response shaping for the public Vintired API contract."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any

from .parsers import price_to_minor


def money(amount_minor: int, currency: str = "EUR") -> dict[str, Any]:
    return {"amountMinor": int(amount_minor), "currency": currency}


def iso_from_ts(value: Any) -> str | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number > 10_000_000_000:
        number /= 1000.0
    return datetime.fromtimestamp(number, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def price_field(price: Any, fallback_currency: str | None = None) -> dict[str, Any] | None:
    converted = price_to_minor(price)
    if not converted or converted[0] is None:
        return None
    return money(converted[0], converted[1] or fallback_currency or "EUR")


def listing_state(item: dict[str, Any]) -> str:
    if item.get("is_draft"):
        return "draft"
    if item.get("is_closed") or item.get("sold") or item.get("is_sold"):
        return "sold"
    if item.get("is_hidden"):
        return "hidden"
    if item.get("is_reserved"):
        return "reserved"
    if item.get("item_alert_type") == "delayed_publication" or item.get("is_processing"):
        return "pending"
    return "active"


def listing_id_from_marketplace(marketplace_id: Any) -> str:
    return f"lst_{marketplace_id}"


def listing_body(
    *,
    marketplace_id: str | int,
    revision: int,
    updated_at: str,
    title: str,
    state: str,
    description: str | None = None,
    price: dict[str, Any] | None = None,
    category_id: str | None = None,
    attributes: dict[str, Any] | None = None,
    photo_ids: list[str] | None = None,
    local: dict[str, Any] | None = None,
    marketplace_url: str | None = None,
    listed_at: str | None = None,
    last_seen_at: str | None = None,
    views: int | None = None,
    favorites: int | None = None,
    editable_fields: list[str] | None = None,
) -> dict[str, Any]:
    market = str(marketplace_id)
    body: dict[str, Any] = {
        "id": listing_id_from_marketplace(market),
        "revision": revision,
        "updatedAt": updated_at,
        "title": title or "Articolo",
        "marketplaceId": market,
        "state": state,
    }
    if description is not None:
        body["description"] = description
    if price is not None:
        body["price"] = price
    if category_id is not None:
        body["categoryId"] = category_id
    if attributes is not None:
        body["attributes"] = attributes
    if photo_ids is not None:
        body["photoIds"] = photo_ids
    if local is not None:
        body["local"] = local
    if marketplace_url:
        body["marketplaceUrl"] = marketplace_url
    if listed_at:
        body["listedAt"] = listed_at
    if last_seen_at:
        body["lastSeenAt"] = last_seen_at
    if views is not None:
        body["views"] = int(views)
    if favorites is not None:
        body["favorites"] = int(favorites)
    if editable_fields is not None:
        body["editableFields"] = editable_fields
    return body


def draft_body(
    *,
    draft_id: str,
    revision: int,
    updated_at: str,
    state: str,
    title: str | None = None,
    description: str | None = None,
    price: dict[str, Any] | None = None,
    category_id: str | None = None,
    attributes: dict[str, Any] | None = None,
    photo_ids: list[str] | None = None,
    local: dict[str, Any] | None = None,
    listing_id: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": draft_id,
        "revision": revision,
        "updatedAt": updated_at,
        "state": state,
    }
    if title is not None:
        body["title"] = title
    if description is not None:
        body["description"] = description
    if price is not None:
        body["price"] = price
    if category_id is not None:
        body["categoryId"] = category_id
    if attributes is not None:
        body["attributes"] = attributes
    if photo_ids is not None:
        body["photoIds"] = photo_ids
    if local is not None:
        body["local"] = local
    if listing_id:
        body["listingId"] = listing_id
    return body


def media_body(row: dict[str, Any]) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": row["id"],
        "contentType": row["content_type"],
        "bytes": int(row["bytes"] or 1),
    }
    if row.get("width"):
        body["width"] = int(row["width"])
    if row.get("height"):
        body["height"] = int(row["height"])
    if row.get("expires_at"):
        body["expiresAt"] = row["expires_at"]
    return body


def label_body_from_row(row: dict[str, Any]) -> dict[str, Any]:
    body = {
        "id": row["id"],
        "revision": int(row["revision"]),
        "updatedAt": row["updated_at"],
        "orderId": row["order_id"],
        "format": row["format"],
        "state": row["state"],
    }
    stored = json.loads(row["body"]) if row.get("body") else {}
    for key in ("expiresAt", "printedAt"):
        if stored.get(key):
            body[key] = stored[key]
    return body


def notification_title(entry_type: Any, body: str) -> str:
    try:
        et = int(entry_type)
    except (TypeError, ValueError):
        return "Notifica"
    if et == 20:
        return "Nuovo preferito"
    if et in (300, 301, 302, 303):
        return "Vendita"
    if "offert" in body.lower():
        return "Offerta"
    if "message" in body.lower() or "messaggio" in body.lower():
        return "Messaggio"
    return "Notifica"


def resource_from_link(link: str | None) -> tuple[str | None, str | None]:
    if not link:
        return None, None
    match = re.search(r"[?&]item_id=(\d+)", link)
    if match:
        return "listing", listing_id_from_marketplace(match.group(1))
    match = re.search(r"[?&]conversation_id=([0-9a-fA-F-]+)", link)
    if match:
        return "conversation", match.group(1)
    match = re.search(r"[?&]order_id=(\d+)", link)
    if match:
        return "order", f"ord_{match.group(1)}"
    return None, None
