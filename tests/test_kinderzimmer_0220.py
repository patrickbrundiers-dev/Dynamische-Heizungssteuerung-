"""0.22.0: Kinderzimmer und Feuchte (cold-room verdict, holding, mould floor, CO2)."""

from datetime import date, timedelta

import pytest
from homeassistant.util import dt as dt_util
from test_home_assistant_sandbox import (
    _capture_climate_calls,
    _set_up_test_entities,
    _setup_integration,
)

from custom_components.dynamic_heating.room_cold import co2_advice, mold_alarm
from custom_components.dynamic_heating.room_diagnosis import (
    FLOW_TOO_LOW,
    HEAT_LOSS,
    NO_RESPONSE,
    NO_SUPPLY,
    OK,
    RADIATOR_COLD,
    RADIATOR_WEAK,
    UNKNOWN,
    ComfortHistory,
    cold_room_verdict,
)
from custom_components.dynamic_heating.room_why import why_checks

DAY = date(2026, 12, 24)


def _day(history: ComfortHistory, day: date, short: bool) -> None:
    for _ in range(8):  # 2 hours of comfort in 15-minute steps
        history.observe(
            day, 0.25, mode="comfort", room=17.0 if short else 19.9,
            target=20.0, demand=100.0,
        )


def test_comfort_history_starts_and_ends_holding():
    history = ComfortHistory()
    for back in (1, 2):
        _day(history, DAY - timedelta(days=back), short=True)
    assert history.judged(DAY) == (2, 2)
    assert not history.update_holding(DAY)
    _day(history, DAY - timedelta(days=3), short=True)
    assert history.update_holding(DAY)
    # Two warm days are not enough while three of five were short ...
    later = DAY + timedelta(days=2)
    _day(history, DAY, short=False)
    _day(history, DAY + timedelta(days=1), short=False)
    assert history.judged(later) == (5, 3)
    assert history.update_holding(later)
    # ... four warm days of five end it.
    _day(history, later, short=False)
    _day(history, later + timedelta(days=1), short=False)
    assert history.judged(later + timedelta(days=2))[1] == 1
    assert not history.update_holding(later + timedelta(days=2))
    # Survives a save; other modes, eco hours and low demand never count.
    copy = ComfortHistory.from_dict(history.as_dict())
    assert copy.days == history.days and copy.holding is False
    history.observe(DAY, 1.0, mode="eco", room=15.0, target=20.0, demand=100.0)
    history.observe(DAY, 1.0, mode="comfort", room=15.0, target=20.0, demand=50.0)
    assert history.days[DAY.isoformat()][1] == 0.0
    assert ComfortHistory.from_dict("junk").days == {}


def test_old_days_are_dropped():
    history = ComfortHistory()
    _day(history, DAY - timedelta(days=30), short=True)
    _day(history, DAY, short=True)
    assert list(history.days) == [DAY.isoformat()]


def _verdict(**kwargs):
    base = {
        "short_days": 3, "judged_days": 5, "short_now": False, "valve_stuck": False,
        "test_code": None, "test_text": None, "radiator_supply": None,
        "house_supply": None, "unusual_kind": None, "weak_radiators": [],
        "curve_short": False,
    }
    return cold_room_verdict(**(base | kwargs))[0]


def test_cold_room_verdict_order():
    assert _verdict(short_days=0, judged_days=0) == UNKNOWN
    assert _verdict(short_days=1) == OK
    assert _verdict(valve_stuck=True, short_days=0) == NO_RESPONSE
    assert _verdict(test_code="cold", test_text="kalt") == RADIATOR_COLD
    assert _verdict(house_supply="cold") == NO_SUPPLY
    assert _verdict(radiator_supply="cold") == RADIATOR_COLD
    assert _verdict(weak_radiators=["Fenster"]) == RADIATOR_WEAK
    assert _verdict(unusual_kind="loss") == HEAT_LOSS
    assert _verdict(test_code="warm_room_cold") == HEAT_LOSS
    assert _verdict(unusual_kind="heat") == RADIATOR_COLD
    assert _verdict() == FLOW_TOO_LOW
    code, text = cold_room_verdict(
        short_days=0, judged_days=1, short_now=True, valve_stuck=False,
        test_code=None, test_text=None, radiator_supply=None, house_supply=None,
        unusual_kind=None, weak_radiators=[], curve_short=True,
    )
    assert code == FLOW_TOO_LOW and "Heizkurve" in text


def test_mold_alarm_and_co2_advice():
    assert mold_alarm("on") and mold_alarm("Erhöht") and mold_alarm("high")
    assert mold_alarm("75") and not mold_alarm("40")
    assert not mold_alarm("niedrig") and not mold_alarm(None) and not mold_alarm("off")
    assert co2_advice(None) == (None, None)
    assert co2_advice(650)[0] == "good"
    assert co2_advice(1100) == ("air", "Lüften empfohlen – CO₂ 1100 ppm")
    assert co2_advice(1500)[0] == "urgent"


async def _eco_room(hass):
    _set_up_test_entities(hass, room_temperature="19.0")
    _, coordinator = await _setup_integration(hass)
    hass.states.async_set(
        "schedule.living_room_comfort", "off",
        {"next_event": (dt_util.now() + timedelta(hours=10)).isoformat()},
    )
    with _capture_climate_calls(hass):
        coordinator.enabled = True
        await coordinator.async_refresh()
    assert coordinator.data["mode"] == "eco"
    assert coordinator.data["target_temperature"] == 18.0
    return coordinator


