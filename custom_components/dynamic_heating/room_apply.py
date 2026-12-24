"""Writing targets to the valves: setpoints, calibration, guards and the heating watchdog.

Part of the room coordinator (``DynamicHeatingCoordinator``); the
methods use its state and run exactly as they did inside it.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any

from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .const import (
    CALIBRATION_INTERVAL_SECONDS,
    CONF_AGGRESSIVE_OFFSET,
    CONF_AGGRESSIVE_RANGE,
    CONF_CALIBRATION,
    CONF_EXTERNAL_TEMPERATURE,
    CONF_FULL_OPEN_BELOW,
    CONF_HYSTERESIS,
    CONF_LOCK_VALVES,
    CONF_SYNC_MANUAL_CHANGE,
    CONF_WINDOW_CHANGE,
    DEFAULT_AGGRESSIVE_OFFSET,
    DEFAULT_HYSTERESIS,
    DEFAULT_SYNC_MANUAL_CHANGE,
    HEATING_WATCHDOG_GAP,
    HEATING_WATCHDOG_MIN_RISE,
    HEATING_WATCHDOG_SECONDS,
    MAX_CALIBRATION_OFFSET,
    QUICK_MANUAL,
    SETPOINT_RESEND_SECONDS,
    VALVE_NO_RESPONSE_RESEND_SECONDS,
    WINDOW_CHANGE_DISCARD,
)
from .logic import (
    aggressive_setpoint,
    apply_hysteresis,
    calibration_offset,
    full_open_needed,
)
from .radiator import (
    SUPPLY_COLD,
    SUPPLY_WARM,
)
from .room_util import (
    _LOGGER,
    _as_number,
    _WrittenSetpoint,
)


class ApplyMixin:
    """Writing targets to the valves: setpoints, calibration, guards and the heating watchdog.

