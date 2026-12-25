"""Domain exceptions. Mapped to HTTP responses in app/main.py."""

from typing import Any


class AppError(Exception):
    """Base class. Subclasses set status_code + code; details are jsonable."""
    status_code: int = 500
    code: str = "internal_error"

    def __init__(
        self,
        message: str = "",
        *,
        details: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message or self.code)
        self.message = message or self.code
        self.details = details or {}
        # Extra response headers (e.g. `Retry-After` on a 429). Optional, so
        # every existing `raise X("...")` is unchanged.
        self.headers = headers or {}


class NotFound(AppError):
    status_code = 404
    code = "not_found"


class Conflict(AppError):
    status_code = 409
    code = "conflict"


class Unauthorized(AppError):
    status_code = 401
    code = "unauthorized"


class Forbidden(AppError):
    status_code = 403
    code = "forbidden"


class SignupClosed(Forbidden):
    """Self-service signup is off for this product (invite-only early access).

    A distinct `code` rather than a bare 403 so a client can tell "we are not
    taking open signups" apart from "you may not do that" and show a
    request-access flow instead of an error.
    """
    code = "signup_closed"


class ValidationFailed(AppError):
    status_code = 422
    code = "validation_failed"


class RateLimited(AppError):
    status_code = 429
    code = "rate_limited"


class ServiceUnavailable(AppError):
    status_code = 503
    code = "service_unavailable"


class PaymentRequired(AppError):
    status_code = 402
    code = "payment_required"


class InsufficientCredits(PaymentRequired):
    code = "insufficient_credits"
