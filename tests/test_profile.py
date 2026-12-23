"""Tests for importing 15-minute profile data into long-term statistics.

The final series (``consumption``) has not been seen with data yet; its shape
is assumed to match the preliminary one, as other integrations report.
"""

from datetime import UTC, date, datetime, timedelta
from functools import partial

import pytest
import voluptuous as vol
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_metadata,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.components.recorder.common import async_wait_recording_done

from custom_components.sse_ezona.api import SseEzonaAuthError, SseEzonaConnectionError
from custom_components.sse_ezona.const import (
    CONF_DELIVERY_POINTS,
    CONF_PROFILE_IMPORT,
    CONF_VT_HOURS,
    DOMAIN,
)
from custom_components.sse_ezona.coordinator import (
    DeliveryPoint,
    parse_tariff_mix,
    profile_windows,
    standard_vt_hours,
    statistic_name,
)
from custom_components.sse_ezona.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.sse_ezona.profile import (
    PriceHistory,
    hourly_costs,
    hourly_sums,
    merge_days,
    parse_day,
    parse_profile,
    parse_vt_hours,
    vt_share_at,
)
from custom_components.sse_ezona.statistics import statistic_id

from .common import POINT_SINGLE_RATE, POINT_TWO_RATE, FakeApi, profile_day

STAT_ID = "sse_ezona:24zss0000000001a_consumption"
COST_ID = "sse_ezona:24zss0000000001a_cost"
# VT share of the latest billed period of POINT_TWO_RATE in tests/common.py.
VT_SHARE = 1234 / (1234 + 2500)


def _labels(hours: list[int]) -> list[str]:
    return [f"{hour:02d}:{minute:02d}" for hour in hours for minute in (0, 15, 30, 45)]


def _day(day: str, labels: list[str], kw: float = 4.0, unit: str = "kW") -> dict:
    return {
        "date": day,
        "data": [{"value": kw, "unit": unit, "periodFrom": label} for label in labels],
    }


def test_parse_day_sums_quarters_into_hours() -> None:
    values = [0.4] * 8 + [1.2] * 88
    day, hours = parse_day(profile_day("2026-12-01", values))
    assert day == date(2026, 12, 1)
    assert len(hours) == 24
    # Local midnight in winter is 23:00 UTC the day before.
    first = datetime(2026, 11, 30, 23, tzinfo=UTC)
    assert next(iter(hours)) == first
    assert hours[first] == pytest.approx(0.4)
    assert sum(hours.values()) == pytest.approx(0.4 * 2 + 1.2 * 22)


def test_parse_day_autumn_dst_repeats_the_hour() -> None:
    """The doubled 02:00 hour: the repeated labels are the later hour."""
    labels = _labels([0, 1, 2]) + _labels([2]) + _labels(range(3, 24))
    assert len(labels) == 100
    _, hours = parse_day(_day("2026-10-25", labels))
    assert len(hours) == 25
    assert next(iter(hours)) == datetime(2026, 10, 24, 22, tzinfo=UTC)
    assert list(hours)[-1] == datetime(2026, 10, 25, 22, tzinfo=UTC)
    assert set(hours.values()) == {4.0}


@pytest.mark.parametrize(
    "hours_listed", [[0, 1, *range(3, 24)], list(range(24))], ids=["92", "96"]
)
def test_parse_day_spring_dst(hours_listed: list[int]) -> None:
    """23 hours; quarter hours in the gap, if any, go to the next hour."""
    _, hours = parse_day(_day("2027-03-28", _labels(hours_listed)))
    assert len(hours) == 23
    assert sum(hours.values()) == pytest.approx(len(hours_listed) * 4)


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {"date": "not a date", "data": []},
        _day("2026-12-01", _labels(range(24))[:-1]),  # partial day
        _day("2026-12-01", _labels(range(24)), unit="kWh"),
        _day("2026-12-01", _labels(range(24)), kw=-1.0),
        _day("2026-12-01", _labels(range(23)) + ["00:00"] * 4),  # label thrice
        _day("2026-12-01", _labels(range(23)) + ["23:00", "23:15", "23:30", "x"]),
    ],
)
def test_parse_day_rejects_unusable_days(raw) -> None:
    assert parse_day(raw) is None


def test_parse_profile_prefers_final_days() -> None:
    data = {
        "electricity": {
            "preConsumption": [
                profile_day("2026-11-30", 1.0),
                profile_day("2026-12-01", 1.0),
            ],
            "consumption": [profile_day("2026-11-30", 2.0)],
        }
    }
    days = parse_profile(data)
    assert days["2026-11-30"]["final"] is True
    assert sum(kwh for _, kwh in days["2026-11-30"]["hours"]) == 48
    assert days["2026-12-01"]["final"] is False
    assert parse_profile(None) == {}
    assert parse_profile({"electricity": None}) == {}