@pytest.mark.asyncio
async def test_holding_keeps_comfort_at_night(hass, enable_custom_integrations):
    coordinator = await _eco_room(hass)
    today = dt_util.now().date()
    for back in (1, 2, 3):
        _day(coordinator.comfort_history, today - timedelta(days=back), short=True)
    # Off by default: the history alone changes nothing but the verdict.
    with _capture_climate_calls(hass):
        await coordinator.async_refresh()
    assert coordinator.data["target_temperature"] == 18.0
    assert coordinator.data["cold_room_holding"] is True
    assert coordinator.data["cold_room"] == FLOW_TOO_LOW
    coordinator.config["hold_when_short"] = True
    with _capture_climate_calls(hass):
        await coordinator.async_refresh()
    comfort = coordinator.data["comfort_temperature"]
    assert coordinator.data["target_temperature"] == comfort
    assert "holt morgens nicht auf" in coordinator.data["status"]
    why = why_checks(coordinator.data, True)
    assert any(check["name"] == "Nachtabsenkung" for check in why["checks"])
    # The history is part of what is saved.
    saved = {}

    async def save(data):
        saved.update(data)

    coordinator._store.async_save = save
    await coordinator._save_learning()
    assert saved["comfort_history"]["holding"] is True


@pytest.mark.asyncio
async def test_mold_floor_from_humidity(hass, enable_custom_integrations):
    coordinator = await _eco_room(hass)
    hass.states.async_set("sensor.kid_humidity", "67", {"unit_of_measurement": "%"})
    coordinator.config["humidity_entity"] = "sensor.kid_humidity"
    coordinator.config["mold_floor"] = 19.0
    with _capture_climate_calls(hass):
        await coordinator.async_refresh()
    assert coordinator.data["target_temperature"] == 19.0
    assert coordinator.data["mold_protection"] is True
    assert "Schimmelschutz: mindestens 19,0 °C" in coordinator.data["status"]
    # Hysteresis: 62 % still humid, 59 % dry again.
    hass.states.async_set("sensor.kid_humidity", "62", {"unit_of_measurement": "%"})
    with _capture_climate_calls(hass):
        await coordinator.async_refresh()
    assert coordinator.data["target_temperature"] == 19.0
    hass.states.async_set("sensor.kid_humidity", "59", {"unit_of_measurement": "%"})
    with _capture_climate_calls(hass):
        await coordinator.async_refresh()
    assert coordinator.data["target_temperature"] == 18.0
    # A warning mould sensor of another integration works as well.
    hass.states.async_set("sensor.kid_mold", "erhöht")
    coordinator.config["mold_entity"] = "sensor.kid_mold"
    with _capture_climate_calls(hass):
        await coordinator.async_refresh()
    assert coordinator.data["target_temperature"] == 19.0


@pytest.mark.asyncio
async def test_co2_in_airing_advice(hass, enable_custom_integrations):
    coordinator = await _eco_room(hass)
    hass.states.async_set("sensor.bed_co2", "1250", {"unit_of_measurement": "ppm"})
    coordinator.config["co2_entity"] = "sensor.bed_co2"
    with _capture_climate_calls(hass):
        await coordinator.async_refresh()
    assert coordinator.data["co2"] == 1250
    assert coordinator.data["co2_advice"] == "air"
    assert "CO₂ 1250 ppm" in coordinator.data["airing"]
    state = hass.states.get("sensor.dynamische_heizungssteuerung_kalter_raum")
    assert state is not None
    assert state.attributes["co2"] == 1250


def test_replay_history_fills_past_days():
    from custom_components.dynamic_heating.room_diagnosis import replay_history

    history = ComfortHistory()
    base = 1_766_000_000.0  # any moment; days are counted from it
    day = 86400.0

    def local_date(moment):
        return DAY - timedelta(days=int((base + 5 * day - moment) // day) + 1)

    status, rooms = [], []
    for back in range(5):
        start = base + back * day
        status.append((start, "comfort", 20.0, 100.0))
        status.append((start + 3 * 3600, "eco", 18.0, 0.0))
        rooms.append((start, 17.0))
    used = replay_history(
        history, status, rooms, base, base + 5 * day, local_date=local_date
    )
    assert used == 5 * 12  # three hours of comfort a day, 15-minute steps
    assert history.update_holding(DAY)
    assert history.judged(DAY) == (5, 5)


@pytest.mark.asyncio
async def test_seed_comfort_history_without_recorder(hass, enable_custom_integrations):
    _set_up_test_entities(hass, room_temperature="19.0")
    _, coordinator = await _setup_integration(hass)
    # No recorder in the sandbox: nothing happens, nothing breaks.
    await coordinator.async_seed_comfort_history()
    assert not any(
        key < dt_util.now().date().isoformat() for key in coordinator.comfort_history.days
    )


@pytest.mark.asyncio
async def test_seed_comfort_history_with_recorder(
    recorder_mock, hass, enable_custom_integrations
):
    _set_up_test_entities(hass, room_temperature="19.0")
    _, coordinator = await _setup_integration(hass)
    # An empty recorder: the seed runs through and leaves no past days.
    await coordinator.async_seed_comfort_history()
    assert not any(
        key < dt_util.now().date().isoformat() for key in coordinator.comfort_history.days
    )


@pytest.mark.asyncio
async def test_seed_comfort_history_reads_attributes(
    recorder_mock, hass, enable_custom_integrations, monkeypatch
):
    from homeassistant.components.recorder import history

    _set_up_test_entities(hass, room_temperature="19.0")
    _, coordinator = await _setup_integration(hass)
    calls: list = []

    def fake(*args, **kwargs):
        calls.append(args)
        return {}

    monkeypatch.setattr(history, "get_significant_states", fake)
    await coordinator.async_seed_comfort_history()
    assert calls
    # mode, target and demand live in the attributes: they must be read.
    assert calls[0][8] is False
