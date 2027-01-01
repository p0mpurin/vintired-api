"""Reconciliation from Vinted into the contract-shaped local mirror."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Any

from . import attributes as attr
from .errors import NotFound, VintiredProblem
from .mappers import (
    draft_body,
    iso_from_ts,
    listing_body,
    listing_state,
    money,
    notification_title,
    price_field,
    resource_from_link,
)
from .parsers import price_to_minor
from .store import utc_now


SUPPORTED_RESOURCES = {"listing", "order", "conversation", "message", "offer", "notification"}


def _revise(existing: dict[str, Any] | None, candidate: dict[str, Any], significant: set[str], now: str) -> tuple[dict[str, Any], bool]:
    if not existing:
        candidate = dict(candidate)
        candidate["revision"] = 1
        candidate["updatedAt"] = now
        return candidate, True
    if any(candidate.get(key) != existing.get(key) for key in significant):
        candidate = dict(candidate)
        candidate["revision"] = int(existing.get("revision", 0)) + 1
        candidate["updatedAt"] = now
        return candidate, True
    return existing, False


def _inbox_entries(service: Any, max_pages: int | None = None) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    page = 1
    while True:
        payload = service.client.inbox(page=page, per_page=20)
        batch = payload.get("conversations") or []
        entries.extend(batch)
        pagination = payload.get("pagination") or {}
        total_pages = int(pagination.get("total_pages") or page)
        if not batch or page >= total_pages or (max_pages is not None and page >= max_pages):
            break
        page += 1
    return entries


def _entry_side(entry: dict[str, Any] | None, conversation: dict[str, Any] | None, existing_meta: dict[str, Any]) -> str:
    side = None
    if entry:
        for status in entry.get("statuses") or []:
            kind = str(status.get("type") or "").lower()
            if "sold" in kind:
                side = "seller"
                break
            if "purchase" in kind or "bought" in kind:
                side = "buyer"
                break
    if side:
        return side
    if conversation and isinstance(conversation.get("data"), dict):
        value = conversation["data"].get("current_user_side")
        if value in ("seller", "buyer"):
            return str(value)
    if existing_meta.get("side") in ("seller", "buyer"):
        return str(existing_meta["side"])
    return "seller"


def _entry_items(entry: dict[str, Any] | None, conversation: dict[str, Any] | None, existing_meta: dict[str, Any]) -> list[dict[str, Any]]:
    raw_items = None
    if entry:
        raw_items = (entry.get("data") or {}).get("inventory_items")
    if not raw_items and conversation:
        data = conversation.get("data") or {}
        raw_items = data.get("inventory_items") or data.get("items")
    if not raw_items:
        raw_items = existing_meta.get("items") or []
    items: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        item_id = item.get("id") or item.get("inventory_item_id") or item.get("item_id")
        title = item.get("title") or "Articolo"
        if not item_id:
            continue
        items.append({
            "id": str(item_id),
            "title": str(title),
            "photos": item.get("photos") or [],
        })
    return items


def _pick_escrow(conversation: dict[str, Any] | None, existing_meta: dict[str, Any]) -> str | None:
    if conversation and isinstance(conversation.get("data"), dict):
        data = conversation["data"]
        value = data.get("escrow_order_id") or data.get("order_id")
        if value:
            return str(value)
    if existing_meta.get("escrowOrderId"):
        return str(existing_meta["escrowOrderId"])
    return None


def _message_sender(message: dict[str, Any], my_id: int, side: str) -> str:
    data = message.get("data") or {}
    entity = data.get("entity") or {}
    entity_type = data.get("entity_type")
    if entity_type in ("status_message", "action_message"):
        return "system"
    sender = message.get("sender_id")
    if sender in (None, "0", 0):
        sender = entity.get("user_id")
    if sender in (None, "0", 0, ""):
        return "system"
    try:
        sender_number = int(sender)
    except (TypeError, ValueError):
        return "system"
    if sender_number == my_id:
        return "seller" if side == "seller" else "buyer"
    return "buyer" if side == "seller" else "seller"


def _offer_id(message: dict[str, Any]) -> str:
    data = message.get("data") or {}
    entity = data.get("entity") or {}
    raw = data.get("id") or entity.get("offer_request_id") or entity.get("id") or message.get("id")
    return f"off_{raw}"


def _message_id(conversation_id: str, message: dict[str, Any]) -> str:
    """Vinted's top-level message id changes between reads; entity ids do not."""
    data = message.get("data") or {}
    entity = data.get("entity") or {}
    stable = data.get("id") or entity.get("id")
    if stable is not None:
        return f"msg_{conversation_id}_{stable}"
    material = "|".join(str(x) for x in (
        conversation_id,
        message.get("created_at"),
        data.get("entity_type"),
        entity.get("title"),
        entity.get("body"),
        entity.get("price"),
    ))
    return f"msg_h_{uuid.uuid5(uuid.NAMESPACE_URL, material).hex}"


