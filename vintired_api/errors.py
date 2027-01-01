"""Errors surfaced by the Vinted adapter and the HTTP layer."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class VintiredProblem(Exception):
    code: str
    message: str
    status_code: int = 502
    retryable: bool = False
    issues: list[dict[str, Any]] = field(default_factory=list)
    current_revision: int | None = None
    # None means "use the job layer's default classification". A handler that
    # knows no marketplace listing was created can set this to False even when
    # the underlying transport error looks like a 5xx.
    outcome_uncertain: bool | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        super().__init__(self.message)

    def to_dict(self, request_id: str) -> dict[str, Any]:
        out: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "requestId": request_id,
            "retryable": self.retryable,
        }
        if self.issues:
            out["issues"] = self.issues
        if self.current_revision is not None:
            out["currentRevision"] = self.current_revision
        return out


class SessionMissing(VintiredProblem):
    def __init__(self) -> None:
        super().__init__(
            code="session_missing",
            message="No Vinted session is connected. Import a browser session before syncing.",
            status_code=401,
        )


class SessionExpired(VintiredProblem):
    def __init__(self, message: str = "The Vinted session has expired. Re-import a fresh browser session.") -> None:
        super().__init__(code="session_expired", message=message, status_code=401)


class AntiBotBlocked(VintiredProblem):
    def __init__(self, message: str = "Vinted's anti-bot layer rejected the request (403 HTML). Refresh the browser session and its anti-bot cookies.") -> None:
        super().__init__(code="anti_bot_blocked", message=message, status_code=503, retryable=True)


class VintedAPIError(VintiredProblem):
    def __init__(
        self,
        message: str,
        *,
        status_code: int = 502,
        api_code: Any = None,
        retryable: bool = False,
        issues: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(
            code="vinted_api_error",
            message=message,
            status_code=status_code,
            retryable=retryable,
            issues=issues or [],
        )
        self.api_code = api_code


class WriteOutcomeUnknown(VintiredProblem):
    def __init__(self, message: str) -> None:
        super().__init__(
            code="write_outcome_unknown",
            message=message,
            status_code=503,
            retryable=False,
            outcome_uncertain=True,
        )


class NotFound(VintiredProblem):
    def __init__(self, what: str) -> None:
        super().__init__(code="not_found", message=f"{what} was not found.", status_code=404)


class Conflict(VintiredProblem):
    def __init__(self, code: str, message: str, current_revision: int | None = None) -> None:
        super().__init__(code=code, message=message, status_code=409, current_revision=current_revision)


class Unsupported(VintiredProblem):
    def __init__(self, message: str, code: str = "unsupported") -> None:
        super().__init__(code=code, message=message, status_code=501)
