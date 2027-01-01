"""Private JSON/text storage for Vinted session state.

On Windows the payload is protected with the current user's DPAPI key. The
wrapped file is still local JSON, but it cannot be decrypted by another Windows
user or by simply reading the file. Older plaintext files remain readable so the
service can migrate them without losing a valid session.
"""

from __future__ import annotations

import base64
import ctypes
import json
import os
import secrets
import sys
import tempfile
from pathlib import Path
from typing import Any

ENVELOPE_FORMAT = "vintired-protected-v1"
ENTROPY = b"Vintired/VintedSession/v1"
WINDOWS = sys.platform == "win32"


class StorageError(RuntimeError):
    """A protected value could not be read or written."""


if WINDOWS:
    from ctypes import wintypes

    class _DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    _crypt32.CryptProtectData.restype = wintypes.BOOL
    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    _kernel32.LocalFree.restype = wintypes.HLOCAL
    _CRYPTPROTECT_UI_FORBIDDEN = 0x1


def _blob(data: bytes) -> tuple["_DataBlob", Any]:
    buffer = ctypes.create_string_buffer(data, max(1, len(data)))
    return _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), buffer


def _protect_bytes(data: bytes) -> bytes:
    if not WINDOWS:
        raise StorageError("Windows DPAPI is not available on this platform.")
    source, source_keepalive = _blob(data)
    entropy, entropy_keepalive = _blob(ENTROPY)
    result = _DataBlob()
    ok = _crypt32.CryptProtectData(
        ctypes.byref(source),
        "Vintired Vinted session",
        ctypes.byref(entropy),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(result),
    )
    if not ok:
        raise StorageError(f"Windows DPAPI encryption failed ({ctypes.get_last_error()}).")
    try:
        return ctypes.string_at(result.pbData, result.cbData)
    finally:
        _kernel32.LocalFree(ctypes.cast(result.pbData, wintypes.HLOCAL))


def _unprotect_bytes(data: bytes) -> bytes:
    if not WINDOWS:
        raise StorageError("Windows DPAPI is not available on this platform.")
    source, source_keepalive = _blob(data)
    entropy, entropy_keepalive = _blob(ENTROPY)
    result = _DataBlob()
    description = wintypes.LPWSTR()
    ok = _crypt32.CryptUnprotectData(
        ctypes.byref(source),
        ctypes.byref(description),
        ctypes.byref(entropy),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(result),
    )
    if not ok:
        raise StorageError(
            "The stored Vinted session could not be decrypted for this Windows user. "
            "Reconnect Vinted to replace it."
        )
    try:
        return ctypes.string_at(result.pbData, result.cbData)
    finally:
        if description:
            _kernel32.LocalFree(ctypes.cast(description, wintypes.HLOCAL))
        _kernel32.LocalFree(ctypes.cast(result.pbData, wintypes.HLOCAL))


def _decode_envelope(raw: bytes) -> tuple[bool, bytes]:
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False, raw
    if not isinstance(parsed, dict) or parsed.get("format") != ENVELOPE_FORMAT:
        return False, raw
    if parsed.get("protection") != "windows-dpapi":
        raise StorageError("Unsupported session protection format.")
    encoded = parsed.get("data")
    if not isinstance(encoded, str):
        raise StorageError("The stored session envelope is invalid.")
    try:
        return True, _unprotect_bytes(base64.b64decode(encoded, validate=True))
    except (ValueError, StorageError) as exc:
        raise StorageError("The stored session envelope could not be decoded.") from exc


def _read_bytes(path: Path) -> tuple[bool, bytes] | None:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StorageError(f"Could not read the stored Vinted session: {exc}") from exc
    return _decode_envelope(raw)


def read_text(path: Path) -> str | None:
    """Read plaintext or DPAPI-wrapped text. Missing files return None."""
    result = _read_bytes(path)
    if result is None:
        return None
    envelope, payload = result
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise StorageError("The stored session is not valid UTF-8.") from exc


def read_json(path: Path) -> Any | None:
    text = read_text(path)
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError as exc:
        raise StorageError("The stored Vinted session is not valid JSON.") from exc


def is_protected(path: Path) -> bool:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return False
    return isinstance(parsed, dict) and parsed.get("format") == ENVELOPE_FORMAT


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if not WINDOWS:
            os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        if WINDOWS:
            # Best-effort hidden marker for session files is intentionally omitted;
            # DPAPI is the security boundary.
            pass
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def write_text(path: Path, text: str, *, protect: bool = True) -> None:
    raw = text.encode("utf-8")
    if protect and WINDOWS:
        protected = json.dumps({
            "format": ENVELOPE_FORMAT,
            "protection": "windows-dpapi",
            "data": base64.b64encode(_protect_bytes(raw)).decode("ascii"),
        }, ensure_ascii=False, indent=2).encode("utf-8")
        _atomic_write(path, protected)
    else:
        _atomic_write(path, raw)


def write_json(path: Path, value: Any, *, protect: bool = True) -> None:
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2), protect=protect)