def _archived(final: bool, kwh: float, epoch: int = 0) -> dict:
    return {"final": final, "hours": [[epoch, kwh]]}


def test_merge_days() -> None:
    archive = {"2026-11-29": _archived(True, 1.0), "2026-11-30": _archived(False, 1.0)}
    merged, changed = merge_days(
        archive,
        {
            # A preliminary day doesn't replace a final one.
            "2026-11-29": _archived(False, 9.0),
            # A final day replaces a preliminary one.
            "2026-11-30": _archived(True, 2.0),
            "2026-12-01": _archived(False, 3.0),
        },
    )
    assert changed == "2026-11-30"
    assert merged["2026-11-29"] == _archived(True, 1.0)
    assert merged["2026-11-30"] == _archived(True, 2.0)
    assert list(merged) == ["2026-11-29", "2026-11-30", "2026-12-01"]
    assert merge_days(merged, {"2026-12-01": _archived(False, 3.0)}) == (merged, None)


def test_hourly_sums_continue_from_earlier_days() -> None:
    archive = {
        "2026-11-29": {"final": True, "hours": [[0, 1.0], [3600, 2.0]]},
        "2026-11-30": {"final": True, "hours": [[7200, 3.0]]},
    }
    assert hourly_sums(archive, 10.0, "2026-11-30") == [
        (datetime(1970, 1, 1, 2, tzinfo=UTC), 16.0)
    ]
    assert [total for _, total in hourly_sums(archive, 0.0, "2000-01-01")] == [
        1.0,
        3.0,
        6.0,
    ]


def test_profile_windows() -> None:
    today = date(2026, 12, 2)
    archive = {"2026-11-30": {}}
    short, *longs = profile_windows(today, archive, None)
    assert short == (date(2026, 11, 2), today)
    # Final data from the first day of the month before last.
    assert longs == [(date(2026, 10, 1), today)]
    # First import: a year back, limited by the account's earliest date.
    assert profile_windows(today, {}, None)[1] == (date(2025, 12, 2), today)
    assert profile_windows(today, {}, date(2026, 6, 1))[1] == (date(2026, 6, 1), today)
    # Still a long range when the earliest date is recent.
    assert profile_windows(today, {}, date(2026, 11, 20))[1] == (
        date(2026, 11, 1),
        today,
    )
    # After an outage, back to the last archived day.
    assert profile_windows(today, {"2026-07-10": {}}, None)[1] == (
        date(2026, 7, 10),
        today,
    )
    # A year back again while the first import hasn't completed.
    assert profile_windows(today, archive, None, backfilled=False)[1] == (
        date(2025, 12, 2),
        today,
    )
    # Every long range ends today: the firewall rejects earlier ends.
    assert all(window[1] == today for window in profile_windows(today, {}, None))


def test_statistic_id() -> None:
    assert statistic_id("24ZSS0000000001A") == STAT_ID
    assert (
        statistic_id("ELECTRICITY_24-ZSS") == "sse_ezona:electricity_24_zss_consumption"
    )


def _offer_profile_data(api: FakeApi, point_id: str = POINT_TWO_RATE) -> None:
    api.consumption[point_id]["enabledOperations"] = [
        "DELIVERY_POINT_DETAIL",
        "PROFILE_DATA",
    ]


async def _rows(
    hass: HomeAssistant, stat_id: str = STAT_ID
) -> list[tuple[datetime, float]]:
    await async_wait_recording_done(hass)
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2020, 1, 1, tzinfo=UTC),
        None,
        {stat_id},
        "hour",
        None,
        {"sum"},
    )
    return [
        (datetime.fromtimestamp(row["start"], UTC), row["sum"])
        for row in stats.get(stat_id, [])
    ]