def _message_photo_ids(service: Any, message: dict[str, Any], stable_id: str) -> list[str]:
    data = message.get("data") or {}
    entity = data.get("entity") or {}
    photos = entity.get("photos") or []
    ids: list[str] = []
    for idx, photo in enumerate(photos):
        if not isinstance(photo, dict):
            continue
        url = photo.get("url") or photo.get("full_size_url") or next(
            (t.get("url") for t in photo.get("thumbnails") or [] if t.get("url")), None
        )
        if not url:
            continue
        media_id = service._remote_media_from_vinted_photo({
            "id": f"{stable_id}_{idx}",
            "url": url,
            "width": photo.get("width"),
            "height": photo.get("height"),
        })
        if media_id:
            ids.append(media_id)
    return ids


def _build_message(service: Any, conversation_id: str, message: dict[str, Any], side: str, my_id: int, existing: dict[str, Any] | None) -> tuple[dict[str, Any], bool]:
    data = message.get("data") or {}
    entity = data.get("entity") or {}
    entity_type = data.get("entity_type")
    sender = _message_sender(message, my_id, side)
    text = entity.get("body") if isinstance(entity.get("body"), str) else None
    if text is None:
        title = entity.get("title")
        text = str(title) if title is not None else None
    message_id = _message_id(conversation_id, message)
    candidate: dict[str, Any] = {
        "id": message_id,
        "conversationId": conversation_id,
        "sender": sender,
        "sentAt": message.get("created_at") or utc_now(),
    }
    if text:
        candidate["text"] = text
    photo_ids = _message_photo_ids(service, message, message_id)
    if photo_ids:
        candidate["photoIds"] = photo_ids
    if entity_type in ("offer_request_message", "offer_message"):
        candidate["offerId"] = _offer_id(message)
    significant = {"conversationId", "sender", "text", "photoIds", "sentAt", "offerId"}
    mapped, changed = _revise(existing, candidate, significant, utc_now())
    return mapped, changed


