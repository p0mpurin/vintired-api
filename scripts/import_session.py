#!/usr/bin/env python
"""Import a Vinted web session into Vintired's private session file.

Supported sources:
  --zen        A Firefox/Zen profile (auto-detected when omitted)
  --cookies    A Firefox/Zen cookies.sqlite path
  --storage-state  A Playwright/Chrome storageState JSON (exported by the capture scripts)

Cookie values are never printed. The file is written with user-only permissions
where the platform supports it. Pass --session-file to test an import without
replacing the live one.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _profiles() -> list[Path]:
    roots = [
        Path(os.environ.get("APPDATA", "")) / "Zen" / "Profiles",
        Path(os.environ.get("APPDATA", "")) / "zen" / "Profiles",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Zen" / "Profiles",
        Path.home() / ".zen",
    ]
    out: list[Path] = []
    for root in roots:
        if not root.exists():
            continue
        for candidate in root.glob("*/cookies.sqlite"):
            if candidate.is_file():
                out.append(candidate)
    return out


def _copy_cookie_db(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(source) + suffix)
        if candidate.exists():
            shutil.copy2(candidate, Path(str(target) + suffix))


def cookies_from_firefox(path: Path) -> tuple[list[dict], list[str]]:
    with tempfile.TemporaryDirectory(prefix="vintired-cookie-") as tmp:
        copy = Path(tmp) / "cookies.sqlite"
        _copy_cookie_db(path, copy)
        connection = sqlite3.connect(str(copy))
        connection.row_factory = sqlite3.Row
        try:
            rows = connection.execute(
                "SELECT host, name, value, path, isSecure, isHttpOnly, expiry, sameSite "
                "FROM moz_cookies WHERE host LIKE '%vinted%'"
            ).fetchall()
        finally:
            connection.close()
    cookies: list[dict] = []
    for row in rows:
        expiry = row["expiry"] or 0
        if expiry > 10_000_000_000:
            expiry = int(expiry / 1000)
        cookies.append({
            "name": row["name"],
            "value": row["value"],
            "domain": row["host"],
            "path": row["path"] or "/",
            "secure": bool(row["isSecure"]),
            "httpOnly": bool(row["isHttpOnly"]),
            "expires": int(expiry) if expiry else 0,
            "sameSite": row["sameSite"],
        })
    return cookies, []


def cookies_from_storage_state(path: Path) -> tuple[list[dict], list[str]]:
    state = json.loads(path.read_text(encoding="utf-8"))
    cookies = []
    for cookie in state.get("cookies", []):
        if "vinted" not in str(cookie.get("domain", "")):
            continue
        cookies.append({
            "name": cookie.get("name"),
            "value": cookie.get("value"),
            "domain": cookie.get("domain"),
            "path": cookie.get("path") or "/",
            "secure": bool(cookie.get("secure")),
            "httpOnly": bool(cookie.get("httpOnly")),
            "expires": cookie.get("expires"),
            "sameSite": cookie.get("sameSite"),
        })
    return cookies, []


def zen_is_running() -> bool:
    """True while any Zen process is alive; cookie deletion requires a closed browser."""
    try:
        if sys.platform == "win32":
            result = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq zen.exe", "/NH"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            return "zen.exe" in (result.stdout or "").lower()
        result = subprocess.run(
            ["pgrep", "-x", "zen"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return result.returncode == 0
    except Exception:
        return False


def _replace_cookie_db(temp: Path, target: Path) -> None:
    """Replace a closed Zen cookie DB, tolerating short Windows handle races."""
    last_error: Exception | None = None
    for attempt in range(5):
        try:
            os.replace(temp, target)
            return
        except PermissionError as exc:
            last_error = exc
            if attempt < 4:
                if zen_is_running():
                    raise RuntimeError("Zen reopened during cleanup; quit it and retry.") from exc
                time.sleep(0.5)
    if sys.platform == "win32":
        quote = lambda value: str(value).replace("'", "''")
        command = (
            f"Move-Item -LiteralPath '{quote(temp)}' "
            f"-Destination '{quote(target)}' -Force -ErrorAction Stop"
        )
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode == 0:
            return
        detail = (result.stderr or result.stdout or "").strip().splitlines()[-1:] or ["Move-Item failed"]
        raise RuntimeError(f"Could not replace the Zen cookie database: {detail[0]}") from last_error
    if last_error is not None:
        raise last_error


def remove_vinted_cookies(path: Path) -> int:
    """Delete only Vinted cookies from a closed Firefox/Zen cookie database.

    Firefox/Zen uses WAL mode. Directly writing the live cookies.sqlite can fail
    with SQLite's misleading "attempt to write a readonly database" while Zen's
    WAL/SHM state is in flux. Read the closed source read-only, make a clean
    backup copy, delete only Vinted rows there, verify, then atomically replace
    the database and remove the stale WAL/SHM sidecars.
    """
    if zen_is_running():
        raise RuntimeError("Zen is still running; close it before cleaning Vinted cookies.")
    source = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=10)
    # Stage outside the Zen profile: a SQLite backup destination inside the same
    # profile can deadlock against the reading connection and hold the cookie DB.
    fd, temp_name = tempfile.mkstemp(prefix=f"{path.name}.", suffix=".cleanup")
    os.close(fd)
    temp = Path(temp_name)
    dest = None
    try:
        dest = sqlite3.connect(str(temp))
        source.backup(dest)
        dest.execute("PRAGMA journal_mode=DELETE")
        dest.execute("PRAGMA secure_delete=ON")
        cursor = dest.execute("DELETE FROM moz_cookies WHERE host LIKE '%vinted%'")
        dest.commit()
        removed = int(cursor.rowcount)
        remaining = dest.execute("SELECT COUNT(*) FROM moz_cookies WHERE host LIKE '%vinted%'").fetchone()[0]
        if remaining:
            raise RuntimeError(f"Vinted cookie cleanup incomplete ({remaining} rows remain).")
        dest.execute("VACUUM")
        dest.commit()
        dest.close()
        dest = None
        source.close()
        source = None
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        _replace_cookie_db(temp, path)
        for suffix in ("-wal", "-shm"):
            try:
                Path(str(path) + suffix).unlink()
            except FileNotFoundError:
                pass
        return removed
    finally:
        if dest is not None:
            dest.close()
        if source is not None:
            source.close()
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def choose_source(args: argparse.Namespace) -> tuple[Path, str]:
    if args.cookies:
        return Path(args.cookies).expanduser(), "firefox"
    if args.storage_state:
        return Path(args.storage_state).expanduser(), "storage"
    profiles = _profiles()
    if not profiles:
        raise SystemExit("No Zen/Firefox cookie database found. Use --cookies PATH or --storage-state PATH.")
    ranked = []
    for profile in profiles:
        try:
            cookies, _ = cookies_from_firefox(profile)
        except Exception:
            continue
        score = sum(1 for c in cookies if c["name"] in ("access_token_web", "refresh_token_web", "_vinted_fr_session"))
        if cookies:
            ranked.append((score, profile.stat().st_mtime, profile))
    if not ranked:
        raise SystemExit("No Vinted cookies found in the detected Zen/Firefox profiles.")
    ranked.sort(reverse=True)
    return ranked[0][2], "firefox"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cookies", help="Path to a Firefox/Zen cookies.sqlite")
    parser.add_argument("--storage-state", help="Path to a Playwright/Chrome storageState JSON")
    parser.add_argument("--session-file", default=str(ROOT / ".secrets" / "vinted-session.json"))
    parser.add_argument("--domain", default="it")
    parser.add_argument("--source", default=None, help="Source label stored for diagnostics (for example electron).")
    parser.add_argument("--no-verify", action="store_true")
    parser.add_argument("--isolate-vinted", action="store_true",
                        help="After a verified Zen import, remove only Vinted cookies from the closed Zen profile.")
    args = parser.parse_args()

    source, kind = choose_source(args)
    if args.isolate_vinted:
        if kind != "firefox":
            raise SystemExit("--isolate-vinted requires a Firefox/Zen cookie database.")
        if zen_is_running():
            raise SystemExit(
                "Close Zen completely before continuing; its Vinted cookies cannot be safely removed while it is running. "
                "The existing API session was left untouched."
            )
    cookies, warnings = cookies_from_firefox(source) if kind == "firefox" else cookies_from_storage_state(source)
    if not cookies:
        raise SystemExit(f"No Vinted cookies found in {source}")
    names = {c["name"] for c in cookies}
    if "access_token_web" not in names and "refresh_token_web" not in names:
        warnings.append("No access_token_web/refresh_token_web cookie found; the browser may be signed out.")

    target = Path(args.session_file).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    source_label = args.source or kind
    payload = {
        "domain": args.domain,
        "cookies": cookies,
        "updated_at": datetime.now(UTC).isoformat(),
        "source": source_label,
    }
    for warning in warnings:
        print(f"Warning: {warning}")
    from vintired_api.config import load_settings
    from vintired_api.session_import import verify_and_store
    from vintired_api.session_lock import session_lock

    base = load_settings()
    if args.no_verify:
        from vintired_api import secure_store

        with session_lock(target):
            secure_store.write_json(target, payload, protect=True)
        print(f"Imported {len(cookies)} Vinted cookies into {target} without verification.")
        if args.isolate_vinted:
            removed = remove_vinted_cookies(source)
            print(f"Removed {removed} Vinted cookies from the closed Zen profile; Google/Gmail cookies were not touched.")
        return
    try:
        me = verify_and_store(
            cookies,
            target=target,
            domain=args.domain,
            source=source_label,
            base_settings=base,
        )
    except Exception as exc:
        print(f"Verification failed: {type(exc).__name__}: {exc}")
        print("The existing session file was left untouched.")
        raise SystemExit(1)
    print(f"Verified session: {me.get('login')} (id {me.get('id')})")
    print(f"Imported {len(cookies)} Vinted cookies from {source} into {target}")
    if args.isolate_vinted:
        try:
            removed = remove_vinted_cookies(source)
        except Exception as exc:
            print(f"Vinted connected, but Zen cookie cleanup failed: {type(exc).__name__}: {exc}")
            print("Close Zen completely and retry Connect Vinted; the API session is installed.")
            raise SystemExit(1)
        print(f"Removed {removed} Vinted cookies from the closed Zen profile; Google/Gmail cookies were not touched.")


if __name__ == "__main__":
    main()