async def _setup_with_import(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    hass.config_entries.async_update_entry(
        config_entry, options={CONF_PROFILE_IMPORT: [POINT_TWO_RATE]}
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()


async def test_import_writes_hourly_statistics(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_api: FakeApi,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Final and preliminary days become one continuous hourly series."""
    _offer_profile_data(fake_api)
    fake_api.profiles[POINT_TWO_RATE] = {
        "pre": [profile_day("2026-06-13", 1.0), profile_day("2026-06-14", 1.0)],
        "final": [profile_day("2026-05-31", 2.0)],
    }
    await _setup_with_import(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED

    # Only the point with the import on is asked.
    assert {point for point, _, _ in fake_api.profile_requests} == {POINT_TWO_RATE}
    # The 31-day range for the preliminary days comes first.
    assert fake_api.profile_requests[0][1:] == ("2026-05-16", "2026-06-15")

    rows = await _rows(hass)
    assert len(rows) == 72
    # 2026-05-31 00:00 CEST.
    assert rows[0] == (datetime(2026, 5, 30, 22, tzinfo=UTC), 2.0)
    assert rows[23][1] == 48.0
    assert rows[24] == (datetime(2026, 6, 12, 22, tzinfo=UTC), 49.0)
    assert rows[-1] == (datetime(2026, 6, 14, 21, tzinfo=UTC), 96.0)

    # The next day, a preliminary day is final with other values.
    fake_api.profiles[POINT_TWO_RATE]["final"].append(profile_day("2026-06-13", 1.5))
    freezer.tick(timedelta(days=1))
    await config_entry.runtime_data.async_refresh()
    rows = await _rows(hass)
    assert len(rows) == 72
    assert rows[24][1] == 49.5
    assert rows[-1][1] == 48 + 36 + 24

    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)
    point = diagnostics["delivery_points"]["delivery_point_1"]
    assert point["profile_data"] is True
    assert point["profile"] == {
        "days": 3,
        "final_days": 2,
        "first_day": date(2026, 5, 31),
        "last_day": date(2026, 6, 14),
    }
    assert diagnostics["options"][CONF_PROFILE_IMPORT] == [True, False]
    assert "24ZSS" not in str(diagnostics).upper()


async def test_import_continues_an_existing_series(
    hass: HomeAssistant, config_entry: MockConfigEntry, fake_api: FakeApi
) -> None:
    """Rows already in the recorder set the base, so the total doesn't drop."""
    async_add_external_statistics(
        hass,
        StatisticMetaData(
            has_sum=True,
            mean_type=StatisticMeanType.NONE,
            name=None,
            source=DOMAIN,
            statistic_id=STAT_ID,
            unit_class="energy",
            unit_of_measurement="kWh",
        ),
        [
            StatisticData(start=datetime(2026, 6, 13, 20, tzinfo=UTC), sum=990.0),
            StatisticData(start=datetime(2026, 6, 13, 21, tzinfo=UTC), sum=1000.0),
            # Overlaps the imported day, like a series another install wrote.
            StatisticData(start=datetime(2026, 6, 13, 22, tzinfo=UTC), sum=1005.0),
            StatisticData(start=datetime(2026, 6, 13, 23, tzinfo=UTC), sum=1010.0),
        ],
    )
    await async_wait_recording_done(hass)
    _offer_profile_data(fake_api)
    fake_api.profiles[POINT_TWO_RATE] = {"pre": [profile_day("2026-06-14", 1.0)]}
    await _setup_with_import(hass, config_entry)

    rows = await _rows(hass)
    assert rows[:3] == [
        (datetime(2026, 6, 13, 20, tzinfo=UTC), 990.0),
        (datetime(2026, 6, 13, 21, tzinfo=UTC), 1000.0),
        # Overwritten, continuing from the hour before.
        (datetime(2026, 6, 13, 22, tzinfo=UTC), 1001.0),
    ]
    assert rows[3][1] == 1002.0
    assert rows[-1][1] == 1024.0


async def test_backfill_is_retried_until_complete(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_api: FakeApi,
    freezer: FrozenDateTimeFactory,
) -> None:
    """If a range of the year back fails, the next day asks for the year again."""
    _offer_profile_data(fake_api)
    fake_api.profiles[POINT_TWO_RATE] = {
        "pre": [profile_day("2026-06-14", 1.0)],
        "final": [profile_day("2025-07-01", 1.0)],
    }
    oldest = profile_windows(date(2026, 6, 15), {}, None, False)[-1]
    fake_api.profile_fail_ranges = {(oldest[0].isoformat(), oldest[1].isoformat())}
    await _setup_with_import(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    assert len(await _rows(hass)) == 24

    def earliest() -> str:
        first = min(start for _, start, _ in fake_api.profile_requests)
        fake_api.profile_requests.clear()
        return first

    assert earliest() == oldest[0].isoformat()
    fake_api.profile_fail_ranges = set()
    freezer.tick(timedelta(days=1))
    await config_entry.runtime_data.async_refresh()
    # Still a year back, and the old day arrives now.
    assert earliest() <= "2025-06-16"
    assert len(await _rows(hass)) == 48

    freezer.tick(timedelta(days=1))
    await config_entry.runtime_data.async_refresh()
    # Complete: only from the first day of the month before last.
    assert earliest() == "2026-04-01"


async def test_import_failure_keeps_the_rest(
    hass: HomeAssistant, config_entry: MockConfigEntry, fake_api: FakeApi
) -> None:
    """Failing profile requests neither fail the update nor ask for a password."""
    _offer_profile_data(fake_api)
    fake_api.profile_fail = SseEzonaConnectionError("HTTP 500")
    await _setup_with_import(hass, config_entry)

    assert config_entry.state is ConfigEntryState.LOADED
    assert fake_api.profile_requests
    assert await _rows(hass) == []
    assert not hass.config_entries.flow.async_progress()


async def test_import_needs_profile_data(
    hass: HomeAssistant, config_entry: MockConfigEntry, fake_api: FakeApi
) -> None:
    """With the option on but no profile data in eZóna, nothing is fetched."""
    await _setup_with_import(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    assert fake_api.profile_requests == []


async def test_options_offer_points_with_profile_data(
    hass: HomeAssistant, config_entry: MockConfigEntry, fake_api: FakeApi
) -> None:
    _offer_profile_data(fake_api)
    assert await hass.config_entries.async_setup(config_entry.entry_id)

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_DELIVERY_POINTS: [POINT_TWO_RATE, POINT_SINGLE_RATE]}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"advanced": {}}
    )
    assert result["step_id"] == "profile_import"
    field = next(iter(result["data_schema"].schema))
    # Off by default, and only the point with profile data is offered.
    assert field.default() == []
    # Optional, so ticking none can be submitted.
    assert isinstance(field, vol.Optional)
    options = result["data_schema"].schema[field].config["options"]
    assert [option["value"] for option in options] == [POINT_TWO_RATE]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_PROFILE_IMPORT: [POINT_TWO_RATE]}
    )
    # The two-rate point asks for its high tariff hours.
    assert result["step_id"] == "vt_hours"
    assert [str(key) for key in result["data_schema"].schema] == [
        "Dom (24ZSS0000000001A)"
    ]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"Dom (24ZSS0000000001A)": "10-11"}
    )
    assert result["errors"] == {"Dom (24ZSS0000000001A)": "invalid_vt_hours"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"Dom (24ZSS0000000001A)": "00:00-02:00, 10:00-11:00"}
    )
    await hass.async_block_till_done()
    assert config_entry.options[CONF_PROFILE_IMPORT] == [POINT_TWO_RATE]
    assert config_entry.options[CONF_VT_HOURS] == {
        POINT_TWO_RATE: "00:00-02:00, 10:00-11:00"
    }


