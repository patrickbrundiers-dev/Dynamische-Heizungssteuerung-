"""0.23.0: alarm clock comfort, gas meter calibration, "Mir ist kalt"."""

from datetime import date, datetime, timedelta

import pytest
from homeassistant.util import dt as dt_util
from test_home_assistant_sandbox import (
    _capture_climate_calls,
    _set_up_test_entities,
    _setup_integration,
)

from custom_components.dynamic_heating.assist import SENTENCES, answer_cold_me
from custom_components.dynamic_heating.house_insights import GasCalibration
from custom_components.dynamic_heating.room_comfort import alarm_shift

UTC = dt_util.UTC


def _at(hour: int, minute: int = 0) -> datetime:
    # 06:00 UTC is 07:00 in Berlin in winter; the tests use UTC as local.
    return datetime(2026, 12, 28, hour, minute, tzinfo=dt_util.get_default_time_zone())


def test_alarm_moves_the_morning_comfort():
    now = _at(2)
    # Comfort at 06:00, alarm 04:40: warm at 04:40.
    assert alarm_shift(
        now, _at(4, 40), schedule_active=False, next_event=_at(6), block_started=None
    ) == (False, _at(4, 40), "earlier")
    # Alarm more than three hours early: ignored.
    assert alarm_shift(
        now, _at(2, 30), schedule_active=False, next_event=_at(6), block_started=None
    )[2] is None
    # Block began 07:00, alarm 09:00 (holiday): setback until 09:00.
    assert alarm_shift(
        _at(7, 5), _at(9), schedule_active=True, next_event=_at(20),
        block_started=_at(7),
    ) == (False, _at(9), "later")
    # An alarm in the afternoon or in the past never counts.
    assert alarm_shift(
        now, _at(14), schedule_active=False, next_event=_at(15), block_started=None
    )[2] is None
    assert alarm_shift(
        now, _at(1), schedule_active=False, next_event=_at(3), block_started=None
    )[2] is None
    assert alarm_shift(
        now, None, schedule_active=False, next_event=_at(6), block_started=None
    )[2] is None


@pytest.mark.asyncio
async def test_alarm_entity_in_the_room(hass, enable_custom_integrations, monkeypatch):
    _set_up_test_entities(hass, room_temperature="19.0")
    _, coordinator = await _setup_integration(hass)
    start = dt_util.now() + timedelta(hours=2)
    alarm = dt_util.now() + timedelta(hours=1)
    # Any hour of the test clock counts.
    from custom_components.dynamic_heating import room_comfort

    original = room_comfort.alarm_shift
    monkeypatch.setattr(
        room_comfort,
        "alarm_shift",
        lambda *args, **kwargs: original(*args, **kwargs, from_hour=0, to_hour=24),
    )
    hass.states.async_set(
        "schedule.living_room_comfort", "off", {"next_event": start.isoformat()}
    )
    hass.states.async_set(
        "sensor.phone_next_alarm", alarm.isoformat(), {"device_class": "timestamp"}
    )
    coordinator.config["alarm_entity"] = "sensor.phone_next_alarm"
    with _capture_climate_calls(hass):
        coordinator.enabled = True
        await coordinator.async_refresh()
    assert coordinator.data["alarm_shift"] == "earlier"
    assert abs((coordinator._next_event - alarm).total_seconds()) < 1
    assert coordinator.data["alarm"] is not None


def test_gas_calibration():
    gas = GasCalibration()
    day = date(2026, 12, 1)
    assert gas.observe(day, 1000.0, 50.0)
    assert not gas.observe(day, 1010.0, 51.0)
    later = day + timedelta(days=7)
    result = gas.verdict(later, 1400.0, 400.0, window=14, min_estimated=20)
    assert result["factor"] == round(400 / 350, 2)
    assert result["days"] == 7
    assert "Faktor 1,14" in result["text"]
    # Too little estimated heat, a meter swap and no reading at all.
    assert gas.verdict(later, 1001.0, 60.0, window=14, min_estimated=20)["factor"] is None
    assert gas.verdict(later, None, 400.0, window=14, min_estimated=20)["factor"] is None
    copy = GasCalibration.from_dict(gas.as_dict())
    assert copy.days == gas.days
    assert gas.verdict(later, 5.0, 400.0, window=14, min_estimated=20)["factor"] is None
    assert gas.days == {}
    assert GasCalibration.from_dict({"days": {"x": [1, 2]}}).days == {}
    # Only the last 31 days are kept.
    for back in range(40):
        gas.observe(day + timedelta(days=back), back, back)
    assert len(gas.days) == 31


def test_cold_me_sentences_exist():
    assert any("kalt" in sentence for sentence in SENTENCES["cold_me"])


@pytest.mark.asyncio
async def test_warm_presses_suggest_higher_comfort(hass, enable_custom_integrations):
    _set_up_test_entities(hass, room_temperature="19.0")
    _, coordinator = await _setup_integration(hass)
    pushes = []

    async def push(message):
        pushes.append(message)

    coordinator._push_room = push
    with _capture_climate_calls(hass):
        await coordinator.async_warm_up()
        assert "heize ich bis" in answer_cold_me(coordinator)
        await coordinator.async_warm_up()
        assert pushes == []
        await coordinator.async_warm_up()
    assert len(pushes) == 1 and "3-mal" in pushes[0]
    with _capture_climate_calls(hass):
        await coordinator.async_warm_up()
    assert len(pushes) == 1  # once in two weeks
    assert len(coordinator.warm_presses) == 4