def _build_offers(service: Any, conversation: dict[str, Any], conversation_id: str, listing_ids: list[str], side: str) -> list[tuple[dict[str, Any], bool, dict[str, Any] | None]]:
    messages = conversation.get("messages") or []
    offer_positions = [
        index for index, message in enumerate(messages)
        if (message.get("data") or {}).get("entity_type") in ("offer_request_message", "offer_message")
    ]
    out: list[tuple[dict[str, Any], bool, dict[str, Any] | None]] = []
    for position in offer_positions:
        message = messages[position]
        data = message.get("data") or {}
        entity = data.get("entity") or {}
        entity_type = data.get("entity_type")
        is_buyer_offer = entity_type == "offer_request_message"
        has_later_offer = any(index > position for index in offer_positions)
        state_code = entity.get("status")
        state = "pending"
        if is_buyer_offer:
            try:
                status = int(state_code)
            except (TypeError, ValueError):
                status = 10
            if status == 20:
                state = "accepted"
            elif status == 30:
                state = "declined"
            elif status == 40:
                state = "expired"
            elif status == 50:
                state = "withdrawn"
            elif has_later_offer:
                state = "countered"
            else:
                state = "pending"
        elif has_later_offer:
            state = "countered"
        price = price_field(entity.get("price"), entity.get("currency") or "EUR")
        if not price:
            continue
        if is_buyer_offer:
            direction = "incoming" if side == "seller" else "outgoing"
        else:
            direction = "outgoing" if side == "seller" else "incoming"
        offer_id = _offer_id(message)
        candidate: dict[str, Any] = {
            "id": offer_id,
            "conversationId": conversation_id,
            "listingIds": list(listing_ids) or ["lst_unknown"],
            "price": price,
            "direction": direction,
            "state": state,
        }
        expires = entity.get("expires_at")
        if expires:
            candidate["expiresAt"] = expires
        candidate["_meta"] = {
            "isBuyerOffer": is_buyer_offer,
            "offerRequestId": entity.get("offer_request_id") or (entity.get("id") if is_buyer_offer else None),
            "transactionId": entity.get("transaction_id") or (conversation.get("data") or {}).get("id"),
            "messageId": _message_id(conversation_id, message),
            "side": side,
        }
        existing_row = service.store.one("SELECT revision, body FROM offers WHERE id=?", (offer_id,))
        existing = json.loads(existing_row["body"]) if existing_row else None
        significant = {"conversationId", "listingIds", "price", "direction", "state", "expiresAt", "_meta"}
        mapped, changed = _revise(existing, candidate, significant, utc_now())
        out.append((mapped, changed, existing_row))
    return out


def sync_one_conversation(service: Any, conversation_id: str, *, inbox_entry: dict[str, Any] | None = None) -> dict[str, Any] | None:
    conversation = service.client.conversation(conversation_id)
    row = service.store.one("SELECT * FROM conversations WHERE id=?", (conversation_id,))
    existing_body = json.loads(row["body"]) if row else None
    existing_meta = json.loads(row["meta"]) if row and row.get("meta") else {}
    side = _entry_side(inbox_entry, conversation, existing_meta)
    items = _entry_items(inbox_entry, conversation, existing_meta)
    escrow = _pick_escrow(conversation, existing_meta)
    listing_ids = [f"lst_{item['id']}" for item in items]
    my_id = service.client.my_id()
    participants = []
    for user in conversation.get("opposite_users") or []:
        data = user.get("data") or {}
        login = data.get("login_name") or data.get("login")
        if login:
            participants.append(str(login))
    data = conversation.get("data") or {}
    messages = conversation.get("messages") or []
    last_message_at = None
    for message in messages:
        created = message.get("created_at")
        if created and (last_message_at is None or created > last_message_at):
            last_message_at = created
    if inbox_entry:
        entry_last = (inbox_entry.get("last_message") or {}).get("created_at")
        if entry_last and (last_message_at is None or entry_last > last_message_at):
            last_message_at = entry_last
    now = utc_now()
    candidate = {
        "id": conversation_id,
        "participant": ", ".join(participants) if participants else "Vinted",
        "listingIds": listing_ids,
        "unreadCount": 1 if conversation.get("is_unread_by_current_user") else 0,
        "canReply": bool(conversation.get("allow_reply")),
    }
    if last_message_at:
        candidate["lastMessageAt"] = last_message_at
    if escrow:
        candidate["orderId"] = f"ord_{escrow}"
    significant = {"participant", "listingIds", "unreadCount", "lastMessageAt", "orderId", "canReply"}
    body, body_changed = _revise(existing_body, candidate, significant, now)
    meta = {
        "side": side,
        "items": items,
        "escrowOrderId": escrow,
        "createdAt": conversation.get("created_at") or existing_meta.get("createdAt"),
        "inboxStatuses": (inbox_entry or {}).get("statuses") or existing_meta.get("inboxStatuses") or [],
    }
    if not row or body_changed:
        service.store.upsert("conversations", {
            "id": conversation_id,
            "revision": body["revision"],
            "updated_at": body["updatedAt"],
            "participant": body.get("participant"),
            "unread_count": int(body.get("unreadCount") or 0),
            "last_message_at": body.get("lastMessageAt"),
            "listing_ids": json.dumps(listing_ids),
            "order_id": body.get("orderId"),
            "meta": json.dumps(meta, ensure_ascii=False),
            "body": json.dumps(body, ensure_ascii=False),
        })
        if body_changed:
            service.store.emit_change("conversation", conversation_id, body["revision"])
    else:
        service.store.execute("UPDATE conversations SET meta=? WHERE id=?", (json.dumps(meta, ensure_ascii=False), conversation_id))

    for message in messages:
        message_id = _message_id(conversation_id, message)
        existing_row = service.store.one("SELECT * FROM messages WHERE id=?", (message_id,))
        existing = json.loads(existing_row["body"]) if existing_row else None
        mapped, changed = _build_message(service, conversation_id, message, side, my_id, existing)
        if not existing_row or changed:
            service.store.upsert("messages", {
                "id": message_id,
                "conversation_id": conversation_id,
                "revision": mapped["revision"],
                "updated_at": mapped["updatedAt"],
                "sent_at": mapped.get("sentAt"),
                "sender": mapped.get("sender"),
                "body": json.dumps(mapped, ensure_ascii=False),
            })
            if changed:
                service.store.emit_change("message", message_id, mapped["revision"], parent_id=conversation_id)

    generated_ids: set[str] = set()
    message_ids = {str(m.get("id")) for m in messages if m.get("id")}
    for offer, changed, existing_row in _build_offers(service, conversation, conversation_id, listing_ids, side):
        generated_ids.add(offer["id"])
        if not existing_row or changed:
            service.store.upsert("offers", {
                "id": offer["id"],
                "conversation_id": conversation_id,
                "revision": offer["revision"],
                "updated_at": offer["updatedAt"],
                "state": offer.get("state"),
                "direction": offer.get("direction"),
                "body": json.dumps(offer, ensure_ascii=False),
            })
            if changed:
                service.store.emit_change("offer", offer["id"], offer["revision"], parent_id=conversation_id)
    # If an earlier fallback id was derived from a missing entity id, remove the
    # ghost only when its message is still in the fetched conversation.
    for row in service.store.query("SELECT id, body FROM offers WHERE conversation_id=?", (conversation_id,)):
        if row["id"] in generated_ids:
            continue
        try:
            existing = json.loads(row["body"])
        except ValueError:
            continue
        meta = existing.get("_meta") or {}
        if meta.get("messageId") in message_ids:
            service.store.delete("offers", "id", row["id"])
    return body


