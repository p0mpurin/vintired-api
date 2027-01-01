"""Read Vinted Italia web API responses with a local browser session."""
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlencode, quote
from uuid import UUID

ROOT = Path(__file__).resolve().parent
if (ROOT / ".deps").is_dir():
    sys.path.insert(0, str(ROOT / ".deps"))
from curl_cffi import requests

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36 Edg/159.0.0.0"


class VintedError(RuntimeError):
    pass


def positive(value):
    if not re.fullmatch("[1-9][0-9]*", str(value)):
        raise ValueError("Expected a positive integer")
    return int(value)


def parse(response) -> dict:
    status = response.status_code
    if status in (401, 403, 429):
        reason = {401: "session expired", 403: "access denied or anti-bot block",
                  429: "rate limited"}[status]
        raise VintedError(f"HTTP {status}: {reason}")
    try:
        data = response.json()
    except ValueError:
        raise VintedError(f"HTTP {status}: non-JSON response, possible anti-bot page") from None
    if not isinstance(data, dict):
        raise VintedError("Expected a JSON object")
    code = data.get("code", 0)
    if status != 200 or code not in (0, "0"):
        raise VintedError(f"HTTP {status}, Vinted code {code!r}")
    return data


class Vinted:
    def __init__(self, session_file=ROOT / ".env"):
        cfg = dict(os.environ)
        path = Path(session_file)
        if path.exists():
            for line in path.read_text(encoding="utf-8-sig").splitlines():
                if line.startswith("VINTED_") and "=" in line:
                    key, value = line.split("=", 1)
                    cfg[key] = value.strip()
        domain = cfg.get("VINTED_DOMAIN", "vinted.it").lower().strip(".")
        if not re.fullmatch(r"vinted\.[a-z]{2,3}(?:\.[a-z]{2})?", domain):
            raise ValueError("Expected a Vinted base domain")
        self.domain = domain
        self.sessions = {}
        self.last = 0.0
        for host in ("www", "api"):
            prefix = "VINTED_" + host.upper() + "_"
            headers = {"User-Agent": UA, "Accept": "application/json, text/plain, */*, image/webp",
                       "Accept-Language": "it-IT,it;q=0.9,en;q=0.8", "locale": "it-IT",
                       "Referer": f"https://www.{domain}/", "priority": "u=1, i",
                       "sec-fetch-site": "same-origin" if host == "www" else "same-site",
                       "sec-fetch-mode": "cors", "sec-fetch-dest": "empty",
                       "sec-ch-ua": '"Microsoft Edge";v="159", "Not/A)Brand";v="8", "Chromium";v="159"',
                       "sec-ch-ua-platform": '"Windows"', "sec-ch-ua-mobile": "?0"}
            if host == "api":
                headers["Origin"] = headers["Referer"][:-1]
            for name in ("X-CSRF-Token", "X-Anon-Id"):
                value = cfg.get(prefix + name.upper().replace("-", "_"))
                if value:
                    headers[name] = value
            session = requests.Session(impersonate="chrome", headers=headers)
            for pair in cfg.get(prefix + "COOKIE", "").split(";"):
                name, sep, value = pair.strip().partition("=")
                if sep:
                    session.cookies.set(name, value, domain=host + "." + domain)
            self.sessions[host] = session

    def close(self):
        for session in self.sessions.values():
            session.close()

    def _read(self, path, category=None, **params):
        host = "www" if path.startswith("/api/v2/") else "api"
        url = f"https://{host}.{self.domain}{path}"
        if params:
            url += "?" + urlencode(params, quote_via=quote)
        options = dict(timeout=15, allow_redirects=False)
        time.sleep(max(0, self.last + 1 - time.monotonic()))
        self.last = time.monotonic()
        session = self.sessions[host]
        try:
            if path == "/api/v2/item_upload/attributes":
                payload = {"attributes": [{"code": "category", "value": [positive(category)]}]}
                response = session.post(url, json=payload, headers={
                    "Origin": f"https://www.{self.domain}"}, **options)
            else:
                response = session.get(url, **options)
        except requests.RequestsError as exc:
            raise VintedError(f"Transport failure ({type(exc).__name__})") from None
        return parse(response)

    def current_user(self):
        return self._read("/api/v2/users/current")

    def wardrobe(self, page=1, per_page=96, order="newest_first"):
        uid = positive(self.current_user()["user"]["id"])
        return self._wardrobe(uid, page, per_page, order)

    def _wardrobe(self, uid, page, per_page, order):
        data = self._read(f"/api/v2/wardrobe/{uid}/items", page=positive(page),
                          per_page=positive(per_page), order=order)
        if int(data["pagination"]["current_page"]) != int(page):
            raise VintedError("Wrong wardrobe page")
        return data

    def iter_wardrobe(self, per_page=96, order="newest_first"):
        """Yield distinct items and check the reported total on exhaustion."""
        uid = positive(self.current_user()["user"]["id"])
        seen = set()
        page = 1
        while True:
            data = self._wardrobe(uid, page, per_page, order)
            meta = data["pagination"]
            before = len(seen)
            for item in data["items"]:
                if item["id"] not in seen:
                    seen.add(item["id"])
                    yield item
            if page >= int(meta["total_pages"]):
                if len(seen) != int(meta["total_entries"]):
                    raise VintedError("Wardrobe count changed or items missing")
                return
            if len(seen) == before:
                raise VintedError("Wardrobe pagination stalled")
            page += 1

    def draft(self, item_id):
        data = self._read(f"/api/v2/item_upload/items/{positive(item_id)}")
        if str(data["item"]["id"]) != str(item_id):
            raise VintedError("Wrong item")
        return data

    def categories(self):
        return self._read("/api/v2/item_upload/catalogs")

    def category_search(self, keyword):
        return self._read("/api/v2/item_upload/catalogs/search", keyword=keyword)

    def attributes(self, category_id):
        return self._read("/api/v2/item_upload/attributes", category=category_id)

    def brands(self, keyword):
        return self._read("/api/v2/item_upload/brands", keyword=keyword)

    def colors(self):
        return self._read("/api/v2/item_upload/colors")

    def search(self, text, page=1, per_page=10, order="relevance"):
        return self._read("/svc-catalogue/items", search_text=text, page=positive(page),
                          per_page=positive(per_page), order=order)

    def filters(self, text):
        return self._read("/svc-filters/filters", search_text=text)

    def suggestions(self, text):
        return self._read("/search-bar/v2/suggestions", search_text=text)

    def inbox(self, page=1, per_page=20):
        return self._read("/messaging/main/inbox", page=positive(page), per_page=positive(per_page))

    def conversation(self, conversation_id):
        cid = str(UUID(str(conversation_id)))
        data = self._read("/messaging/main/conversations/" + cid)
        if str(data["id"]) != cid:
            raise VintedError("Wrong conversation")
        return data

    def unread_messages(self):
        return self._read("/messaging/main/users/unread_count")

    def notifications(self, page=1, per_page=20):
        return self._read("/inbox-notifications/v1/notifications", page=positive(page),
                          per_page=positive(per_page))

    def unread_notifications(self):
        return self._read("/inbox-notifications/v1/notifications/unread_count")

    def balance(self):
        return self._read("/ledger/wallet/balance")


if __name__ == "__main__":
    try:
        client = Vinted()
        try:
            print(json.dumps(client.current_user(), allow_nan=False))
        finally:
            client.close()
    except (VintedError, ValueError, OSError, KeyError) as error:
        sys.exit(str(error))
