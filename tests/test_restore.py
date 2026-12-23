"""Tests for starting Home Assistant from the saved data."""

import asyncio
from datetime import timedelta
from unittest.mock import patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.sse_ezona.api import SseEzonaAuthError, SseEzonaConnectionError
from custom_components.sse_ezona.const import (
    CONF_DELIVERY_POINTS,
    CONF_PROFILE_IMPORT,
    DOMAIN,
)
from custom_components.sse_ezona.coordinator import account_stores

from .common import POINT_TWO_RATE, FakeApi, profile_day


async def _restart(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    off: timedelta = timedelta(0),
) -> None:
    """Set the entry up again as when Home Assistant starts, after ``off``."""
    await hass.config_entries.async_unload(entry.entry_id)
    freezer.tick(off)
    hass.set_state(CoreState.not_running)
    await hass.config_entries.async_setup(entry.entry_id)
    hass.set_state(CoreState.running)
    await hass.async_block_till_done()


async def _advance(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta
) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


def _states(hass: HomeAssistant) -> dict[str, tuple]:
    return {
        state.entity_id: (state.state, dict(state.attributes))
        for state in hass.states.async_all("sensor")
    }


def _price(hass: HomeAssistant) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{POINT_TWO_RATE}_price_vt"
    )
    return hass.states.get(entity_id).state