def _sync_conversations(service: Any, mode: str) -> None:
    entries = _inbox_entries(service)
    for entry in entries:
        conversation_id = entry.get("id")
        if not conversation_id:
            continue
        row = service.store.one("SELECT last_message_at, meta FROM conversations WHERE id=?", (conversation_id,))
        should_fetch = mode == "full" or not row
        if not should_fetch and row:
            previous = row.get("last_message_at") or ""
            current = (entry.get("last_message") or {}).get("created_at") or ""
            if current and current > previous:
                should_fetch = True
            old_meta = json.loads(row.get("meta") or "{}")
            old_items = [(str(i.get("id")), str(i.get("title"))) for i in old_meta.get("items") or []]
            new_items = [(str(i.get("id")), str(i.get("title"))) for i in (entry.get("data") or {}).get("inventory_items") or []]
            if new_items and new_items != old_items:
                should_fetch = True
            if not old_meta.get("side"):
                should_fetch = True
        if should_fetch:
            sync_one_conversation(service, conversation_id, inbox_entry=entry)


def _sync_notifications(service: Any, mode: str) -> None:
    page = 1
    looked = 0
    while True:
        payload = service.client.notifications(page=page, per_page=20)
        batch = payload.get("notifications") or []
        for notification in batch:
            notification_id = str(notification.get("id"))
            if not notification_id:
                continue
            resource, resource_id = resource_from_link(notification.get("link"))
            candidate: dict[str, Any] = {
                "id": notification_id,
                "title": notification_title(notification.get("entry_type"), notification.get("body") or ""),
                "body": notification.get("body") or "Notifica Vinted",
                "read": bool(notification.get("is_read")),
            }
            if resource:
                candidate["resource"] = resource
                if resource_id:
                    candidate["resourceId"] = resource_id
            existing_row = service.store.one("SELECT * FROM notifications WHERE id=?", (notification_id,))
            existing = json.loads(existing_row["body"]) if existing_row else None
            significant = {"title", "body", "read", "resource", "resourceId"}
            mapped, changed = _revise(existing, candidate, significant, utc_now())
            if not existing_row or changed:
                service.store.upsert("notifications", {
                    "id": notification_id,
                    "revision": mapped["revision"],
                    "updated_at": mapped["updatedAt"],
                    "read": 1 if mapped.get("read") else 0,
                    "body": json.dumps(mapped, ensure_ascii=False),
                })
                if changed:
                    service.store.emit_change("notification", notification_id, mapped["revision"])
        pagination = payload.get("pagination") or {}
        total_pages = int(pagination.get("total_pages") or page)
        if not batch or page >= total_pages or (mode != "full" and page >= 1):
            break
        page += 1
        looked += 1
        if looked > 100:
            break