async def test_options_keep_the_import_when_skipped(
    hass: HomeAssistant, config_entry: MockConfigEntry, fake_api: FakeApi
) -> None:
    """Saving the options without the step keeps the choice for later."""
    await _setup_with_import(hass, config_entry)

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_DELIVERY_POINTS: [POINT_TWO_RATE, POINT_SINGLE_RATE]}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"advanced": {}}
    )
    await hass.async_block_till_done()
    assert config_entry.options[CONF_PROFILE_IMPORT] == [POINT_TWO_RATE]

    # Deselecting the point drops it.
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_DELIVERY_POINTS: [POINT_SINGLE_RATE]}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"advanced": {}}
    )
    await hass.async_block_till_done()
    assert config_entry.options[CONF_PROFILE_IMPORT] == []


def test_parse_vt_hours() -> None:
    assert parse_vt_hours("00:00-02:00, 10:00-11:00, 15:00-16:00") == {0, 1, 10, 15}
    assert parse_vt_hours("22:00-06:00") == {22, 23, 0, 1, 2, 3, 4, 5}
    assert parse_vt_hours("06:00-24:00; ") == set(range(6, 24))
    assert parse_vt_hours("") == frozenset()


@pytest.mark.parametrize(
    "text", ["10-11", "10:30-11:00", "11:00-11:00", "25:00-01:00", "24:00-01:00", "x"]
)
def test_parse_vt_hours_rejects(text: str) -> None:
    with pytest.raises(ValueError):
        parse_vt_hours(text)


def test_price_history() -> None:
    history = PriceHistory(
        0.3,
        [
            (datetime(2026, 6, 2, tzinfo=UTC), 0.2),
            (datetime(2026, 6, 1, tzinfo=UTC), 0.1),
        ],
    )
    # Before the first known hour: the first value, never the current one.
    assert history.at(datetime(2026, 5, 1, tzinfo=UTC)) == 0.1
    assert history.at(datetime(2026, 6, 1, 12, tzinfo=UTC)) == 0.1
    assert history.at(datetime(2026, 6, 3, tzinfo=UTC)) == 0.2
    assert PriceHistory(0.3).at(datetime(2026, 6, 3, tzinfo=UTC)) == 0.3


