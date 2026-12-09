"""Short-lived owner-bound tokens for HTTP and MCP adapters."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, NoReturn

if TYPE_CHECKING:
    from collections.abc import Callable

_KEY_TOO_SHORT = "owner token signing key must contain at least 16 bytes"
_OWNER_REQUIRED = "owner_id is required"


class InvalidOwnerTokenError(ValueError):
    """A bearer token is malformed, expired, or has an invalid signature."""


def _reject_token() -> NoReturn:
    raise InvalidOwnerTokenError


class OwnerTokenCodec:
    """Issue and verify compact HMAC tokens carrying one opaque owner ID."""

    def __init__(
        self,
        *,
        secret: bytes,
        now: Callable[[], datetime] | None = None,
        lifetime: timedelta = timedelta(minutes=10),
    ) -> None:
        if len(secret) < 16:
            raise ValueError(_KEY_TOO_SHORT)
        self._secret = secret
        self._now = now or (lambda: datetime.now(UTC))
        self._lifetime = lifetime

    def issue(self, *, owner_id: str, expires_at: datetime | None = None) -> str:
        """Issue a signed token for exactly one owner."""
        if not owner_id.strip():
            raise ValueError(_OWNER_REQUIRED)
        expiry = expires_at or self._now() + self._lifetime
        payload = json.dumps(
            {"exp": int(expiry.timestamp()), "sub": owner_id},
            separators=(",", ":"),
            sort_keys=True,
        ).encode()
        encoded = self._encode(payload)
        signature = hmac.new(self._secret, encoded.encode(), hashlib.sha256).digest()
        return f"{encoded}.{self._encode(signature)}"

    def verify(self, token: str) -> str:
        """Return the authenticated owner or reject the token."""
        try:
            encoded, encoded_signature = token.split(".", maxsplit=1)
            signature = self._decode(encoded_signature)
            expected = hmac.new(self._secret, encoded.encode(), hashlib.sha256).digest()
            if not hmac.compare_digest(signature, expected):
                _reject_token()
            payload = json.loads(self._decode(encoded))
            owner_id = payload["sub"]
            expires_at = int(payload["exp"])
            if not isinstance(owner_id, str) or not owner_id:
                _reject_token()
            if expires_at <= int(self._now().timestamp()):
                _reject_token()
        except InvalidOwnerTokenError:
            raise
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise InvalidOwnerTokenError from error
        return owner_id

    @staticmethod
    def _encode(value: bytes) -> str:
        return base64.urlsafe_b64encode(value).rstrip(b"=").decode()

    @staticmethod
    def _decode(value: str) -> bytes:
        padding = "=" * (-len(value) % 4)
        return base64.b64decode(value + padding, altchars=b"-_", validate=True)