def _order_state(texts: list[str]) -> str:
    combined = " ".join(texts).lower()
    if "annull" in combined or "cancel" in combined:
        return "cancelled"
    if "rimbors" in combined or "refund" in combined:
        return "refunded"
    if "contest" in combined or "dispute" in combined or "problem" in combined:
        return "disputed"
    if "restitu" in combined or "return" in combined:
        return "returned"
    if "consegnat" in combined or "delivered" in combined or "complet" in combined:
        return "completed"
    if "spedit" in combined or "shipped" in combined or "transit" in combined:
        return "shipped"
    return "paid"


def _ensure_sold_listing(service: Any, item: dict[str, Any] | None, *, listing_id: str, title: str, price: dict[str, Any] | None, order_id: str) -> None:
    existing = service.store.one("SELECT * FROM listings WHERE id=?", (listing_id,))
    if existing:
        body = json.loads(existing["body"])
        if body.get("state") in ("active", "hidden", "reserved", "pending"):
            now = utc_now()
            body["state"] = "sold"
            body["revision"] = int(existing["revision"]) + 1
            body["updatedAt"] = now
            service._save_listing_body(body)
            service.store.emit_change("listing", listing_id, body["revision"])
        return
    marketplace = str(item["id"]) if item else f"sale_{order_id}_{hashlib.sha1(title.encode()).hexdigest()[:8]}"
    now = utc_now()
    body = listing_body(
        marketplace_id=marketplace,
        revision=1,
        updated_at=now,
        title=title,
        state="sold",
        price=price,
        listed_at=None,
        last_seen_at=now,
        views=0,
        favorites=0,
        editable_fields=[],
    )
    service._save_listing_body(body)
    service.store.emit_change("listing", listing_id, 1)