def test_tariff_mix_and_share() -> None:
    mix = parse_tariff_mix(
        {
            "consumption": [
                {
                    "periodFrom": "2025-03-01",
                    "periodTo": "2026-02-28",
                    "electricity": {
                        "highTariff": {"value": 1, "unit": "MWh"},
                        "lowTariff": {"value": 3, "unit": "MWh"},
                    },
                },
                {
                    "periodFrom": "2024-03-01",
                    "periodTo": "2025-02-28",
                    "electricity": {
                        "highTariff": {"value": 0, "unit": "MWh"},
                        "lowTariff": {"value": 0, "unit": "MWh"},
                    },
                },
                # Single rate: no share.
                {
                    "periodFrom": "2023-03-01",
                    "periodTo": "2024-02-29",
                    "electricity": {"oneTariff": {"value": 1, "unit": "MWh"}},
                },
            ]
        }
    )
    assert mix == [
        (date(2024, 3, 1), date(2025, 2, 28), None),
        (date(2025, 3, 1), date(2026, 2, 28), 0.25),
    ]
    # A period without consumption falls back to another one.
    assert vt_share_at(mix, date(2024, 6, 1)) == 0.25
    assert vt_share_at(mix, date(2025, 6, 1)) == 0.25
    # After the last period, the last share.
    assert vt_share_at(mix, date(2026, 6, 1)) == 0.25
    assert vt_share_at([], date(2026, 6, 1)) is None
    assert parse_tariff_mix(None) == []


def test_hourly_costs() -> None:
    archive = {
        "2026-11-29": {"final": True, "hours": [[0, 1.0], [3600, 2.0]]},
        "2026-11-30": {"final": True, "hours": [[7200, 3.0]]},
    }
    assert hourly_costs(archive, 5.0, "2026-11-30", lambda hour, day: 0.5) == [
        (datetime(1970, 1, 1, 2, tzinfo=UTC), 8.0)
    ]
    # One hour without a price: nothing at all.
    assert hourly_costs(archive, 0.0, "2000-01-01", lambda hour, day: None) is None


async def test_cost_uses_the_billed_vt_share(
    hass: HomeAssistant, config_entry: MockConfigEntry, fake_api: FakeApi
) -> None:
    """Without VT hours, every hour gets the VT/NT mix of the last bill."""
    _offer_profile_data(fake_api)
    fake_api.profiles[POINT_TWO_RATE] = {"pre": [profile_day("2026-06-14", 1.0)]}
    await _setup_with_import(hass, config_entry)
    hass.config_entries.async_update_entry(
        config_entry,
        options={**config_entry.options, CONF_VT_HOURS: {POINT_TWO_RATE: ""}},
    )
    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)
    assert diagnostics["options"][CONF_VT_HOURS] == ["", None]
    assert "24ZSS" not in str(diagnostics).upper()

    rows = await _rows(hass, COST_ID)
    assert len(rows) == 24
    blended = VT_SHARE * 0.25 + (1 - VT_SHARE) * 0.2
    assert rows[0][1] == pytest.approx(blended)
    assert rows[-1][1] == pytest.approx(24 * blended)


async def test_cost_uses_the_vt_hours(
    hass: HomeAssistant, config_entry: MockConfigEntry, fake_api: FakeApi
) -> None:
    """With VT hours, those hours cost the VT price and the rest NT."""
    _offer_profile_data(fake_api)
    fake_api.profiles[POINT_TWO_RATE] = {"pre": [profile_day("2026-06-14", 1.0)]}
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            CONF_PROFILE_IMPORT: [POINT_TWO_RATE],
            CONF_VT_HOURS: {POINT_TWO_RATE: "00:00-02:00, 10:00-11:00, 15:00-16:00"},
        },
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    rows = await _rows(hass, COST_ID)
    # Local 00:00 and 01:00 are VT.
    assert rows[0][1] == pytest.approx(0.25)
    assert rows[1][1] == pytest.approx(0.5)
    assert rows[2][1] == pytest.approx(0.7)
    assert rows[-1][1] == pytest.approx(4 * 0.25 + 20 * 0.2)


async def test_no_cost_without_a_split(
    hass: HomeAssistant, config_entry: MockConfigEntry, fake_api: FakeApi
) -> None:
    """A two-rate point with neither VT hours nor a billed split gets no cost."""
    _offer_profile_data(fake_api)
    fake_api.consumption[POINT_TWO_RATE]["consumption"] = []
    fake_api.profiles[POINT_TWO_RATE] = {"pre": [profile_day("2026-06-14", 1.0)]}
    await _setup_with_import(hass, config_entry)

    assert len(await _rows(hass)) == 24
    assert await _rows(hass, COST_ID) == []


