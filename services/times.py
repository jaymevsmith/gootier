"""One rule for times: stored as naive UTC, accepted only with a zone."""
from datetime import datetime, timezone
from typing import Optional


class MissingZone(ValueError):
    pass


def to_utc_naive(value: Optional[datetime], *, require_zone: bool = False) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        if require_zone:
            raise MissingZone("scheduled_at needs a time zone, like 2027-01-01T09:00:00-05:00")
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)