def _sync_orders(service: Any) -> None:
    page, parsed = service.client.orders_page("sold")
    entries = {entry.get("id"): entry for entry in _inbox_entries(service)}
    for order in parsed:
        conversation_id = order["conversationId"]
        row = service.store.one("SELECT * FROM conversations WHERE id=?", (conversation_id,))
        if not row:
            entry = entries.get(conversation_id)
            sync_one_conversation(service, conversation_id, inbox_entry=entry)
            row = service.store.one("SELECT * FROM conversations WHERE id=?", (conversation_id,))
        meta = json.loads(row["meta"]) if row and row.get("meta") else {}
        items_meta = meta.get("items") or []
        escrow = meta.get("escrowOrderId") or conversation_id
        order_id = f"ord_{escrow}"
        existing_row = service.store.one("SELECT * FROM orders WHERE id=?", (order_id,))
        existing = json.loads(existing_row["body"]) if existing_row else None
        order_items: list[dict[str, Any]] = []
        needs_review = False
        for index, parsed_item in enumerate(order.get("items") or []):
            title = parsed_item.get("title") or "Articolo"
            meta_item = None
            if len(items_meta) == len(order.get("items") or []):
                meta_item = items_meta[index]
            elif len(items_meta) == 1:
                meta_item = items_meta[0]
            else:
                meta_item = next((m for m in items_meta if str(m.get("title", "")).lower() == title.lower()), None)
            if meta_item:
                listing_id = f"lst_{meta_item['id']}"
            else:
                listing_id = f"lst_sale_{escrow}_{index}"
                needs_review = True
            price = money(int(parsed_item.get("priceMinor") or 0), parsed_item.get("currency") or order.get("currency") or "EUR")
            _ensure_sold_listing(service, meta_item, listing_id=listing_id, title=title, price=price, order_id=order_id)
            order_items.append({
                "listingId": listing_id,
                "title": title,
                "quantity": 1,
                "lineTotal": price,
            })
        if not order_items:
            continue
        now = utc_now()
        placed = meta.get("createdAt") or now
        total = sum(int(i["lineTotal"]["amountMinor"]) for i in order_items)
        candidate: dict[str, Any] = {
            "id": order_id,
            "marketplaceId": str(escrow),
            "state": _order_state(order.get("statuses") or []),
            "items": order_items,
            "saleTotal": money(total, order_items[0]["lineTotal"]["currency"]),
            "placedAt": placed,
            "paidAt": placed,
            "conversationId": conversation_id,
            "packing": (existing or {}).get("packing", "unpacked"),
            "source": "marketplace",
            "needsReview": needs_review,
        }
        if (existing or {}).get("labelId"):
            candidate["labelId"] = existing["labelId"]
        if (existing or {}).get("shipBy"):
            candidate["shipBy"] = existing["shipBy"]
        significant = {
            "marketplaceId", "state", "items", "saleTotal", "placedAt", "paidAt",
            "conversationId", "source", "needsReview", "shipBy", "labelId",
        }
        mapped, changed = _revise(existing, candidate, significant, now)
        if not existing_row or changed:
            service.store.upsert("orders", {
                "id": order_id,
                "marketplace_id": str(escrow),
                "revision": mapped["revision"],
                "updated_at": mapped["updatedAt"],
                "state": mapped["state"],
                "placed_at": mapped.get("placedAt"),
                "ship_by": mapped.get("shipBy"),
                "conversation_id": conversation_id,
                "packing": mapped.get("packing") or "unpacked",
                "label_id": mapped.get("labelId"),
                "needs_review": 1 if mapped.get("needsReview") else 0,
                "source": mapped.get("source"),
                "body": json.dumps(mapped, ensure_ascii=False),
            })
            if changed:
                service.store.emit_change("order", order_id, mapped["revision"])


def _photos_from_item(item: dict[str, Any]) -> list[dict[str, Any]]:
    photos = item.get("photos") or []
    if not photos and item.get("photo"):
        photos = [item["photo"]]
    return [p for p in photos if isinstance(p, dict)]