SSD = "Stredoslovenská distribučná, a.s."


def _distribution(
    api: FakeApi, tariff: str = "D5", metering: str = "profile_a"
) -> None:
    api.details[POINT_TWO_RATE]["distribution"] = {
        "distrCompany": {"value": SSD},
        "distrTariff": {"description": tariff, "value": f"SSE_{tariff}"},
        "meteringType": {"value": metering},
    }


@pytest.mark.parametrize(
    ("distributor", "tariff", "metering", "expected"),
    [
        (SSD, "D5", "profile_a", "00:00-02:00, 10:00-11:00, 15:00-16:00"),
        # An HDO-switched meter follows its HDO group, not the standard.
        (SSD, "D5", "standard", None),
        (SSD, "D4", "profile_a", None),
        ("Západoslovenská distribučná, a.s.", "D5", "profile_a", None),
    ],
)
def test_standard_vt_hours(distributor, tariff, metering, expected) -> None:
    point = DeliveryPoint(
        id="x",
        eic=None,
        name=None,
        tariff=None,
        product=None,
        owed_amount=None,
        advance_payment=None,
        advance_frequency=None,
        distributor=distributor,
        distribution_tariff=tariff,
        metering_type=metering,
    )
    assert standard_vt_hours(point) == expected


async def test_cost_uses_the_detected_standard_hours(
    hass: HomeAssistant, config_entry: MockConfigEntry, fake_api: FakeApi
) -> None:
    """An SSD D5 point with an IMS meter gets SSD's standard VT hours."""
    _offer_profile_data(fake_api)
    _distribution(fake_api)
    fake_api.profiles[POINT_TWO_RATE] = {"pre": [profile_day("2026-06-14", 1.0)]}
    await _setup_with_import(hass, config_entry)

    rows = await _rows(hass, COST_ID)
    assert rows[-1][1] == pytest.approx(4 * 0.25 + 20 * 0.2)

    # The options start with them.
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_DELIVERY_POINTS: [POINT_TWO_RATE]}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"advanced": {}}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_PROFILE_IMPORT: [POINT_TWO_RATE]}
    )
    assert result["step_id"] == "vt_hours"
    field = next(iter(result["data_schema"].schema))
    assert field.description == {
        "suggested_value": "00:00-02:00, 10:00-11:00, 15:00-16:00"
    }

    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)
    point = diagnostics["delivery_points"]["delivery_point_1"]
    assert (point["distribution_tariff"], point["metering_type"]) == ("D5", "profile_a")


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        ("sk", "SSE eZóna Dom spotreba"),
        ("en", "SSE eZóna Dom consumption"),
        ("en-GB", "SSE eZóna Dom consumption"),
        ("de", "SSE eZóna Dom consumption"),
        (None, "SSE eZóna Dom consumption"),
    ],
)
def test_statistic_name(language, expected) -> None:
    assert statistic_name(language, "Dom", "consumption") == expected


async def test_names_follow_the_server_language(
    hass: HomeAssistant, config_entry: MockConfigEntry, fake_api: FakeApi
) -> None:
    """With Home Assistant in Slovak, entities and statistics are Slovak."""
    await hass.config.async_update(language="sk")
    _offer_profile_data(fake_api)
    fake_api.profiles[POINT_TWO_RATE] = {"pre": [profile_day("2026-06-14", 1.0)]}
    await _setup_with_import(hass, config_entry)

    metadata = await get_instance(hass).async_add_executor_job(
        partial(get_metadata, hass, statistic_ids={STAT_ID, COST_ID})
    )
    names = {stat_id: meta[1]["name"] for stat_id, meta in metadata.items()}
    assert names[STAT_ID].endswith(" spotreba")
    assert names[COST_ID].endswith(" náklady")

    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{POINT_TWO_RATE}_price_vt"
    )
    assert hass.states.get(entity_id).name.endswith("Koncová cena VT")


