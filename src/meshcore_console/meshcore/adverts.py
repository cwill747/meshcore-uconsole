"""Session-only advert choices, independent of the radio's flood defaults."""

from __future__ import annotations

from dataclasses import dataclass

from .region import normalize_region_scope


@dataclass(frozen=True)
class AdvertOptions:
    """Explicit choices captured when the user sends or starts a schedule.

    None for region here means *explicitly* unscoped. Callers that don't pass
    options at all (e.g. the CLI) keep the dispatcher's defaults.
    """

    path_bytes: int
    region: str | None
    include_position: bool = False

    def __post_init__(self) -> None:
        if self.path_bytes not in (1, 2, 3):
            raise ValueError("Choose 1, 2 or 3 bytes per hop")
        if self.region is not None:
            region = normalize_region_scope(self.region)
            if not region:
                raise ValueError("Enter a region name")
            object.__setattr__(self, "region", region)


@dataclass
class AdvertSchedule:
    """Monotonic seconds. A late tick consumes missed slots without a burst."""

    interval: int
    next_due: float
    end: float

    def take_due(self, now: float) -> bool:
        if not self.next_due <= now < self.end:
            return False
        self.next_due += (1 + int((now - self.next_due) // self.interval)) * self.interval
        return True
