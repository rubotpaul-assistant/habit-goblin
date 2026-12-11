"""Owner-bound token authentication tests."""

from datetime import UTC, datetime, timedelta

import pytest

from habit_goblin.auth import InvalidOwnerTokenError, OwnerTokenCodec

NOW = datetime(2026, 12, 9, 20, tzinfo=UTC)


def _codec() -> OwnerTokenCodec:
    return OwnerTokenCodec(secret=b"test-only-owner-token-key", now=lambda: NOW)


def test_owner_token_round_trip() -> None:
    codec = _codec()
    assert (
        codec.verify(codec.issue(owner_id="adepthood:user:42")) == "adepthood:user:42"
    )


@pytest.mark.parametrize("token", ["garbage", "e30.invalid", "..."])
def test_invalid_owner_token_is_rejected(token: str) -> None:
    with pytest.raises(InvalidOwnerTokenError):
        _codec().verify(token)


def test_expired_owner_token_is_rejected() -> None:
    codec = _codec()
    token = codec.issue(owner_id="owner-a", expires_at=NOW - timedelta(seconds=1))
    with pytest.raises(InvalidOwnerTokenError):
        codec.verify(token)


@pytest.mark.parametrize(
    ("issuer", "audience"),
    [
        ("another-service", "habit-goblin"),
        ("habit-goblin", "another-audience"),
    ],
)
def test_owner_token_rejects_wrong_issuer_or_audience(
    issuer: str,
    audience: str,
) -> None:
    verifier = _codec()
    issuer_codec = OwnerTokenCodec(
        secret=b"test-only-owner-token-key",
        issuer=issuer,
        audience=audience,
        now=lambda: NOW,
    )

    with pytest.raises(InvalidOwnerTokenError):
        verifier.verify(issuer_codec.issue(owner_id="owner-a"))


def test_token_configuration_rejects_weak_inputs() -> None:
    with pytest.raises(ValueError):
        OwnerTokenCodec(secret=b"short")
    with pytest.raises(ValueError):
        _codec().issue(owner_id=" ")
