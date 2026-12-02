"""Tests for HTTP 403 handling: vendored client fixes and the setup/update backoff."""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aioresponses import aioresponses
from homeassistant.config_entries import ConfigEntryState

from custom_components.chargepoint.backoff import (
    ForbiddenBackoff,
    get_backoff,
    is_forbidden,
)
from custom_components.chargepoint.const import DATA_COORDINATOR, DOMAIN
from custom_components.chargepoint.python_chargepoint import ChargePoint
from custom_components.chargepoint.python_chargepoint.constants import DISCOVERY_API
from custom_components.chargepoint.python_chargepoint.exceptions import (
    CommunicationError,
    DatadomeCaptcha,
)

from .conftest import make_communication_error


def make_forbidden_error():
    response = MagicMock()
    response.status = 403
    return CommunicationError(response, "FORBIDDEN")


# ---------------------------------------------------------------------------
# Vendored python-chargepoint client
# ---------------------------------------------------------------------------


async def test_client_403_with_captcha_url_raises_datadome():
    """Upstream swallowed DatadomeCaptcha inside _request; it must propagate."""
    with aioresponses() as mocked:
        mocked.post(
            str(DISCOVERY_API),
            status=403,
            body='{"url": "https://geo.captcha-delivery.com/captcha/?x=1"}',
            content_type="application/json",
        )
        with pytest.raises(DatadomeCaptcha) as exc_info:
            await ChargePoint.create("user@example.com")
    assert exc_info.value.captcha == "https://geo.captcha-delivery.com/captcha/?x=1"


async def test_client_403_html_raises_forbidden_and_logs_body(caplog):
    caplog.set_level(logging.ERROR)
    with aioresponses() as mocked:
        mocked.post(
            str(DISCOVERY_API),
            status=403,
            body="<html>Please enable JS and disable any ad blocker</html>",
            headers={"x-datadome": "protected", "x-secret": "nope"},
            content_type="text/html",
        )
        with pytest.raises(CommunicationError) as exc_info:
            await ChargePoint.create("user@example.com")

    assert is_forbidden(exc_info.value)
    assert not isinstance(exc_info.value, DatadomeCaptcha)
    assert "Please enable JS" in caplog.text
    assert "x-datadome" in caplog.text
    assert "x-secret" not in caplog.text


# ---------------------------------------------------------------------------
# ForbiddenBackoff
# ---------------------------------------------------------------------------


def test_backoff_doubles_and_caps():
    now = [1000.0]
    backoff = ForbiddenBackoff(initial=300, maximum=1000, clock=lambda: now[0])
    assert backoff.remaining() == 0
    assert backoff.record_forbidden() == 300
    assert backoff.remaining() == 300
    assert backoff.record_forbidden() == 600
    assert backoff.record_forbidden() == 1000
    assert backoff.record_forbidden() == 1000
    now[0] += 1000
    assert backoff.remaining() == 0
    backoff.reset()
    assert backoff.record_forbidden() == 300


def test_is_forbidden():
    assert is_forbidden(make_forbidden_error())
    assert not is_forbidden(make_communication_error())
    assert not is_forbidden(None)
    assert not is_forbidden(RuntimeError())


# ---------------------------------------------------------------------------
# Integration setup / coordinator
# ---------------------------------------------------------------------------


async def test_setup_403_backs_off_without_calling_api(hass, config_entry):
    create = AsyncMock(side_effect=make_forbidden_error())
    with patch("custom_components.chargepoint.ChargePoint.create", create):
        config_entry.add_to_hass(hass)
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
        assert config_entry.state == ConfigEntryState.SETUP_RETRY
        assert create.await_count == 1
        assert get_backoff(config_entry.entry_id).remaining() > 0

        # A retry inside the cooldown must not touch the API.
        await hass.config_entries.async_reload(config_entry.entry_id)
        await hass.async_block_till_done()
        assert config_entry.state == ConfigEntryState.SETUP_RETRY
        assert create.await_count == 1


async def test_setup_success_clears_backoff(hass, config_entry, mock_client):
    backoff = get_backoff(config_entry.entry_id)
    backoff.record_forbidden()
    backoff._until = 0.0  # cooldown elapsed
    with patch(
        "custom_components.chargepoint.ChargePoint.create",
        new_callable=AsyncMock,
        return_value=mock_client,
    ):
        config_entry.add_to_hass(hass)
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    assert config_entry.state == ConfigEntryState.LOADED
    assert backoff.record_forbidden() == 300  # delay was reset


async def test_coordinator_403_backs_off(hass, setup_integration, mock_client):
    coordinator = hass.data[DOMAIN][setup_integration.entry_id][DATA_COORDINATOR]
    mock_client.get_account = AsyncMock(side_effect=make_forbidden_error())

    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert mock_client.get_account.await_count == 1
    assert get_backoff(setup_integration.entry_id).remaining() > 0

    # Next poll inside the cooldown is skipped without an API call.
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert mock_client.get_account.await_count == 1