def _sync_listings(service: Any, mode: str) -> None:
    wardrobe = service.client.all_wardrobe()
    seen: set[str] = set()
    for item in wardrobe:
        marketplace_id = str(item.get("id"))
        if not marketplace_id:
            continue
        seen.add(marketplace_id)
        if item.get("is_draft"):
            # Vinted's own draft editor is kept untouched. The local Draft API is
            # for Vintired-authored drafts, not a mirror of Vinted's draft form.
            continue
        draft: dict[str, Any] | None = None
        try:
            draft = service.client.item_draft(int(marketplace_id))
        except NotFound:
            draft = None
        title = (draft or {}).get("title") or item.get("title") or "Articolo"
        price = price_field((draft or {}).get("price") or item.get("price"), item.get("currency") or "EUR")
        photo_ids: list[str] = []
        for photo in _photos_from_item((draft or {}).get("photos") and {"photos": draft["photos"]} or item):
            media_id = service._remote_media_from_vinted_photo(photo)
            if media_id:
                photo_ids.append(media_id)
        attributes: dict[str, Any] | None = None
        category_id = None
        description = None
        if draft:
            attributes = attr.from_vinted_draft(draft)
            brand_dto = draft.get("brand_dto") or {}
            if draft.get("brand_id") is not None and brand_dto.get("title"):
                service.store.cache_brand(int(draft["brand_id"]), str(brand_dto["title"]))
            if draft.get("catalog_id") is not None:
                category_id = f"cat_{draft['catalog_id']}"
            description = draft.get("description")
        else:
            label = item.get("status") or item.get("item_box", {}).get("second_line")
            fallback: dict[str, Any] = {}
            if isinstance(label, str):
                cid = attr.CONDITION_IDS.get(label.strip().lower())
                if cid is not None:
                    fallback["condition"] = f"condition_{cid}"
            brand = item.get("brand")
            if isinstance(brand, dict) and brand.get("title"):
                fallback["brandName"] = brand["title"]
            elif item.get("brand_title"):
                fallback["brandName"] = item["brand_title"]
            attributes = fallback or None
        existing_row = service.store.one("SELECT * FROM listings WHERE id=?", (f"lst_{marketplace_id}",))
        existing = json.loads(existing_row["body"]) if existing_row else {}
        local = existing.get("local")
        now = utc_now()
        candidate = listing_body(
            marketplace_id=marketplace_id,
            revision=int(existing.get("revision", 0)) if existing else 1,
            updated_at=existing.get("updatedAt") or now,
            title=title,
            state=listing_state(item),
            description=description,
            price=price,
            category_id=category_id,
            attributes=attributes,
            photo_ids=photo_ids,
            local=local,
            marketplace_url=item.get("url") or f"{service.client.web}/items/{marketplace_id}",
            last_seen_at=now,
            views=item.get("view_count"),
            favorites=item.get("favourite_count"),
            editable_fields=["title", "description", "price", "categoryId", "attributes", "photoIds"] if item.get("can_edit") else [],
        )
        significant = {
            "marketplaceId", "state", "title", "description", "price", "categoryId",
            "attributes", "photoIds", "local", "marketplaceUrl", "views", "favorites",
        }
        mapped, changed = _revise(existing or None, candidate, significant, now)
        if not existing_row or changed:
            service._save_listing_body(mapped)
            if changed:
                service.store.emit_change("listing", mapped["id"], mapped["revision"])
    if mode == "full":
        rows = service.store.query("SELECT * FROM listings WHERE state IN ('active','pending','reserved','hidden')")
        for row in rows:
            if str(row["marketplace_id"]) in seen:
                continue
            # A sold item may already be represented by an order. A missing
            # active listing is a confirmed removal only after the full
            # wardrobe fetch completed successfully.
            order = service.store.one(
                "SELECT id FROM orders WHERE body LIKE ? LIMIT 1",
                (f'%"{row["id"]}"%',),
            )
            if order:
                continue
            body = json.loads(row["body"])
            body["state"] = "removed"
            body["revision"] = int(row["revision"]) + 1
            body["updatedAt"] = utc_now()
            service._save_listing_body(body)
            service.store.emit_change("listing", body["id"], body["revision"], kind="deleted")


def run_sync(service: Any, payload: dict[str, Any], job_id: str) -> dict[str, Any]:
    mode = payload.get("mode") or "full"
    if mode not in ("full", "incremental"):
        raise VintiredProblem(code="invalid_mode", message="Sync mode must be full or incremental.", status_code=422)
    resources = set(payload.get("resources") or sorted(SUPPORTED_RESOURCES))
    unsupported = resources - SUPPORTED_RESOURCES
    if unsupported:
        raise VintiredProblem(
            code="unsupported_sync_resource",
            message=f"Unsupported sync resources: {', '.join(sorted(unsupported))}.",
            status_code=422,
        )
    try:
        if resources & {"conversation", "message", "offer", "order"}:
            _sync_conversations(service, mode)
        if "notification" in resources:
            _sync_notifications(service, mode)
        if "order" in resources:
            _sync_orders(service)
        if "listing" in resources:
            _sync_listings(service, mode)
    except VintiredProblem:
        raise
    except Exception as exc:
        raise VintiredProblem(code="sync_failed", message=f"{type(exc).__name__}: {exc}", status_code=502) from exc
    service.store.set_setting("lastSuccessfulSyncAt", utc_now())
    service.store.set_setting("lastSyncMode", mode)
    return {"pollAfterSeconds": 1}
