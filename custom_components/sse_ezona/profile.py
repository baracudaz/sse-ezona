"""15-minute profile data from eZóna, turned into hourly energy.

``delivery-point/v1/{id}/consumption/profile-measurement`` answers::

    {"electricity": {
        "preConsumption": [{"date": "2026-12-01", "losses": false, "data": [
            {"value": 0.14, "unit": "kW", "periodFrom": "00:00",
             "periodTo": "00:14", "quality": "136"}, ...]}],
        "consumption": [...]}}

``preConsumption`` is the preliminary series, ``consumption`` the final one.
Each value is the average power over the quarter hour, so its energy is
``value / 4`` kWh. Times are Slovak wall-clock times without an offset.

Days are kept as hourly kWh keyed by the UTC start of the hour, so the
archive doesn't depend on the local time of any later day. Nothing here
imports Home Assistant.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from .const import PROFILE_TZ

QUARTERS_PER_DAY = 96
QUARTER = timedelta(minutes=15)
HOUR = timedelta(hours=1)
KWH_DECIMALS = 6

# The series of a response and whether it is final.
SERIES = (("preConsumption", False), ("consumption", True))


def day_bounds(day: date) -> tuple[datetime, datetime]:
    """Return the UTC start and end of a local day."""
    start = datetime.combine(day, time(), PROFILE_TZ)
    end = datetime.combine(day + timedelta(days=1), time(), PROFILE_TZ)
    return start.astimezone(UTC), end.astimezone(UTC)


def _slot_start(day: date, label: Any, occurrence: int) -> datetime | None:
    """Return the UTC start of a quarter hour labelled with local ``HH:MM``.

    On the autumn DST day the portal presumably repeats the labels of the
    doubled hour; the second one (``occurrence`` 1) is the later hour. A label
    in the spring gap maps onto the next hour, so its energy isn't lost.
    Neither has been seen yet: unverified until the 2027 DST changes.
    """
    try:
        hours, minutes = (int(part) for part in str(label).split(":"))
        local = datetime.combine(day, time(hours, minutes), PROFILE_TZ).replace(
            fold=occurrence
        )
    except ValueError:
        return None
    if minutes % 15:
        return None
    return local.astimezone(UTC)


def parse_day(raw: Any) -> tuple[date, dict[datetime, float]] | None:
    """Return a day's date and its kWh per UTC hour, or ``None`` if unusable.

    Only complete days are returned: the number of quarter hours must match
    the length of the local day, or be 96 on a DST day (in case the portal
    ignores DST). A partial day would otherwise be stored as final.
    """
    if not isinstance(raw, dict):
        return None
    try:
        day = date.fromisoformat(str(raw.get("date")))
    except ValueError:
        return None
    slots = raw.get("data")
    if not isinstance(slots, list):
        return None
    start, end = day_bounds(day)
    expected = int((end - start) / QUARTER)
    if len(slots) not in (expected, QUARTERS_PER_DAY):
        return None

    hours: dict[datetime, float] = defaultdict(float)
    seen: Counter[str] = Counter()
    for slot in slots:
        if not isinstance(slot, dict) or slot.get("unit") != "kW":
            return None
        value = slot.get("value")
        if (
            isinstance(value, bool)
            or not isinstance(value, int | float)
            or not math.isfinite(value)
            or value < 0
        ):
            return None
        label = str(slot.get("periodFrom"))
        occurrence = seen[label]
        seen[label] += 1
        if occurrence > 1:
            return None
        slot_start = _slot_start(day, label, occurrence)
        if slot_start is None or not start <= slot_start < end:
            return None
        hour = slot_start.replace(minute=0)
        hours[hour] += value / 4
    return day, {hour: round(kwh, KWH_DECIMALS) for hour, kwh in sorted(hours.items())}


def parse_profile(data: Any) -> dict[str, dict[str, Any]]:
    """Return the usable days of a response in the archive's format.

    ``{"2026-12-01": {"final": False, "hours": [[epoch, kwh], ...]}}``. A
    final day wins over a preliminary one of the same date.
    """
    electricity = data.get("electricity") if isinstance(data, dict) else None
    if not isinstance(electricity, dict):
        return {}
    days: dict[str, dict[str, Any]] = {}
    for key, final in SERIES:
        for raw in electricity.get(key) or []:
            parsed = parse_day(raw)
            if parsed is None:
                continue
            day, hours = parsed
            days[day.isoformat()] = {
                "final": final,
                "hours": [[int(hour.timestamp()), kwh] for hour, kwh in hours.items()],
            }
    return days


def merge_days(
    archive: dict[str, dict[str, Any]], received: dict[str, dict[str, Any]]
) -> tuple[dict[str, dict[str, Any]], str | None]:
    """Merge received days into the archive.

    Return the new archive and the earliest changed date, ``None`` if nothing
    changed. A preliminary day never replaces a final one.
    """
    merged = dict(archive)
    changed: list[str] = []
    for key, day in received.items():
        old = merged.get(key)
        if old is not None and old.get("final") and not day["final"]:
            continue
        if old != day:
            merged[key] = day
            changed.append(key)
    return dict(sorted(merged.items())), min(changed) if changed else None


def first_hour(archive: dict[str, dict[str, Any]]) -> datetime | None:
    """Return the UTC start of the archive's first hour."""
    for day in archive.values():
        if day["hours"]:
            return datetime.fromtimestamp(day["hours"][0][0], UTC)
    return None


