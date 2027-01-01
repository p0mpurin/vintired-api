"""Parsers for the server-rendered parts of Vinted."""

from __future__ import annotations

import json
import re
from typing import Any

from bs4 import BeautifulSoup


_PUSH = re.compile(r"self\.__next_f\.push\(\[1,(\".*?\")\]\)</script>", re.S)


def rsc_payload(html: str) -> str:
    out: list[str] = []
    for match in _PUSH.finditer(html):
        try:
            out.append(json.loads(match.group(1)))
        except ValueError:
            continue
    return "".join(out)


def extract_plugins(html: str) -> list[dict[str, Any]]:
    rsc = rsc_payload(html)
    decoder = json.JSONDecoder()
    best: list[dict[str, Any]] = []
    for match in re.finditer(r'\{"plugins":\s*\[', rsc):
        try:
            obj, _ = decoder.raw_decode(rsc, match.start())
        except ValueError:
            continue
        plugins = obj.get("plugins") or []
        if len(plugins) > len(best):
            best = plugins
    return best


def extract_ld_json(html: str) -> dict[str, Any]:
    match = re.search(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)
    if not match:
        return {}
    try:
        data = json.loads(match.group(1))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def item_details_from_page(html: str, item_id: int) -> dict[str, Any]:
    plugins = extract_plugins(html)
    ld = extract_ld_json(html)
    out: dict[str, Any] = {"id": item_id, "marketplaceId": str(item_id)}
    offers = ld.get("offers") or {}
    if ld:
        out.update(
            {
                "title": ld.get("name"),
                "description": ld.get("description"),
                "price": str(offers.get("price")) if offers.get("price") is not None else None,
                "currency": offers.get("priceCurrency"),
                "availability": offers.get("availability"),
                "marketplaceUrl": offers.get("url"),
                "brand": (ld.get("brand") or {}).get("name"),
                "category": ld.get("category"),
            }
        )
    attrs: dict[str, Any] = {}
    photos: list[str] = []
    for plugin in plugins:
        name = plugin.get("name")
        data = plugin.get("data") or {}
        if name == "attributes":
            for attr in data.get("attributes") or []:
                d = attr.get("data") or {}
                attrs[attr.get("code") or d.get("title")] = d.get("value")
        elif name == "description":
            out["description"] = data.get("description") or out.get("description")
            if data.get("translated_description"):
                out["translated_description"] = data["translated_description"]
        elif name == "user_info_header":
            out["seller"] = {
                k: data.get(k)
                for k in (
                    "name", "feedback_count", "feedback_reputation", "business",
                    "badges", "last_seen", "location", "id",
                )
                if data.get(k) not in (None, [], "")
            }
        elif name in ("ask_seller", "buy", "make_offer"):
            for key in ("can_buy", "instant_buy", "is_hidden", "is_reserved", "seller_id", "reservation", "offer_price"):
                if key in data and key not in out:
                    out[key] = data[key]
            if data.get("photos") and not photos:
                for ph in data["photos"]:
                    url = ph.get("url") or ph.get("full_size_url") or next(
                        (t.get("url") for t in ph.get("thumbnails") or [] if t.get("url")), None
                    )
                    if url:
                        photos.append(url)
        elif name == "high_demand_signal_info" and data.get("title"):
            out["signal"] = data["title"]
        elif name == "summary":
            out["summary"] = [
                " ".join(str(e.get("value", "")) for e in line.get("elements", []) if e.get("value"))
                for line in data.get("lines") or []
            ]
    if attrs:
        out["attributes"] = attrs
    if photos and "photos" not in out:
        out["photos"] = photos
    out["pluginsSeen"] = [p.get("name") for p in plugins]
    return {k: v for k, v in out.items() if v not in (None, "", [], {})}


def flatten_catalogs(catalogs: list[dict[str, Any]], parent_id: str | None = None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for node in catalogs:
        cid = str(node.get("id"))
        children = node.get("catalogs") or []
        out.append({
            "id": cid,
            "title": node.get("title") or "Senza titolo",
            "parentId": parent_id,
            "leaf": not children,
        })
        out.extend(flatten_catalogs(children, cid))
    return out


def parse_orders_page(html: str) -> list[dict[str, Any]]:
    """Extract order cards. Orders can contain more than one item row."""
    soup = BeautifulSoup(html, "html.parser")
    grouped: dict[str, dict[str, Any]] = {}
    for anchor in soup.select('a[data-testid="my-orders-item"]'):
        href = anchor.get("href") or ""
        match = re.search(r"/inbox/([0-9a-fA-F-]+)", href)
        conversation_id = match.group(1) if match else href.rstrip("/").split("/")[-1]
        order = grouped.setdefault(conversation_id, {
            "conversationId": conversation_id,
            "items": [],
            "statuses": [],
            "priceMinor": 0,
            "currency": "EUR",
        })
        title_node = anchor.select_one('[data-testid="my-orders-item--title"]')
        body = anchor.select_one('[data-testid="my-orders-item--content"]')
        image = anchor.select_one('[data-testid="my-orders-item-image--img"]')
        title = title_node.get_text(" ", strip=True) if title_node else "Articolo"
        price_text = ""
        status_text = ""
        if body:
            spans = [s.get_text(" ", strip=True) for s in body.select("span")]
            if spans:
                price_text = spans[0]
                if len(spans) > 1:
                    status_text = " ".join(spans[1:])
            if not price_text:
                price_text = body.get_text(" ", strip=True)
        price_minor, currency = price_to_minor(price_text) or (None, None)
        if price_minor is not None:
            order["items"].append({
                "title": title,
                "priceMinor": price_minor,
                "photoUrl": image.get("src") if image else None,
                "conversationId": conversation_id,
            })
            order["priceMinor"] += price_minor
            if currency and order["currency"] != currency:
                order["currency"] = currency
        if status_text and status_text not in order["statuses"]:
            order["statuses"].append(status_text)
        order["statusText"] = status_text or order.get("statusText", "")
    return list(grouped.values())


def price_to_minor(value: Any) -> tuple[int | None, str | None] | None:
    if value is None:
        return None
    if isinstance(value, dict):
        amount = value.get("amount")
        currency = value.get("currency_code") or value.get("currency")
    else:
        text = str(value).strip()
        m = re.search(r"-?\d+(?:[.,]\d+)?", text)
        if not m:
            return None
        amount = m.group(0).replace(",", ".")
        currency = "EUR" if "€" in text else None
    if amount is None:
        return None
    try:
        from decimal import Decimal, ROUND_HALF_UP

        minor = int((Decimal(str(amount)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except Exception:
        return None
    return minor, currency


def minor_to_vinted(minor: int) -> str:
    value = f"{minor / 100:.2f}".rstrip("0").rstrip(".")
    return value or "0"
