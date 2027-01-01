from __future__ import annotations

import uvicorn

from .config import settings


def main() -> None:
    print(f"Vintired API: http://{settings.host}:{settings.port}/v1")
    print(f"API token file: {settings.token_file}")
    if not settings.session_file.exists():
        print("Vinted session: not connected")
        print("Run: python scripts/import_session.py")
    else:
        print(f"Vinted session: {settings.session_file}")
    uvicorn.run(
        "vintired_api.main:app",
        host=settings.host,
        port=settings.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
