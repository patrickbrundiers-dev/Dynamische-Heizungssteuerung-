"""0.21.3: a valve that takes no commands is resent rarely and pushed when stuck open."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_mock_service
from test_home_assistant_sandbox import (
    _capture_all_calls,
    _set_up_test_entities,
    _setup_integration,
)

_UTCNOW = "custom_components.dynamic_heating.coordinator.dt_util.utcnow"


def _comfort_now(hass) -> None:
    hass.states.async_set(
        "schedule.living_room_comfort",
        "on",
        {"next_event": (dt_util.now() + timedelta(hours=3)).isoformat()},
    )


def _writes(calls) -> list[float]:
    return [
        call[2]["temperature"]
        for call in calls
        if call[1] == "set_temperature" and call[2]["entity_id"] == "climate.living_room"
    ]


@pytest.mark.asyncio
async def test_valve_stuck_open_is_pushed_and_resent_only_every_half_hour(
    hass, enable_custom_integrations
):
    # The valve hangs on 30 °C (radio lost, 05.12. Schlafzimmer) while the
    # room wants 21 °C.
    _set_up_test_entities(hass, room_temperature="20.8", climate_setpoint=30.0)
    _comfort_now(hass)
    entry, coordinator = await _setup_integration(hass)
    coordinator.config["notify_service"] = "notify.phone"
    pushes = async_mock_service(hass, "notify", "phone")
    start = dt_util.utcnow()
    with _capture_all_calls(hass) as calls:
        coordinator.enabled = True
        await coordinator.async_refresh()
        for minutes in range(6, 37, 6):
            with patch(_UTCNOW, return_value=start + timedelta(minutes=minutes)):
                await coordinator.async_refresh()
    assert list(coordinator.data["valve_stuck_hot"].values()) == [30.0]
    warnings = coordinator.data["thermostat_warnings"]["climate.living_room"]
    assert any("Kindersicherung" in item for item in warnings)
    assert len(pushes) == 1
    assert "hängt auf 30,0 °C" in pushes[0].data["message"]

    # Reported: the same setpoint goes out only every 30 minutes now.
    with _capture_all_calls(hass) as calls:
        for minutes in range(42, 67, 6):
            with patch(_UTCNOW, return_value=start + timedelta(minutes=minutes)):
                await coordinator.async_refresh()
    assert len(_writes(calls)) <= 1
    assert len(pushes) == 1

    # The valve takes the setpoint again: all clear, once.
    state = hass.states.get("climate.living_room")
    hass.states.async_set(
        "climate.living_room",
        state.state,
        {**state.attributes, "temperature": coordinator.data["thermostat_setpoints"]["climate.living_room"]},
    )
    with _capture_all_calls(hass) as calls:
        with patch(_UTCNOW, return_value=start + timedelta(minutes=72)):
            await coordinator.async_refresh()
    assert coordinator.data["valve_stuck_hot"] == {}
    assert coordinator.data["valve_divergence"] == {}
    assert len(pushes) == 2
    assert "nimmt wieder Befehle an" in pushes[1].data["message"]