Part of the room coordinator (``DynamicHeatingCoordinator``); the
methods use its state and run exactly as they did inside it.
"""

    async def _write_setpoint(
        self, entity_id: str, state: State, target: float, now: datetime
    ) -> bool:
        """Send ``target`` unless the thermostat already has it; False on error."""
        target = round(target, 1)
        written = self._written.get(entity_id)
        resend = (
            VALVE_NO_RESPONSE_RESEND_SECONDS
            if entity_id in self._divergence
            else SETPOINT_RESEND_SECONDS
        )
        if (
            written is not None
            and written.target == target
            and (now - written.at).total_seconds() < resend
        ):
            return True
        current = self._climate_setpoint(state)
        if current is not None and abs(current - target) < 0.2:
            # Already there (e.g. after a restart): remember it as confirmed,
            # otherwise a later turn of the knob would not count as manual
            # and the next cycle would silently set the valve back.
            if written is None or written.target != target:
                self._written[entity_id] = _WrittenSetpoint(target, now, confirmed=True)
            return True
        await self._pace()
        try:
            await self.hass.services.async_call(
                "climate",
                "set_temperature",
                {"entity_id": entity_id, "temperature": target},
                blocking=True,
            )
        except HomeAssistantError as err:
            # Keep the coordinator healthy and retry on the next update.
            _LOGGER.warning(
                "Could not set target temperature %.1f for %s: %s",
                target,
                entity_id,
                err,
            )
            return False
        self._written[entity_id] = _WrittenSetpoint(target, now)
        return True

    def _calibrated(
        self,
        entity_id: str,
        state: State,
        target: float,
        room_temperature: float,
        now: datetime,
    ) -> float:
        """Shift ``target`` by the valve's measurement error, if enabled."""
        if (
            not self.config.get(CONF_CALIBRATION)
            or entity_id in self._external_fed
            or (
                self.config.get(CONF_EXTERNAL_TEMPERATURE)
                and self._external_temperature_entities(entity_id) is not None
            )
        ):
            # A thermostat fed with the room temperature needs no offset, also
            # in the moments after a restart before it is fed again: an offset
            # from its own sensor would be written and taken back right away.
            return target
        cached = self._calibration.get(entity_id)
        if self._room_fallback:
            # The room value is derived from the valves themselves, so a new
            # offset would be meaningless; keep the last one.
            return target + (0.0 if cached is None else cached[0])
        if cached is None or (
            (now - cached[1]).total_seconds() >= CALIBRATION_INTERVAL_SECONDS
        ):
            try:
                valve_temperature = float(state.attributes.get("current_temperature"))
            except (TypeError, ValueError):
                valve_temperature = None
            if valve_temperature is None or not math.isfinite(valve_temperature):
                # Without the valve's reading, use the plain target.
                self._calibration.pop(entity_id, None)
                return target
            offset = calibration_offset(
                room_temperature, valve_temperature, MAX_CALIBRATION_OFFSET
            )
            hysteresis = float(
                self.config.get(CONF_HYSTERESIS, DEFAULT_HYSTERESIS) or 0
            )
            cached = (
                apply_hysteresis(
                    None if cached is None else cached[0], offset, hysteresis
                ),
                now,
            )
            self._calibration[entity_id] = cached
        return target + cached[0]


    async def _apply_target(
        self,
        decision_mode: str,
        target: float,
        room_temperature: float,
        result: dict[str, Any],
    ) -> None:
        """Write the decision to every thermostat of the room."""
        override_key = (decision_mode, round(target, 1))
        if self._manual_override is not None and self._manual_override != override_key:
            # The decision moved on: resume control and write the new target.
            self._manual_override = None
            self._written.clear()

        states = {
            entity_id: self.hass.states.get(entity_id)
            for entity_id in self._thermostat_ids()
        }
        available = {
            entity_id: state
            for entity_id, state in states.items()
            if self._valid(state)
        }
        unavailable = [entity_id for entity_id in states if entity_id not in available]
        result["unavailable_thermostats"] = unavailable
        for entity_id in unavailable:
            # After a dropout (Zigbee, restart) the thermostat may come back with
            # another setpoint. That is not a manual change: forget what was
            # written so the target is sent again once it is reachable.
            self._written.pop(entity_id, None)

        skipped = self._effective_skipped(available)
        now = dt_util.utcnow()
        for entity_id in list(self._skip_closed):
            if entity_id not in skipped:
                # Back in the room: send the normal target again.
                self._skip_closed.discard(entity_id)
                self._written.pop(entity_id, None)
        for entity_id in skipped:
            state = available[entity_id]
            if entity_id in self._skip_closed or state.state == "off":
                continue
            minimum = _as_number(state.attributes.get("min_temp"))
            if minimum is not None and await self._write_setpoint(
                entity_id, state, minimum, now
            ):
                self._skip_closed.add(entity_id)
        result["skipped_valves"] = sorted(skipped)
        available = {
            entity_id: state
            for entity_id, state in available.items()
            if entity_id not in skipped
        }

        sync_manual = self.config.get(
            CONF_SYNC_MANUAL_CHANGE, DEFAULT_SYNC_MANUAL_CHANGE
        )
        lock = bool(self.config.get(CONF_LOCK_VALVES))
        if self._manual_override is None:
            for entity_id, state in available.items():
                if not self._changed_manually(entity_id, state):
                    continue
                if decision_mode == "window" and not lock:
                    # Turned while a window is open: never heat now; keep the
                    # value for when the window is closed, or drop it.
                    self._written.pop(entity_id, None)
                    turned = self._climate_setpoint(state)
                    if self.config.get(CONF_WINDOW_CHANGE) == WINDOW_CHANGE_DISCARD:
                        result["window_change"] = "discarded"
                        result["status"] = (
                            f"{result['status']} – Änderung am Ventil verworfen"
                        )
                        self._log(
                            f"{self._friendly_name(entity_id)} bei offenem Fenster "
                            "verstellt – verworfen"
                        )
                        continue
                    manual = self._adopt_manual_change(entity_id, state)
                    if manual is not None:
                        value = f"{manual:g}".replace(".", ",")
                        self._pending_source = f"Ventil {self._friendly_name(entity_id)}"
                        result["window_change"] = "kept"
                        result["quick_mode"] = QUICK_MANUAL
                        result["status"] = (
                            f"{result['status']} – {value} °C gemerkt, gilt nach "
                            "dem Schließen"
                        )
                        _LOGGER.info(
                            "Setpoint of %s turned to %s while a window is open; "
                            "holding %.1f °C once it is closed",
                            entity_id,
                            turned,
                            manual,
                        )
                    break
                if lock:
                    # Set back below: forget the write so it is sent again.
                    _LOGGER.info(
                        "Setpoint of %s turned to %s; locked, setting it back",
                        entity_id,
                        state.attributes.get("temperature"),
                    )
                    self._written.pop(entity_id, None)
                    result["valve_reset"] = entity_id
                    continue
                manual = (
                    self._adopt_manual_change(entity_id, state)
                    if sync_manual and decision_mode != "maintenance"
                    else None
                )
                if manual is not None:
                    self._pending_source = f"Ventil {self._friendly_name(entity_id)}"
                    # The whole room follows the valve that was turned.
                    _LOGGER.info(
                        "Setpoint of %s turned to %s; holding %.1f °C in the room",
                        entity_id,
                        state.attributes.get("temperature"),
                        manual,
                    )
                    self._written.clear()
                    # The knob may still be turning: its value counts as
                    # confirmed, so the next click is taken over as well
                    # instead of being set back to this intermediate value.
                    turned = self._climate_setpoint(state)
                    if turned is not None:
                        self._written[entity_id] = _WrittenSetpoint(
                            round(turned, 1), now, confirmed=True
                        )
                    decision_mode, target = "quick_manual", manual
                    value = f"{manual:g}".replace(".", ",")
                    result["mode"] = decision_mode
                    result["target_temperature"] = manual
                    result["quick_mode"] = QUICK_MANUAL
                    result["quick_until"] = (
                        self.quick_until.isoformat() if self.quick_until else None
                    )
                    result["status"] = result["decision_status"] = (
                        f"{value} °C am Thermostat eingestellt"
                    )
                    if self._manual_capped_from is not None:
                        turned_text = f"{self._manual_capped_from:g}".replace(".", ",")
                        result["status"] = result["decision_status"] = (
                            f"{turned_text} °C gedreht – auf {value} °C begrenzt"
                        )
                else:
                    self._manual_override = override_key
                    _LOGGER.info(
                        "Setpoint of %s changed manually to %s; pausing control",
                        entity_id,
                        state.attributes.get("temperature"),
                    )
                break
        if self._manual_override is not None:
            result["manual_override"] = True
            result["status"] = (
                "Manuell übersteuert – Regelung pausiert bis zum "
                "nächsten Moduswechsel"
            )
            self._divergent_since.clear()
            self._divergence = {}
            self._stuck_hot = {}
            return

        active = {
            entity_id: state
            for entity_id, state in available.items()
            if state.state != "off"
        }
        if not active:
            result["status"] = "Thermostat ausgeschaltet – keine Sollwertänderung"
            return

        await self._fix_valve_states(active, now)
        result["valve_own_state"] = dict(self._valve_own_state)
        failed = False
        # Outside the heating season the valve stays at its minimum, and
        # maintenance opens it fully: neither is calibrated or pushed.
        calibrate = decision_mode not in ("season_off", "outdoor_warm", "maintenance")
        sent = target
        band = self.config.get(CONF_AGGRESSIVE_RANGE)
        if calibrate and band is not None:
            sent = aggressive_setpoint(
                target,
                room_temperature,
                float(band),
                float(
                    self.config.get(CONF_AGGRESSIVE_OFFSET)
                    or DEFAULT_AGGRESSIVE_OFFSET
                ),
            )
            result["aggressive_setpoint"] = sent
        below = self.config.get(CONF_FULL_OPEN_BELOW)
        full_open = calibrate and full_open_needed(
            target, room_temperature, None if below is None else float(below)
        )
        result["full_open"] = full_open
        setpoints: dict[str, float] = {}
        for entity_id, state in active.items():
            if full_open:
                setpoint = self._valve_maximum(state)
                setpoints[entity_id] = setpoint
                if not await self._write_setpoint(entity_id, state, setpoint, now):
                    failed = True
                continue
            setpoint = self._fit_to_thermostat(
                self._calibrated(entity_id, state, sent, room_temperature, now)
                + self.valve_offsets.get(entity_id, 0.0)
                if calibrate
                else sent,
                state,
            )
            setpoints[entity_id] = setpoint
            if not await self._write_setpoint(entity_id, state, setpoint, now):
                failed = True
        result["thermostat_setpoints"] = setpoints
        if full_open and not failed:
            result["status"] = f"{result['status']} – Ventile ganz offen"
        self._track_divergence(active, now)
        result["valve_divergence"] = dict(self._divergence)
        result["valve_stuck_hot"] = {
            self._friendly_name(entity_id): value
            for entity_id, value in self._stuck_hot.items()
        }
        if failed:
            result["control_error"] = True
            result["status"] = (
                "Thermostat konnte Sollwert nicht übernehmen – "
                "erneuter Versuch beim nächsten Update"
            )
        elif unavailable:
            result["status"] = (
                f"{result['status']} – {len(unavailable)} Thermostat(e) "
                "nicht verfügbar"
            )


    def _update_heating_watchdog(
        self, target: float | None, room_temperature: float, *, watch: bool
    ) -> None:
        """Flag a room that stays well below its target without warming up.

        The room is judged every two hours: it has to warm up by the minimum
        rise in that time. Rising in small steps does not start the clock
        again, so a room creeping up 0.1 °C an hour is caught too.
        """
        now = dt_util.utcnow()
        last = self.data if isinstance(self.data, dict) else {}
        # While the boiler delivers nothing (the whole house, or the usual
        # night pause without a warm radiator here) the room cannot warm up;
        # the house tells about the boiler itself.
        boiler_off = last.get("radiator_supply") != SUPPLY_WARM and (
            last.get("house_supply") == SUPPLY_COLD
            or bool(last.get("supply_usually_off"))
        )
        if (
            not watch
            or boiler_off
            or target is None
            or target - room_temperature < HEATING_WATCHDOG_GAP
        ):
            self._shortfall_since = None
            self._shortfall_temperature = None
            self.heating_problem = False
            self.heating_problem_detail = None
            return
        if self._shortfall_since is None or self._shortfall_temperature is None:
            self._shortfall_since = now
            self._shortfall_temperature = room_temperature
            return
        rise = room_temperature - self._shortfall_temperature
        if rise >= HEATING_WATCHDOG_MIN_RISE:
            # Warming up as it should: judge the next two hours from here.
            self._shortfall_since = now
            self._shortfall_temperature = room_temperature
            self.heating_problem = False
            self.heating_problem_detail = None
            return
        if (now - self._shortfall_since).total_seconds() < HEATING_WATCHDOG_SECONDS:
            return
        if not self.heating_problem:
            _LOGGER.warning(
                "Room stays at %.1f °C, well below its target of %.1f °C, "
                "without warming up",
                room_temperature,
                target,
            )
        self.heating_problem = True
        hours = (now - self._shortfall_since).total_seconds() / 3600
        self.heating_problem_detail = (
            f"{room_temperature:.1f} statt {target:.1f} °C, in {hours:.0f} h "
            f"nur {max(rise, 0.0):.1f} °C wärmer"
        ).replace(".", ",")
