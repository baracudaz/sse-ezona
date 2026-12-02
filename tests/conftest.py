"""Shared fixtures.

The ``pytest-homeassistant`` plugin loads itself, so there is no
``pytest_plugins`` here.
"""

from collections.abc import Iterator
from unittest.mock import patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder import Recorder
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

from custom_components.sse_ezona.const import DOMAIN

from .common import FakeApi


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(
    recorder_mock: Recorder, enable_custom_integrations: None
) -> None:
    """Start the recorder and let Home Assistant load the custom integration.

    The integration depends on the recorder, whose setup has to run before
    anything touches ``hass``, so it is requested first.
    """


@pytest.fixture(autouse=True)
def fixed_today(freezer: FrozenDateTimeFactory) -> None:
    """Run every test on the same day, so the made-up invoice dates don't age.

    The integration searches invoices backwards from today, so without this a
    test's outcome would change as the calendar moves on.
    """
    freezer.move_to("2026-06-15 10:00:00+02:00")


@pytest.fixture
def fake_api() -> Iterator[FakeApi]:
    """Replace the eZóna client used by the integration with a fake."""
    api = FakeApi()
    with patch("custom_components.sse_ezona.SseEzonaApi", return_value=api):
        yield api


@pytest.fixture
def config_entry(hass: HomeAssistant) -> MockConfigEntry:
    """An entry for a made-up account, added to Home Assistant."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="someone@example.com",
        data={CONF_USERNAME: "someone@example.com", CONF_PASSWORD: "hunter2"},
        unique_id="someone@example.com",
    )
    entry.add_to_hass(hass)
    return entry