async def _advance(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta
) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    # The retries run as background tasks.
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_retry_until_yesterday_arrives(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_api: FakeApi,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Without yesterday, only the recent profile data is fetched again later."""
    _offer_profile_data(fake_api)
    fake_api.profiles[POINT_TWO_RATE] = {"pre": [profile_day("2026-06-13", 1.0)]}
    await _setup_with_import(hass, config_entry)
    logins = fake_api.logins
    requests = len(fake_api.profile_requests)

    # Nothing before the interval.
    await _advance(hass, freezer, timedelta(hours=2))
    assert fake_api.logins == logins

    # Still missing: one retry, recent range only.
    await _advance(hass, freezer, timedelta(hours=1, minutes=1))
    assert fake_api.logins == logins + 1
    assert fake_api.profile_requests[requests:] == [
        (POINT_TWO_RATE, "2026-05-16", "2026-06-15")
    ]

    # It arrives: the next retry imports it and stops.
    fake_api.profiles[POINT_TWO_RATE]["pre"].append(profile_day("2026-06-14", 1.0))
    await _advance(hass, freezer, timedelta(hours=3, minutes=1))
    assert fake_api.logins == logins + 2
    rows = await _rows(hass)
    assert rows[-1] == (datetime(2026, 6, 14, 21, tzinfo=UTC), 48.0)
    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)
    assert diagnostics["delivery_points"]["delivery_point_1"]["profile"]["days"] == 2

    await _advance(hass, freezer, timedelta(hours=6))
    assert fake_api.logins == logins + 2


async def test_retries_are_limited(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_api: FakeApi,
    freezer: FrozenDateTimeFactory,
) -> None:
    """If yesterday never comes, retrying stops until the next day."""
    _offer_profile_data(fake_api)
    fake_api.profiles[POINT_TWO_RATE] = {"pre": [profile_day("2026-06-13", 1.0)]}
    fake_api.profile_fail = SseEzonaConnectionError("down")
    await _setup_with_import(hass, config_entry)
    logins = fake_api.logins

    # Setup at 10:00; five steps end at 01:05, before the first retry of the
    # new day.
    for _ in range(5):
        await _advance(hass, freezer, timedelta(hours=3, minutes=1))
    assert fake_api.logins == logins + 4


async def test_no_retry_with_yesterday(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_api: FakeApi,
    freezer: FrozenDateTimeFactory,
) -> None:
    """With yesterday in the archive, the daily fetch is the only login."""
    _offer_profile_data(fake_api)
    fake_api.profiles[POINT_TWO_RATE] = {"pre": [profile_day("2026-06-14", 1.0)]}
    await _setup_with_import(hass, config_entry)
    logins = fake_api.logins

    await _advance(hass, freezer, timedelta(hours=12))
    assert fake_api.logins == logins


async def test_retry_after_midnight(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_api: FakeApi,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A new day starts the retries without waiting for the next daily fetch."""
    _offer_profile_data(fake_api)
    fake_api.profiles[POINT_TWO_RATE] = {"pre": [profile_day("2026-06-14", 1.0)]}
    await _setup_with_import(hass, config_entry)
    logins = fake_api.logins
    requests = len(fake_api.profile_requests)

    # Setup at 10:00 has yesterday. Just after midnight the new yesterday
    # (2026-06-15) is missing; the first retry comes 3 h later.
    await _advance(hass, freezer, timedelta(hours=14, minutes=1))
    assert fake_api.logins == logins
    await _advance(hass, freezer, timedelta(hours=3))
    assert fake_api.logins == logins + 1
    assert fake_api.profile_requests[requests:] == [
        (POINT_TWO_RATE, "2026-05-17", "2026-06-16")
    ]

    # It arrives with the next retry, which stops the retries.
    fake_api.profiles[POINT_TWO_RATE]["pre"].append(profile_day("2026-06-15", 1.0))
    await _advance(hass, freezer, timedelta(hours=3))
    assert fake_api.logins == logins + 2
    rows = await _rows(hass)
    assert rows[-1][0] == datetime(2026, 6, 15, 21, tzinfo=UTC)

    # Nothing more until the daily fetch at 10:00.
    await _advance(hass, freezer, timedelta(hours=3, minutes=50))
    assert fake_api.logins == logins + 2


async def test_no_retry_after_midnight_without_import(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_api: FakeApi,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Without the profile import, the day change logs in nowhere."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    logins = fake_api.logins

    await _advance(hass, freezer, timedelta(hours=23, minutes=50))
    assert fake_api.logins == logins


async def _advance_in_steps(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta
) -> None:
    """Advance in 10-minute steps, so every timer fires near its time."""
    step = timedelta(minutes=10)
    while delta > timedelta(0):
        await _advance(hass, freezer, min(step, delta))
        delta -= step


async def test_retries_share_one_budget_a_day(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_api: FakeApi,
    freezer: FrozenDateTimeFactory,
) -> None:
    """If the data never comes, a day has at most 4 retries and the daily fetch."""
    _offer_profile_data(fake_api)
    fake_api.profiles[POINT_TWO_RATE] = {"pre": [profile_day("2026-06-13", 1.0)]}
    fake_api.profile_fail = SseEzonaConnectionError("down")
    await _setup_with_import(hass, config_entry)

    # Setup at 10:00; the rest of 2026-06-15.
    await _advance_in_steps(hass, freezer, timedelta(hours=14, minutes=5))
    logins = fake_api.logins
    # All of 2026-06-16: retries at 03, 06, 09, the daily fetch at 10, and
    # one more retry at 13.
    await _advance_in_steps(hass, freezer, timedelta(hours=24))
    assert fake_api.logins == logins + 5


async def test_no_retry_after_a_failed_daily_fetch(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_api: FakeApi,
    freezer: FrozenDateTimeFactory,
) -> None:
    """After a failed login, midnight doesn't start retries with bad credentials."""
    _offer_profile_data(fake_api)
    fake_api.profiles[POINT_TWO_RATE] = {"pre": [profile_day("2026-06-14", 1.0)]}
    await _setup_with_import(hass, config_entry)

    fake_api.fail = SseEzonaAuthError("rejected")
    await config_entry.runtime_data.async_refresh()
    assert not config_entry.runtime_data.last_update_success
    attempts = fake_api.login_attempts

    await _advance_in_steps(hass, freezer, timedelta(hours=20))
    assert fake_api.login_attempts == attempts


async def test_retry_pending_at_midnight_keeps_its_time(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_api: FakeApi,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A retry set by an evening daily fetch still runs at its time."""
    freezer.move_to("2026-06-15 22:00:00+02:00")
    _offer_profile_data(fake_api)
    fake_api.profiles[POINT_TWO_RATE] = {"pre": [profile_day("2026-06-13", 1.0)]}
    fake_api.profile_fail = SseEzonaConnectionError("down")
    await _setup_with_import(hass, config_entry)
    logins = fake_api.logins

    await _advance_in_steps(hass, freezer, timedelta(hours=2, minutes=50))
    assert fake_api.logins == logins
    # 01:00, then the new day's budget: 04:00, 07:00, 10:00, then nothing.
    await _advance_in_steps(hass, freezer, timedelta(minutes=20))
    assert fake_api.logins == logins + 1
    await _advance_in_steps(hass, freezer, timedelta(hours=20))
    assert fake_api.logins == logins + 4


async def test_reload_leaves_one_day_timer(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_api: FakeApi,
    freezer: FrozenDateTimeFactory,
) -> None:
    """After a reload, only the new coordinator retries after midnight."""
    _offer_profile_data(fake_api)
    fake_api.profiles[POINT_TWO_RATE] = {"pre": [profile_day("2026-06-14", 1.0)]}
    await _setup_with_import(hass, config_entry)
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    logins = fake_api.logins

    await _advance_in_steps(hass, freezer, timedelta(hours=17, minutes=10))
    assert fake_api.logins == logins + 1


async def test_rejected_retry_login_stops_the_retries(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_api: FakeApi,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A rejected retry login stops the retries until a daily fetch succeeds."""
    _offer_profile_data(fake_api)
    fake_api.profiles[POINT_TWO_RATE] = {"pre": [profile_day("2026-06-13", 1.0)]}
    await _setup_with_import(hass, config_entry)
    fake_api.fail = SseEzonaAuthError("rejected")
    attempts = fake_api.login_attempts

    # One rejected retry at 13:00, then nothing, past midnight too (the daily
    # fetch is at 10:00).
    await _advance_in_steps(hass, freezer, timedelta(hours=23, minutes=40))
    assert fake_api.login_attempts == attempts + 1

    # A successful daily fetch starts the retries again, 3 h later.
    fake_api.fail = None
    await config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert fake_api.login_attempts == attempts + 2
    await _advance_in_steps(hass, freezer, timedelta(hours=3, minutes=10))
    assert fake_api.login_attempts == attempts + 3


async def test_no_retry_after_a_daily_fetch_fails_later(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_api: FakeApi,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A retry scheduled before a failed daily fetch doesn't log in."""
    _offer_profile_data(fake_api)
    fake_api.profiles[POINT_TWO_RATE] = {"pre": [profile_day("2026-06-13", 1.0)]}
    await _setup_with_import(hass, config_entry)
    coordinator = config_entry.runtime_data
    # A retry is pending; mark the last daily fetch as failed without the
    # fetch cancelling it, as when a refresh fails around midnight.
    assert coordinator._unsub_retry is not None
    coordinator.last_update_success = False
    attempts = fake_api.login_attempts

    await _advance_in_steps(hass, freezer, timedelta(hours=3, minutes=10))
    assert fake_api.login_attempts == attempts
