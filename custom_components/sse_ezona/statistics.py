"""Write the profile archive into Home Assistant's long-term statistics.

External statistics carry their own timestamps, so the Energy panel shows the
consumption in the hours it happened, despite eZóna's delay of a day or more.
The recorder upserts by statistic and hour, so rewriting hours is safe.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .profile import first_hour, hourly_costs, hourly_sums

CURRENCY = "EUR"

# Far enough back to find any earlier row of the same statistic.
_EPOCH = datetime(2000, 1, 1, tzinfo=UTC)


def statistic_id(eic: str, kind: str = "consumption") -> str:
    """Return the ID of a delivery point's ``consumption`` or ``cost`` statistic."""
    return f"{DOMAIN}:{re.sub(r'[^a-z0-9_]', '_', eic.lower())}_{kind}"


def _sum_before(hass: HomeAssistant, stat_id: str, start: datetime) -> float:
    """Return the ``sum`` of the last row before ``start``, 0 without one."""
    rows = statistics_during_period(
        hass, _EPOCH, start, {stat_id}, "hour", None, {"sum"}
    ).get(stat_id)
    if not rows:
        return 0.0
    return float(rows[-1].get("sum") or 0.0)


async def _base(
    hass: HomeAssistant, state: dict[str, Any], key: str, stat_id: str, first: datetime
) -> float:
    """Return the total before the archive's first hour, stored under ``key``.

    Read from the recorder whenever the first hour changes, so a series that
    already has rows (an earlier install, or another integration using the
    same ID) continues instead of dropping back to zero.
    """
    hour_key = f"{key}_hour"
    if state.get(hour_key) != int(first.timestamp()):
        state[key] = await get_instance(hass).async_add_executor_job(
            _sum_before, hass, stat_id, first
        )
        state[hour_key] = int(first.timestamp())
    return state.get(key, 0.0)


def _write(
    hass: HomeAssistant,
    stat_id: str,
    name: str,
    unit: str,
    unit_class: str | None,
    rows: list[tuple[datetime, float]],
) -> int:
    metadata = StatisticMetaData(
        has_sum=True,
        mean_type=StatisticMeanType.NONE,
        name=name,
        source=DOMAIN,
        statistic_id=stat_id,
        unit_class=unit_class,
        unit_of_measurement=unit,
    )
    async_add_external_statistics(
        hass,
        metadata,
        [StatisticData(start=start, state=total, sum=total) for start, total in rows],
    )
    return len(rows)


async def async_import(
    hass: HomeAssistant,
    stat_id: str,
    name: str,
    state: dict[str, Any],
    write_from: str,
) -> int:
    """Write the archive's hours from the day ``write_from`` on, in kWh.

    ``state`` is the stored state of the point: ``days`` (the archive) and
    ``base``/``base_hour``, the total before the archive's first hour.
    Return the number of rows written.
    """
    days = state.get("days") or {}
    first = first_hour(days)
    if first is None:
        return 0
    base = await _base(hass, state, "base", stat_id, first)
    rows = hourly_sums(days, base, write_from)
    if not rows:
        return 0
    return _write(hass, stat_id, name, UnitOfEnergy.KILO_WATT_HOUR, "energy", rows)


async def async_import_cost(
    hass: HomeAssistant,
    stat_id: str,
    name: str,
    state: dict[str, Any],
    write_from: str,
    price: Callable[[datetime, date], float | None],
) -> int:
    """Write the cost of the archive's hours from ``write_from`` on, in EUR.

    ``price`` gives the €/kWh of an hour; the base is kept as
    ``cost_base``/``cost_base_hour``. Nothing is written if an hour has no
    price. Return the number of rows written.
    """
    days = state.get("days") or {}
    first = first_hour(days)
    if first is None:
        return 0
    base = await _base(hass, state, "cost_base", stat_id, first)
    rows = hourly_costs(days, base, write_from, price)
    if not rows:
        return 0
    return _write(hass, stat_id, name, CURRENCY, None, rows)


async def async_price_points(
    hass: HomeAssistant, entity_id: str
) -> list[tuple[datetime, float]]:
    """Return the hourly means of a price sensor from long-term statistics."""

    def _means() -> dict[str, list[Any]]:
        return statistics_during_period(
            hass, _EPOCH, None, {entity_id}, "hour", None, {"mean"}
        )

    rows = (await get_instance(hass).async_add_executor_job(_means)).get(entity_id, [])
    points = []
    for row in rows:
        if row.get("mean") is None:
            continue
        start = row["start"]
        if isinstance(start, int | float):
            start = datetime.fromtimestamp(start, UTC)
        points.append((start, float(row["mean"])))
    return points
