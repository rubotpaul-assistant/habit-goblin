"""Strict IANA timezone validation shared by scheduling services."""

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from habit_goblin.errors import ErrorCode, ValidationError

_HOST_DEPENDENT_TIMEZONES = frozenset({"localtime", "posixrules"})


def validated_zone(name: str) -> ZoneInfo:
    """Return a portable IANA zone and reject host-dependent aliases."""
    if (
        name in _HOST_DEPENDENT_TIMEZONES
        or name.startswith(("posix/", "right/"))
        or name not in available_timezones()
    ):
        raise ValidationError(ErrorCode.TIMEZONE_INVALID)
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError) as error:
        raise ValidationError(ErrorCode.TIMEZONE_INVALID) from error
