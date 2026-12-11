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
_ISSUER_REQUIRED = "owner token issuer is required"
_AUDIENCE_REQUIRED = "owner token audience is required"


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
        issuer: str = "habit-goblin",
        audience: str = "habit-goblin",
        now: Callable[[], datetime] | None = None,
        lifetime: timedelta = timedelta(minutes=10),
    ) -> None:
        if len(secret) < 16:
            raise ValueError(_KEY_TOO_SHORT)
        if not issuer.strip():
            raise ValueError(_ISSUER_REQUIRED)
        if not audience.strip():
            raise ValueError(_AUDIENCE_REQUIRED)
        self._secret = secret
        self._issuer = issuer
        self._audience = audience
        self._now = now or (lambda: datetime.now(UTC))
        self._lifetime = lifetime

    def issue(self, *, owner_id: str, expires_at: datetime | None = None) -> str:
        """Issue a signed token for exactly one owner."""
        if not owner_id or owner_id != owner_id.strip():
            raise ValueError(_OWNER_REQUIRED)
        expiry = expires_at or self._now() + self._lifetime
        payload = json.dumps(
            {
                "aud": self._audience,
                "exp": int(expiry.timestamp()),
                "iss": self._issuer,
                "sub": owner_id,
            },
            separators=(",", ":"),
            sort_keys=True,
        ).encode()
        encoded = self._encode(payload)
        signature = hmac.new(self._secret, encoded.encode(), hashlib.sha256).digest()
        return f"{encoded}.{self._encode(signature)}"

    def verify(self, token: str) -> str:
        """Return the authenticated owner or reject the token."""
        encoded, signature = self._parse_token(token)
        self._verify_signature(encoded=encoded, signature=signature)
        return self._validate_claims(self._parse_payload(encoded))

    def _verify_signature(self, *, encoded: str, signature: bytes) -> None:
        expected = hmac.new(self._secret, encoded.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(signature, expected):
            _reject_token()

    def _validate_claims(self, payload: object) -> str:
        owner_id, expires_at, issuer, audience = self._required_claims(payload)
        verified_owner = self._validate_identity_claims(
            owner_id=owner_id,
            issuer=issuer,
            audience=audience,
        )
        self._validate_expiration(expires_at)
        return verified_owner

    @staticmethod
    def _required_claims(payload: object) -> tuple[object, object, object, object]:
        if not isinstance(payload, dict):
            _reject_token()
        try:
            return (
                payload["sub"],
                payload["exp"],
                payload["iss"],
                payload["aud"],
            )
        except (KeyError, TypeError) as error:
            raise InvalidOwnerTokenError from error

    def _validate_identity_claims(
        self,
        *,
        owner_id: object,
        issuer: object,
        audience: object,
    ) -> str:
        if (
            not isinstance(owner_id, str)
            or not owner_id
            or owner_id != owner_id.strip()
        ):
            _reject_token()
        if issuer != self._issuer or audience != self._audience:
            _reject_token()
        return owner_id

    def _validate_expiration(self, expires_at: object) -> None:
        if not isinstance(expires_at, int) or isinstance(expires_at, bool):
            _reject_token()
        if expires_at <= int(self._now().timestamp()):
            _reject_token()

    @classmethod
    def _parse_token(cls, token: str) -> tuple[str, bytes]:
        try:
            encoded, encoded_signature = token.split(".", maxsplit=1)
            signature = cls._decode(encoded_signature)
        except (TypeError, ValueError) as error:
            raise InvalidOwnerTokenError from error
        else:
            return encoded, signature

    @classmethod
    def _parse_payload(cls, encoded: str) -> object:
        try:
            return json.loads(cls._decode(encoded))
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            raise InvalidOwnerTokenError from error

    @staticmethod
    def _encode(value: bytes) -> str:
        return base64.urlsafe_b64encode(value).rstrip(b"=").decode()

    @staticmethod
    def _decode(value: str) -> bytes:
        padding = "=" * (-len(value) % 4)
        return base64.b64decode(value + padding, altchars=b"-_", validate=True)