def hourly_sums(
    archive: dict[str, dict[str, Any]], base: float, write_from: str
) -> list[tuple[datetime, float]]:
    """Return ``(hour start, running total)`` for the days from ``write_from``.

    The total runs from ``base`` over the whole archive, so rewriting a later
    stretch keeps it continuous with the hours before. Missing days add
    nothing and get no rows; once they arrive, they are written from there on.
    """
    total = base
    rows: list[tuple[datetime, float]] = []
    for key, day in archive.items():
        for epoch, kwh in day["hours"]:
            total += kwh
            if key >= write_from:
                rows.append(
                    (datetime.fromtimestamp(epoch, UTC), round(total, KWH_DECIMALS))
                )
    return rows


class PriceHistory:
    """A price per kWh over time, as ``ssd_ims`` keeps it.

    ``at`` returns the value of the latest hour starting at or before the
    given time, so a change applies from its hour on and never back. Times
    before the first known hour use the first value; without any history,
    ``current`` applies to every hour.
    """

    def __init__(
        self, current: float, points: list[tuple[datetime, float]] | None = None
    ) -> None:
        """Store the current price and the ``(hour start, price)`` history."""
        self.current = current
        ordered = sorted(points or [])
        self._starts = [start for start, _ in ordered]
        self._values = [value for _, value in ordered]

    def at(self, when: datetime) -> float:
        """Return the price valid at ``when``."""
        if not self._values:
            return self.current
        index = bisect_right(self._starts, when) - 1
        return self._values[max(index, 0)]


def vt_share_at(
    periods: list[tuple[date, date, float | None]], day: date
) -> float | None:
    """Return the VT share of the settlement period a day falls in.

    ``periods`` are ``(from, to, share)`` sorted by date; ``share`` is the VT
    part of the billed consumption, ``None`` for a period without any. A day
    after the last period, typically the current one, uses the last period's
    share; one before the first uses the first. A period without a share falls
    back to the nearest earlier one with a share, then to any.
    """
    if not periods:
        return None
    index = len(periods) - 1
    for i, (_, period_to, _) in enumerate(periods):
        if day <= period_to:
            index = i
            break
    for i in range(index, -1, -1):
        if periods[i][2] is not None:
            return periods[i][2]
    return next((share for *_, share in periods if share is not None), None)


def hourly_costs(
    archive: dict[str, dict[str, Any]],
    base: float,
    write_from: str,
    price: Callable[[datetime, date], float | None],
) -> list[tuple[datetime, float]] | None:
    """Return ``(hour start, running cost)`` for the days from ``write_from``.

    Like ``hourly_sums``, with each hour's kWh times ``price(hour, day)``.
    Return ``None`` if any hour has no price, so no partial costs are written.
    """
    total = base
    rows: list[tuple[datetime, float]] = []
    for key, day in archive.items():
        local_day = date.fromisoformat(key)
        for epoch, kwh in day["hours"]:
            start = datetime.fromtimestamp(epoch, UTC)
            value = price(start, local_day)
            if value is None:
                return None
            total += kwh * value
            if key >= write_from:
                rows.append((start, round(total, KWH_DECIMALS)))
    return rows


def parse_vt_hours(text: str) -> frozenset[int]:
    """Return the local hours (0–23) in comma-separated ``HH:MM-HH:MM`` ranges.

    Ranges are on whole hours, as the archive is hourly; ``24:00`` may end
    one, and a range may run over midnight (``22:00-06:00``). Raise
    ``ValueError`` for anything else. Empty text gives no hours.
    """
    hours: set[int] = set()
    for part in text.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        start_text, end_text = (piece.strip() for piece in part.split("-"))
        start, end = _whole_hour(start_text), _whole_hour(end_text)
        if start == end or start == 24:
            raise ValueError(part)
        hour = start
        while True:
            hours.add(hour)
            hour = (hour + 1) % 24
            if hour == end % 24:
                break
    return frozenset(hours)


def _whole_hour(text: str) -> int:
    hours, minutes = text.split(":")
    if not (hours.isdigit() and minutes == "00") or not 0 <= int(hours) <= 24:
        raise ValueError(text)
    return int(hours)
