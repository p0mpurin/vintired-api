"""Mapping between Vintired's opaque attributes and Vinted upload fields."""

from __future__ import annotations

import re
from typing import Any


CONDITION_IDS = {
    "new_with_tags": 6,
    "new_without_tags": 1,
    "very_good": 2,
    "good": 3,
    "satisfactory": 4,
    "nuovo_con_cartellino": 6,
    "nuovo_senza_cartellino": 1,
    "ottime": 2,
    "buone": 3,
    "discrete": 4,
}

CONDITION_LABELS = {
    6: "Nuovo con cartellino",
    1: "Nuovo senza cartellino",
    2: "Ottime",
    3: "Buone",
    4: "Discrete",
}


def _first(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return value[0] if value else None
    return value


def _all(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _trailing_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
        match = re.search(r"(\d+)$", text)
        if match:
            return int(match.group(1))
    return None


def condition_id(value: Any) -> int | None:
    value = _first(value)
    if value is None:
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip().lower()
    if text in CONDITION_IDS:
        return CONDITION_IDS[text]
    if text.startswith("condition_"):
        return _trailing_int(text)
    if text.isdigit():
        return int(text)
    return None


def parse_vinted_attributes(attributes: dict[str, Any] | None) -> dict[str, Any]:
    """Convert the API's opaque value map into Vinted upload field values."""
    attributes = attributes or {}
    brand = _first(attributes.get("brand"))
    brand_name = attributes.get("brandName") or attributes.get("brand_name")
    brand_id: int | None = None
    custom_brand: str | None = None
    if brand is not None:
        bid = _trailing_int(brand)
        if bid is not None:
            brand_id = bid
        elif isinstance(brand, str) and brand.strip():
            custom_brand = brand.strip()
    if brand_name and isinstance(brand_name, str) and brand_name.strip():
        custom_brand = brand_name.strip()

    size = _first(attributes.get("size"))
    size_id = _trailing_int(size) if size is not None else None

    colors = _all(attributes.get("colors") or attributes.get("color") or attributes.get("colorIds"))
    color_ids = [cid for cid in (_trailing_int(c) for c in colors) if cid is not None]

    parcel = _first(attributes.get("parcelSize") or attributes.get("packageSize") or attributes.get("package_size"))
    package_size_id = _trailing_int(parcel) if parcel is not None else None

    condition = condition_id(attributes.get("condition"))

    extra: dict[str, list[int]] = {}
    reserved = {
        "brand", "brandName", "brand_name", "condition", "size", "colors", "color",
        "colorIds", "parcelSize", "packageSize", "package_size",
    }
    for code, value in attributes.items():
        if code in reserved:
            continue
        ids: list[int] = []
        for item in _all(value):
            number = _trailing_int(item)
            if number is not None:
                ids.append(number)
        if ids:
            extra[code] = ids
    return {
        "brandId": brand_id,
        "brand": custom_brand,
        "conditionId": condition,
        "sizeId": size_id,
        "colorIds": color_ids,
        "packageSizeId": package_size_id,
        "extraAttributes": extra,
    }


def from_vinted_draft(item: dict[str, Any]) -> dict[str, Any]:
    """Build the API's opaque attribute map from an upload/editable Vinted item."""
    attributes: dict[str, Any] = {}
    brand_id = item.get("brand_id")
    brand_dto = item.get("brand_dto") or {}
    brand_title = brand_dto.get("title") or item.get("brand_title") or ""
    if brand_id is not None:
        # Brand id 1 is Vinted's "List without brand" choice and must survive
        # read/edit round trips just like a normal brand id.
        attributes["brand"] = f"brand_{brand_id}"
    if brand_title:
        attributes["brandName"] = brand_title
    if item.get("size_id") is not None:
        attributes["size"] = f"size_{item['size_id']}"
    colors = []
    for key in ("color1_id", "color2_id"):
        if item.get(key) is not None:
            colors.append(f"color_{item[key]}")
    if item.get("color_ids"):
        colors = [f"color_{c}" for c in item["color_ids"]]
    if colors:
        attributes["colors"] = colors
    if item.get("package_size_id") is not None:
        attributes["parcelSize"] = f"parcel_{item['package_size_id']}"

    for attr in item.get("item_attributes") or []:
        code = attr.get("code")
        ids = attr.get("ids") or []
        if not code:
            continue
        if code == "condition":
            if ids:
                attributes["condition"] = f"condition_{ids[0]}"
        elif ids:
            attributes[code] = [str(i) for i in ids]
    return attributes


def item_attributes_from_api(attributes: dict[str, Any] | None) -> list[dict[str, Any]]:
    parsed = parse_vinted_attributes(attributes)
    result: list[dict[str, Any]] = []
    for code, ids in parsed["extraAttributes"].items():
        if ids:
            result.append({"code": code, "ids": [int(i) for i in ids]})
    if parsed["conditionId"] is not None:
        result.append({"code": "condition", "ids": [int(parsed["conditionId"])]})
    return result
