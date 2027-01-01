"""Local runtime settings for the Vintired service."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from . import secure_store


ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Settings:
    root: Path
    data_dir: Path
    media_dir: Path
    session_file: Path
    db_path: Path
    token_file: Path
    workspace_id: str
    host: str
    port: int
    domain: str
    api_token: str
    allow_origins: tuple[str, ...]
    rate_pace: float
    auto_sync_seconds: int
    auto_refresh: bool
    account_verify_seconds: int

    @property
    def locale(self) -> str:
        locales = {
            "it": "it-IT", "fr": "fr-FR", "es": "es-ES", "de": "de-DE", "pt": "pt-PT",
            "nl": "nl-NL", "be": "fr-BE", "co.uk": "en-GB", "com": "en-US", "pl": "pl-PL",
            "lt": "lt-LT", "cz": "cs-CZ", "at": "de-AT",
        }
        return locales.get(self.domain, "it-IT")


def _load_or_create_token(path: Path) -> str:
    env = os.environ.get("VINTIRED_API_TOKEN", "").strip()
    if env:
        return env
    if path.exists():
        try:
            value = (secure_store.read_text(path) or "").strip()
        except secure_store.StorageError as exc:
            raise RuntimeError(
                "The local Vintired API token could not be decrypted for this Windows user. "
                "Restore the token file or remove it to create a new desktop token."
            ) from exc
        if value:
            if not secure_store.is_protected(path):
                secure_store.write_text(path, value, protect=True)
            return value
    import secrets

    path.parent.mkdir(parents=True, exist_ok=True)
    value = secrets.token_urlsafe(32)
    secure_store.write_text(path, value, protect=True)
    return value


def load_settings() -> Settings:
    data_dir = Path(os.environ.get("VINTIRED_DATA_DIR", ROOT / "data")).expanduser()
    media_dir = Path(os.environ.get("VINTIRED_MEDIA_DIR", data_dir / "media")).expanduser()
    session_file = Path(
        os.environ.get("VINTED_SESSION_FILE", ROOT / ".secrets" / "vinted-session.json")
    ).expanduser()
    token_file = Path(
        os.environ.get("VINTIRED_API_TOKEN_FILE", ROOT / ".secrets" / "api-token.txt")
    ).expanduser()
    data_dir.mkdir(parents=True, exist_ok=True)
    media_dir.mkdir(parents=True, exist_ok=True)
    origins = os.environ.get(
        "VINTIRED_ALLOW_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173,http://localhost:8787,http://127.0.0.1:8787,null",
    )
    return Settings(
        root=ROOT,
        data_dir=data_dir,
        media_dir=media_dir,
        session_file=session_file,
        db_path=Path(os.environ.get("VINTIRED_DB", data_dir / "vintired.sqlite3")).expanduser(),
        token_file=token_file,
        workspace_id=os.environ.get("VINTIRED_WORKSPACE_ID", "ws_local"),
        host=os.environ.get("VINTIRED_HOST", "127.0.0.1"),
        port=int(os.environ.get("VINTIRED_PORT", "8787")),
        domain=os.environ.get("VINTED_DOMAIN", "it"),
        api_token=_load_or_create_token(token_file),
        allow_origins=tuple(x.strip() for x in origins.split(",") if x.strip()),
        rate_pace=float(os.environ.get("VINTED_RATE_PACE", "0.6")),
        auto_sync_seconds=int(os.environ.get("VINTIRED_AUTO_SYNC_SECONDS", "0")),
        auto_refresh=os.environ.get("VINTED_AUTO_REFRESH", "1").strip().lower() not in ("0", "false", "no", "off"),
        account_verify_seconds=int(os.environ.get("VINTIRED_ACCOUNT_VERIFY_SECONDS", "60")),
    )


settings = load_settings()
