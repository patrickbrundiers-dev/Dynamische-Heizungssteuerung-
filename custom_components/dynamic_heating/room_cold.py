"""Kinderzimmer und Feuchte (0.22.0): cold-room verdict, holding, mould floor, CO2.

Part of the room coordinator (``DynamicHeatingCoordinator``); the methods
use its state.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import State
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .const import (
    CO2_AIR_PPM,
    CO2_PUSH_FROM_HOUR,
    CO2_PUSH_TO_HOUR,
    CO2_URGENT_PPM,
    CONF_CO2_ENTITY,
    CONF_HOLD_WHEN_SHORT,
    CONF_HUMIDITY_ENTITY,
    CONF_MOLD_ENTITY,
    CONF_MOLD_FLOOR,
    CONF_ROOM_TEMPERATURE_ENTITY,
    DOMAIN,
    DEFAULT_HOLD_WHEN_SHORT,
    DEFAULT_MOLD_FLOOR,
    MOLD_ALARM_PERCENT,
    MOLD_ALARM_WORDS,
    MOLD_HUMIDITY,
    MOLD_HUMIDITY_RELEASE,
)
from .room_diagnosis import (
    PROBLEMS,
    SHORT_DEMAND,
    SHORT_GAP,
    TEST_VALID_DAYS,
    WINDOW_DAYS,
    ComfortHistory,
    cold_room_verdict,
    replay_history,
)
from .room_util import _LOGGER, _as_float

HOLD = "hold"
MOLD = "mold"
# The comfort history is saved at least this often (seconds).
_SAVE_EVERY = 3600


def mold_alarm(state: str | None) -> bool:
    """Does a mould sensor of another integration warn?"""
    if state is None:
        return False
    text = state.strip().lower()
    if text in ("on", "true"):
        return True
    try:
        return float(text) >= MOLD_ALARM_PERCENT
    except ValueError:
        return any(word in text for word in MOLD_ALARM_WORDS)


def co2_advice(ppm: float | None) -> tuple[str | None, str | None]:
    """(state, German text) for a CO2 reading."""
    if ppm is None:
        return None, None
    value = f"{ppm:.0f} ppm"
    if ppm >= CO2_URGENT_PPM:
        return "urgent", f"Bitte lüften – CO₂ {value}"
    if ppm >= CO2_AIR_PPM:
        return "air", f"Lüften empfohlen – CO₂ {value}"
    return "good", f"Luft gut – CO₂ {value}"


class ColdRoomMixin:
    """Cold-room verdict, holding instead of setback, mould floor and CO2."""

    comfort_history: ComfortHistory
    _cold_at: datetime | None = None
    _cold_saved_at: datetime | None = None
    _mold_humid: bool = False
    _co2_pushed: str | None = None

    def _mold_active(self) -> bool:
        """Humid room (with hysteresis) or a warning mould sensor."""
        humidity = _as_float(self._state(CONF_HUMIDITY_ENTITY))
        if humidity is not None and 0 < humidity <= 100:
            limit = MOLD_HUMIDITY_RELEASE if self._mold_humid else MOLD_HUMIDITY
            self._mold_humid = humidity >= limit
        else:
            self._mold_humid = False
        entity_id = self.config.get(CONF_MOLD_ENTITY)
        state = self.hass.states.get(entity_id) if entity_id else None
        return self._mold_humid or mold_alarm(None if state is None else state.state)

    def _extra_floor(self, comfort: float) -> tuple[float | None, str | None]:
        """Setback floor from holding or mould protection, and which one."""
        floor: float | None = None
        reason: str | None = None
        if self.config.get(CONF_HOLD_WHEN_SHORT, DEFAULT_HOLD_WHEN_SHORT) and (
            self.comfort_history.holding
        ):
            floor, reason = comfort, HOLD
        mold_floor = float(self.config.get(CONF_MOLD_FLOOR) or DEFAULT_MOLD_FLOOR)
        if mold_floor > 0 and self._mold_active():
            value = min(mold_floor, comfort)
            if floor is None or value > floor:
                floor, reason = value, MOLD
        return floor, reason

    @staticmethod
    def _extra_floor_status(status: str, reason: str, floor: float) -> str:
        value = f"{floor:.1f}".replace(".", ",")
        if reason == HOLD:
            return f"{status} – nicht abgesenkt: der Raum holt morgens nicht auf"
        return f"{status} – Schimmelschutz: mindestens {value} °C"

    async def async_seed_comfort_history(self) -> None:
        """The last days' comfort hours from the recorder, once (0.24.0)."""
        room_id = self.config.get(CONF_ROOM_TEMPERATURE_ENTITY)
        today_key = dt_util.as_local(dt_util.utcnow()).date().isoformat()
        if (
            any(key < today_key for key in self.comfort_history.days)
            or not room_id
            or "recorder" not in self.hass.config.components
        ):
            return
        status_id = er.async_get(self.hass).async_get_entity_id(
            "sensor", DOMAIN, f"{self.entry_id}_status"
        )
        if not status_id:
            return
        from homeassistant.components.recorder import get_instance, history

        end = dt_util.utcnow()
        local_end = dt_util.as_local(end)
        start = dt_util.as_utc(
            local_end.replace(hour=0, minute=0, second=0, microsecond=0)
            - timedelta(days=WINDOW_DAYS + 1)
        )
        try:
            states = await get_instance(self.hass).async_add_executor_job(
                history.get_significant_states,
                self.hass,
                start,
                end,
                [status_id, room_id],
                None,
                True,  # include_start_time_state
                False,  # significant_changes_only
                False,  # minimal_response
                False,  # no_attributes: mode, target and demand are attributes
            )
        except Exception:  # noqa: BLE001 - history is a bonus, never fatal
            _LOGGER.debug("Status history not available", exc_info=True)
            return

        def number(value: Any) -> float | None:
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        status = [
            (
                state.last_updated.timestamp(),
                state.attributes.get("mode"),
                number(state.attributes.get("target_temperature")),
                number(state.attributes.get("heat_demand")),
            )
            for state in states.get(status_id, [])
            if isinstance(state, State)
        ]
        rooms = [
            (state.last_changed.timestamp(), value)
            for state in states.get(room_id, [])
            if isinstance(state, State) and (value := number(state.state)) is not None
        ]
        if any(key < today_key for key in self.comfort_history.days):
            return
        today = local_end.date()
        used = replay_history(
            self.comfort_history,
            status,
            rooms,
            start.timestamp(),
            dt_util.as_utc(
                local_end.replace(hour=0, minute=0, second=0, microsecond=0)
            ).timestamp(),
            local_date=lambda moment: dt_util.as_local(
                dt_util.utc_from_timestamp(moment)
            ).date(),
        )
        self.comfort_history.update_holding(today)
        if used:
            judged, short = self.comfort_history.judged(today)
            self._log(
                f"Komfortzeit der letzten Tage aus dem Verlauf: {short} von "
                f"{judged} Tagen zu kalt"
            )
            await self._save_learning()

    def _observe_cold_room(self, result: dict[str, Any]) -> bool:
        """Comfort history, verdict and CO2; True when it should be saved."""
        now = dt_util.utcnow()
        local = dt_util.as_local(now)
        today = local.date()
        hours = (
            0.0
            if self._cold_at is None
            else (now - self._cold_at).total_seconds() / 3600
        )
        self._cold_at = now
        if not 0 < hours <= 0.25:
            hours = 0.0
        demand = result.get("heat_demand")
        room = result.get("room_temperature")
        target = result.get("target_temperature")
        mode = result.get("mode")
        history = self.comfort_history
        if self.enabled:
            history.observe(
                today,
                hours,
                mode=mode,
                room=None if room is None else float(room),
                target=None if target is None else float(target),
                demand=None if demand is None else float(demand),
            )
        was_holding = history.holding
        history.update_holding(today)
        if history.holding != was_holding:
            self._log(
                "Raum holt nicht auf – nachts wird nicht mehr abgesenkt"
                if history.holding
                else "Raum wird wieder warm – Absenkung wieder normal"
            )
        judged, short = history.judged(today)
        short_now = (
            mode == "comfort"
            and room is not None
            and target is not None
            and float(room) < float(target) - SHORT_GAP
            and demand is not None
            and float(demand) >= SHORT_DEMAND
        )
        test = getattr(self, "radiator_test_result", None) or {}
        test_code = test.get("code")
        try:
            test_at = datetime.fromisoformat(test["at"]) if test.get("at") else None
        except (TypeError, ValueError):
            test_at = None
        if test_at is None or now - test_at > timedelta(days=TEST_VALID_DAYS):
            test_code = None
        unusual = result.get("unusual") or {}
        house = self._house()
        curve_short = False
        if house is not None:
            curve = house.heating_curve()
            curve_short = self._room_name() in (curve.get("short_rooms") or [])
        code, text = cold_room_verdict(
            short_days=short,
            judged_days=judged,
            short_now=bool(short_now),
            valve_stuck=bool(result.get("valve_stuck_hot")),
            test_code=test_code,
            test_text=test.get("text"),
            radiator_supply=result.get("radiator_supply"),
            house_supply=result.get("house_supply"),
            unusual_kind=unusual.get("kind"),
            weak_radiators=list(result.get("radiator_balance_weak") or []),
            curve_short=curve_short,
        )
        result["cold_room"] = code
        result["cold_room_text"] = text
        result["cold_room_days"] = {"judged": judged, "short": short}
        result["cold_room_holding"] = history.holding
        result["cold_room_history"] = {
            day: {"comfort_h": round(item[0], 1), "short_h": round(item[1], 1)}
            for day, item in sorted(history.days.items())
        }
        floor, reason = self._extra_floor(
            float(result.get("comfort_temperature") or 0) or 20.0
        )
        result["mold_protection"] = reason == MOLD
        result["mold_floor_active"] = floor if reason == MOLD else None
        self._observe_co2(result, local)
        save = False
        if (
            code in PROBLEMS
            and short >= 2
            and history.push_due(today)
            and CO2_PUSH_FROM_HOUR <= local.hour < CO2_PUSH_TO_HOUR
        ):
            history.pushed = today.isoformat()
            self.hass.async_create_task(
                self._push_room(f"Bleibt seit Tagen zu kalt. {text}")
            )
            save = True
        if self._cold_saved_at is None or (
            now - self._cold_saved_at
        ).total_seconds() >= _SAVE_EVERY:
            self._cold_saved_at = now
            save = True
        return save

    def _observe_co2(self, result: dict[str, Any], local: datetime) -> None:
        """CO2 reading into the airing advice; one push a day when urgent."""
        entity_id = self.config.get(CONF_CO2_ENTITY)
        ppm = _as_float(self.hass.states.get(entity_id)) if entity_id else None
        if ppm is not None and not 200 <= ppm <= 10000:
            ppm = None
        state, text = co2_advice(ppm)
        result["co2"] = None if ppm is None else round(ppm)
        result["co2_advice"] = state
        details = result.get("airing_details")
        if isinstance(details, dict):
            details["co2"] = result["co2"]
            details["co2_advice"] = state
        if state in ("air", "urgent"):
            airing = result.get("airing")
            if not airing or airing == "Nicht nötig":
                result["airing"] = text
            else:
                result["airing"] = f"{airing} · {text}"
        today = local.date().isoformat()
        if (
            state == "urgent"
            and self._co2_pushed != today
            and CO2_PUSH_FROM_HOUR <= local.hour < CO2_PUSH_TO_HOUR
        ):
            self._co2_pushed = today
            self.hass.async_create_task(self._push_room(text))