async def test_restart_uses_the_saved_data(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_api: FakeApi,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A restart shows the same data without a login; the fetch keeps its time."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    # A changed price, so ``valid_from`` is set too.
    fake_api.details[POINT_TWO_RATE]["merchant"]["price"][0]["value"] = 160.0
    await config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    before, data = _states(hass), config_entry.runtime_data.data
    logins = fake_api.logins

    await _restart(hass, config_entry, freezer, timedelta(hours=10))
    assert config_entry.state is ConfigEntryState.LOADED
    assert fake_api.logins == logins
    assert config_entry.runtime_data.data == data
    assert _states(hass) == before

    # 24 h after the last fetch, not after the restart; then daily again.
    await _advance(hass, freezer, timedelta(hours=13, minutes=50))
    assert fake_api.logins == logins
    await _advance(hass, freezer, timedelta(minutes=11))
    assert fake_api.logins == logins + 1
    await _advance(hass, freezer, timedelta(hours=23, minutes=50))
    assert fake_api.logins == logins + 1
    await _advance(hass, freezer, timedelta(minutes=11))
    assert fake_api.logins == logins + 2


async def test_reload_fetches(
    hass: HomeAssistant, config_entry: MockConfigEntry, fake_api: FakeApi
) -> None:
    """Reloading a running Home Assistant fetches."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    logins = fake_api.logins
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    assert fake_api.logins == logins + 1


async def test_outdated_data_is_fetched_after_the_start(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_api: FakeApi,
    freezer: FrozenDateTimeFactory,
) -> None:
    """After a long outage the fetch follows the start, repeated on failure."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    attempts = fake_api.login_attempts
    fake_api.fail = SseEzonaConnectionError("down")

    await _restart(hass, config_entry, freezer, timedelta(days=3))
    assert config_entry.state is ConfigEntryState.LOADED
    assert fake_api.login_attempts == attempts
    assert _price(hass) == "0.25"

    await _advance(hass, freezer, timedelta(minutes=1, seconds=5))
    assert fake_api.login_attempts == attempts + 1
    assert _price(hass) == "unavailable"

    fake_api.fail = None
    await _advance(hass, freezer, timedelta(minutes=15, seconds=5))
    assert fake_api.login_attempts == attempts + 2
    assert _price(hass) == "0.25"
    # Daily from here on.
    await _advance(hass, freezer, timedelta(hours=23))
    assert fake_api.login_attempts == attempts + 2


async def test_rejected_login_after_the_start_asks_for_a_password(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_api: FakeApi,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The delayed fetch starts the reauthentication, like the setup does."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    fake_api.fail = SseEzonaAuthError("rejected")
    await _restart(hass, config_entry, freezer, timedelta(days=3))
    await _advance(hass, freezer, timedelta(minutes=1, seconds=5))
    flows = hass.config_entries.flow.async_progress()
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]


async def test_clock_behind_the_saved_time(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_api: FakeApi,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A clock not set yet at the start doesn't postpone the fetch."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await _restart(hass, config_entry, freezer, timedelta(days=-30))
    assert config_entry.runtime_data.update_interval == timedelta(hours=24)


@pytest.mark.parametrize("change", ["options", "version", "damaged"])
async def test_unusable_saved_data_is_fetched(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_api: FakeApi,
    freezer: FrozenDateTimeFactory,
    change: str,
) -> None:
    """Data saved with other options, by another version or damaged isn't used."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    logins = fake_api.logins
    store, _ = account_stores(hass, config_entry.entry_id)
    stored = await store.async_load()
    if change == "options":
        hass.config_entries.async_update_entry(
            config_entry, options={CONF_DELIVERY_POINTS: [POINT_TWO_RATE]}
        )
    elif change == "version":
        stored["last_fetch"]["version"] = "0.0.1"
    else:
        del stored["last_fetch"]["data"]["delivery_points"][POINT_TWO_RATE]["prices"]
    await store.async_save(stored)

    await _restart(hass, config_entry, freezer)
    assert config_entry.state is ConfigEntryState.LOADED
    assert fake_api.logins == logins + 1


async def test_restarts_keep_the_retry_budget(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_api: FakeApi,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Retries go on after a restart, but no more than 4 a day in total."""
    fake_api.consumption[POINT_TWO_RATE]["enabledOperations"] = ["PROFILE_DATA"]
    fake_api.profiles[POINT_TWO_RATE] = {"pre": [profile_day("2026-06-13", 1.0)]}
    hass.config_entries.async_update_entry(
        config_entry, options={CONF_PROFILE_IMPORT: [POINT_TWO_RATE]}
    )
    freezer.move_to("2026-06-15 00:30:00+02:00")
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    status = config_entry.runtime_data.data.delivery_points[POINT_TWO_RATE].profile
    logins = fake_api.logins

    # Restart after each retry, until 18:35.
    for expected in (1, 2, 3, 4, 4, 4):
        await _advance(hass, freezer, timedelta(hours=3, seconds=30))
        assert fake_api.logins == logins + expected
        await _restart(hass, config_entry, freezer)
        assert fake_api.logins == logins + expected
    restored = config_entry.runtime_data.data.delivery_points[POINT_TWO_RATE].profile
    assert status is not None
    assert restored == status


async def test_restart_keeps_a_rejected_retry_login(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_api: FakeApi,
    freezer: FrozenDateTimeFactory,
) -> None:
    """After a rejected retry login, a restart doesn't try the password again."""
    fake_api.consumption[POINT_TWO_RATE]["enabledOperations"] = ["PROFILE_DATA"]
    hass.config_entries.async_update_entry(
        config_entry, options={CONF_PROFILE_IMPORT: [POINT_TWO_RATE]}
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    fake_api.fail = SseEzonaAuthError("rejected")
    await _advance(hass, freezer, timedelta(hours=3, minutes=1))
    attempts = fake_api.login_attempts

    await _restart(hass, config_entry, freezer)
    await _advance(hass, freezer, timedelta(hours=3, minutes=1))
    assert fake_api.login_attempts == attempts


async def test_removing_the_entry_deletes_its_files(
    hass: HomeAssistant, config_entry: MockConfigEntry, fake_api: FakeApi
) -> None:
    """The stored billing data and profile archive go with the entry."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    with patch(
        "homeassistant.helpers.storage.Store.async_remove", autospec=True
    ) as remove:
        await hass.config_entries.async_remove(config_entry.entry_id)
    keys = {call.args[0].key for call in remove.call_args_list}
    assert {
        f"{DOMAIN}.{config_entry.entry_id}",
        f"{DOMAIN}.{config_entry.entry_id}.profile",
    } <= keys


async def test_unloading_cancels_a_running_retry(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    fake_api: FakeApi,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A retry in progress doesn't write its state after the entry is unloaded."""
    fake_api.consumption[POINT_TWO_RATE]["enabledOperations"] = ["PROFILE_DATA"]
    hass.config_entries.async_update_entry(
        config_entry, options={CONF_PROFILE_IMPORT: [POINT_TWO_RATE]}
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def hang(*args: str) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    with patch.object(fake_api, "get_profile_measurement", hang):
        freezer.tick(timedelta(hours=3, minutes=1))
        async_fire_time_changed(hass)
        await asyncio.wait_for(started.wait(), 5)
        assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert cancelled.is_set()
