"""Quick modes, manual temperatures, schedules, house targets and "Kurz wärmer".

Part of the room coordinator (``DynamicHeatingCoordinator``); the
methods use its state and run exactly as they did inside it.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import State
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from .const import (
    COLD_COMFORT_FROM,
    COLD_COMFORT_FULL,
    COLD_COMFORT_MAX,
    CONF_ACTIVITY_TEMPERATURE,
    CONF_ADDITIONAL_SCHEDULE_ENTITIES,
    CONF_BOOST_DURATION,
    CONF_COLD_COMFORT_BOOST,
    CONF_COMFORT_TEMPERATURE,
    CONF_COZY_DURATION,
    CONF_COZY_TEMPERATURE,
    CONF_FOLLOW_HOUSE_CALENDAR,
    CONF_FORCE_COMFORT_ENTITIES,
    CONF_FORCE_ECO_ENTITIES,
    CONF_HOME_TEMPERATURE,
    CONF_MANUAL_MAX_DURATION,
    CONF_MANUAL_MAX_TEMPERATURE,
    CONF_MAX_PREHEAT_MINUTES,
    CONF_RADIATOR_POWER,
    CONF_SCHEDULE_ENTITY,
    CONF_SCHOOL_FREE_SCHEDULE,
    CONF_SLEEP_TEMPERATURE,
    CONF_WARM_UP_DURATION,
    CONF_WARM_UP_STEP,
    CONF_WINDOW_CHANGE,
    DEFAULT_ACTIVITY_TEMPERATURE,
    DEFAULT_BOOST_DURATION,
    DEFAULT_COLD_COMFORT_BOOST,
    DEFAULT_COMFORT_TEMPERATURE,
    DEFAULT_COZY_DURATION,
    DEFAULT_COZY_TEMPERATURE,
    DEFAULT_FOLLOW_HOUSE_CALENDAR,
    DEFAULT_HOME_TEMPERATURE,
    DEFAULT_MAX_PREHEAT_MINUTES,
    DEFAULT_SLEEP_TEMPERATURE,
    DEFAULT_WARM_UP_DURATION,
    DEFAULT_WARM_UP_STEP,
    DOMAIN,
    HEAT_DEMAND_FULL_GAP,
    HOUSE_AWAY,
    HOUSE_DATA_KEY,
    HOUSE_VACATION,
    QUICK_ACTIVITY,
    QUICK_AUTO,
    QUICK_AWAY,
    QUICK_BOOST,
    QUICK_COMFORT,
    QUICK_COZY,
    QUICK_ECO,
    QUICK_HOME,
    QUICK_LABELS,
    QUICK_MAINTENANCE,
    QUICK_MANUAL,
    QUICK_MORNING_HOUR,
    QUICK_SLEEP,
    QUICK_UNTIL_1H,
    QUICK_UNTIL_3H,
    QUICK_UNTIL_FOREVER,
    QUICK_UNTIL_MORNING,
    RADIATOR_POWER_PER_THERMOSTAT_W,
    WINDOW_CHANGE_DISCARD,
)
from .logic import (
    calculate_lead_minutes,
    match_schedule,
    name_temperature,
    select_schedule,
)
from .model import (
    HOLDS_DOWN_TO_FLOOR,
    heat_load,
)
from .room_util import (
    _as_number,
)


class QuickMixin:
    """Quick modes, manual temperatures, schedules, house targets and "Kurz wärmer".

Part of the room coordinator (``DynamicHeatingCoordinator``); the
methods use its state and run exactly as they did inside it.
"""

    async def async_start_boost(self) -> None:
        """Heat to the boost temperature for the configured duration."""
        self._pending_source = "Boost"
        duration = int(self.config.get(CONF_BOOST_DURATION) or DEFAULT_BOOST_DURATION)
        self.boost_until = dt_util.utcnow() + timedelta(seconds=duration)
        self.quick_mode = QUICK_AUTO
        self.quick_until = None
        await self.async_request_refresh()

    @property
    def current_quick_mode(self) -> str:
        """The quick selection as shown: a running boost wins."""
        return QUICK_BOOST if self.boost_until is not None else self.quick_mode

    async def async_set_quick_mode(self, mode: str, source: str = "Betriebsart") -> None:
        """Pick a mode by hand; it holds until the next schedule switch."""
        self._pending_source = source
        if mode == QUICK_BOOST:
            duration = int(
                self.config.get(CONF_BOOST_DURATION) or DEFAULT_BOOST_DURATION
            )
            self.boost_until = dt_util.utcnow() + timedelta(seconds=duration)
            self.quick_mode = QUICK_AUTO
            self.quick_until = None
        else:
            if mode == QUICK_MANUAL:
                # Picked without a temperature: hold the current target.
                current = (self.data or {}).get("target_temperature")
                self.quick_temperature = float(
                    current
                    if current is not None
                    else self.config.get(
                        CONF_COMFORT_TEMPERATURE, DEFAULT_COMFORT_TEMPERATURE
                    )
                )
            self.boost_until = None
            self.quick_mode = mode
            self.quick_until = (
                None
                if mode == QUICK_AUTO
                else self._cozy_end()
                if mode == QUICK_COZY
                else self._quick_end()
            )
            if (
                mode not in (QUICK_AUTO, QUICK_MAINTENANCE, QUICK_COZY)
                and source != "Push-Meldung"
            ):
                self._record_habit(mode, QUICK_LABELS.get(mode, mode))
        # A tap on the dashboard should act at once, not after the debounce.
        await self.async_refresh()

    async def async_set_manual_temperature(self, temperature: float) -> None:
        """Hold a temperature set by hand for the chosen Betriebsart-Dauer.

        While a window is open the value waits for it to close, or is
        refused when the room drops changes made during airing.
        """
        if (
            (self.data or {}).get("mode") == "window"
            and self.config.get(CONF_WINDOW_CHANGE) == WINDOW_CHANGE_DISCARD
        ):
            raise ServiceValidationError(
                "Das Fenster ist offen – Änderungen beim Lüften werden verworfen."
            )
        self._pending_source = "Raum-Thermostat"
        self.boost_until = None
        self.quick_mode = QUICK_MANUAL
        self.quick_temperature = self._manual_capped(float(temperature))
        self.quick_until = self._manual_until(self._quick_end())
        # A temperature set directly is meant as is (as in Climate Group Helper).
        self.room_offset = 0.0
        value = f"{float(temperature):g}"
        self._record_habit(f"manual:{value}", f"{value.replace('.', ',')} °C")
        await self.async_refresh()


    def _cold_comfort_raise(self, outdoor: float | None) -> float:
        """How much comfort rises in the cold (walls feel colder), 0 = off.

        Nothing above ``COLD_COMFORT_FROM`` outdoors, the full set raise at
        ``COLD_COMFORT_FULL`` and below, evenly in between (0.1 °C steps).
        """
        try:
            raise_by = float(
                self.config.get(CONF_COLD_COMFORT_BOOST, DEFAULT_COLD_COMFORT_BOOST) or 0
            )
        except (TypeError, ValueError):
            return 0.0
        raise_by = max(0.0, min(COLD_COMFORT_MAX, raise_by))
        if not raise_by or outdoor is None:
            return 0.0
        share = (COLD_COMFORT_FROM - float(outdoor)) / (COLD_COMFORT_FROM - COLD_COMFORT_FULL)
        return round(raise_by * max(0.0, min(1.0, share)), 1)


    def _quick_end(self) -> datetime | None:
        """When a mode picked now ends, after the chosen duration."""
        now = dt_util.utcnow()
        if self.quick_duration == QUICK_UNTIL_1H:
            return now + timedelta(hours=1)
        if self.quick_duration == QUICK_UNTIL_3H:
            return now + timedelta(hours=3)
        if self.quick_duration == QUICK_UNTIL_MORNING:
            local = dt_util.as_local(now)
            morning = local.replace(
                hour=QUICK_MORNING_HOUR, minute=0, second=0, microsecond=0
            )
            if morning <= local:
                morning += timedelta(days=1)
            return dt_util.as_utc(morning)
        if self.quick_duration == QUICK_UNTIL_FOREVER:
            return None
        return self._next_event

    def _cozy_end(self) -> datetime:
        """When a "Wohlfühlen" started now ends: its own duration."""
        try:
            seconds = int(
                self.config.get(CONF_COZY_DURATION) or DEFAULT_COZY_DURATION
            )
        except (TypeError, ValueError):
            seconds = DEFAULT_COZY_DURATION
        return dt_util.utcnow() + timedelta(seconds=max(seconds, 60))

    async def async_set_quick_duration(self, duration: str) -> None:
        """Choose how long a hand-picked mode holds; a running one is re-timed."""
        self.quick_duration = duration
        if self.quick_mode not in (QUICK_AUTO, QUICK_COZY):
            self.quick_until = self._quick_end()
        await self.async_refresh()

    async def async_stop_boost(self) -> None:
        """End a running boost early."""
        self.boost_until = None
        await self.async_request_refresh()

    def _quick_target(
        self,
        comfort_temperature: float,
        eco_temperature: float,
        frost_value: object,
        off_temperature: float | None,
        away_temperature: float | None = None,
        max_temperature: float | None = None,
    ) -> tuple[str, str, float] | None:
        """The (mode, status, target) of a hand-picked quick mode, if any."""
        if self.quick_mode != QUICK_AUTO and self.quick_until is not None and (
            dt_util.utcnow() >= self.quick_until
        ):
            self.quick_mode = QUICK_AUTO
            self.quick_until = None
        if self.quick_mode == QUICK_AUTO:
            return None
        if self.quick_until is not None:
            local = dt_util.as_local(self.quick_until)
            days = (local.date() - dt_util.now().date()).days
            day = (
                "" if days <= 0
                else " morgen" if days == 1
                else f" {local.strftime('%d.%m.')}"
            )
            until = f" bis{day} {local.strftime('%H:%M')} Uhr"
        elif self.quick_duration == QUICK_UNTIL_FOREVER:
            until = " (dauerhaft)"
        else:
            until = ""
        if self.quick_mode == QUICK_MANUAL and self.quick_temperature is not None:
            value = f"{self.quick_temperature:g}".replace(".", ",")
            return (
                "quick_manual",
                f"{value} °C von Hand{until}",
                self.quick_temperature,
            )
        if self.quick_mode == QUICK_MAINTENANCE:
            return (
                "quick_maintenance",
                f"Wartung – Ventile voll geöffnet{until}",
                max_temperature if max_temperature is not None else 30.0,
            )
        if self.quick_mode == QUICK_COMFORT:
            return "quick_comfort", f"Komfort von Hand{until}", comfort_temperature
        if self.quick_mode == QUICK_ECO:
            return "quick_eco", f"Eco von Hand{until}", eco_temperature
        if self.quick_mode == QUICK_AWAY:
            away = away_temperature if away_temperature is not None else eco_temperature
            return "quick_away", f"Abwesend von Hand{until}", away
        for mode, label, key, default in (
            (QUICK_SLEEP, "Schlafen", CONF_SLEEP_TEMPERATURE, DEFAULT_SLEEP_TEMPERATURE),
            (QUICK_HOME, "Zuhause", CONF_HOME_TEMPERATURE, DEFAULT_HOME_TEMPERATURE),
            (
                QUICK_ACTIVITY,
                "Aktivität",
                CONF_ACTIVITY_TEMPERATURE,
                DEFAULT_ACTIVITY_TEMPERATURE,
            ),
            (QUICK_COZY, "Wohlfühlen", CONF_COZY_TEMPERATURE, DEFAULT_COZY_TEMPERATURE),
        ):
            if self.quick_mode == mode:
                value = self.config.get(key)
                target = float(value) if value is not None else default
                return f"quick_{mode}", f"{label} von Hand{until}", target
        off = (
            float(frost_value)
            if frost_value is not None
            else off_temperature
            if off_temperature is not None
            else eco_temperature
        )
        return "quick_off", f"Aus von Hand{until}", off

    def _force_target(
        self, comfort_temperature: float, eco_temperature: float
    ) -> tuple[str, str, float] | None:
        """(mode, status, target) while an entity forces comfort or eco.

        Comfort wins over eco. A number at the end of the entity's name is
        the temperature, e.g. "Party 23".
        """
        for key, mode, label, default in (
            (CONF_FORCE_COMFORT_ENTITIES, "force_comfort", "Komfort", comfort_temperature),
            (CONF_FORCE_ECO_ENTITIES, "force_eco", "Eco", eco_temperature),
        ):
            entity_ids = self.config.get(key) or []
            if isinstance(entity_ids, str):
                entity_ids = [entity_ids]
            for entity_id in entity_ids:
                state = self.hass.states.get(entity_id)
                if state is None or state.state not in ("on", "active", "home"):
                    continue
                name = self._friendly_name(entity_id)
                temperature = name_temperature(name)
                return (
                    mode,
                    f"{label} erzwungen – {name}",
                    temperature if temperature is not None else default,
                )
        return None

    def _house_calendar_view(
        self,
    ) -> tuple[str | None, bool, float | None, datetime | None, str | None]:
        """What the house calendar asks of this room right now.

        Returns (schedule to use, comfort time, temperature, end, event name).
        """
        nothing = (None, False, None, None, None)
        if not self.config.get(
            CONF_FOLLOW_HOUSE_CALENDAR, DEFAULT_FOLLOW_HOUSE_CALENDAR
        ):
            return nothing
        house = self.hass.data.get(DOMAIN, {}).get(HOUSE_DATA_KEY)
        overlay = house.calendar_overlay() if house is not None else None
        if overlay is None:
            return nothing
        name, schedule_name, comfort, temperature, end = overlay
        schedule = match_schedule(self.schedule_options(), schedule_name or name)
        return schedule, comfort, temperature, end, name

    def schedule_options(self) -> list[tuple[str, str]]:
        """The room's comfort schedules as (entity_id, name), first = default."""
        ids = [self.config.get(CONF_SCHEDULE_ENTITY)]
        extra = self.config.get(CONF_ADDITIONAL_SCHEDULE_ENTITIES) or []
        if isinstance(extra, str):
            extra = [extra]
        extra = [*extra, self.config.get(CONF_SCHOOL_FREE_SCHEDULE)]
        ids = list(dict.fromkeys([*ids, *extra]))
        return [
            (entity_id, self._friendly_name(entity_id))
            for entity_id in ids
            if entity_id
        ]

    @property
    def active_schedule(self) -> str | None:
        """Entity id of the comfort schedule in use.

        A running house calendar event that names one of the room's
        schedules wins over the "Zeitplan" select.
        """
        options = self.schedule_options()
        if not options:
            return None
        override = self._house_calendar_view()[0]
        if override is not None:
            return override
        return select_schedule(options, self.schedule_choice)

    async def async_set_schedule(self, entity_id: str) -> None:
        """Use another of the room's comfort schedules."""
        self.schedule_choice = entity_id
        self._preheat_event = None
        await self.async_refresh()

    def _adopt_manual_change(self, entity_id: str, state: State) -> float | None:
        """Take a setpoint turned at a valve as quick mode Manuell.

        Returns the room temperature it stands for (calibration offset
        removed), or None when the value can't be read.
        """
        setpoint = self._climate_setpoint(state)
        if setpoint is None:
            return None
        cached = self._calibration.get(entity_id)
        if cached is not None and entity_id not in self._external_fed:
            setpoint -= cached[0]
        temperature = self._manual_capped(round(setpoint * 2) / 2)
        self.boost_until = None
        self.quick_mode = QUICK_MANUAL
        self.quick_temperature = temperature
        self.quick_until = self._manual_until(self._quick_end())
        return temperature

    def _manual_capped(self, temperature: float) -> float:
        """A temperature set by hand, at most the room's cap for hand changes."""
        cap = self.config.get(CONF_MANUAL_MAX_TEMPERATURE)
        if cap is None:
            self._manual_capped_from = None
            return temperature
        cap = float(cap)
        if temperature > cap:
            self._manual_capped_from = temperature
            self._log(
                f"{temperature:g} °C von Hand gewählt – auf {cap:g} °C begrenzt".replace(
                    ".", ","
                )
            )
            return cap
        self._manual_capped_from = None
        return temperature

    def _manual_until(self, until: datetime | None) -> datetime | None:
        """End of a hand change, at most the room's longest hand change."""
        seconds = int(self.config.get(CONF_MANUAL_MAX_DURATION) or 0)
        if seconds <= 0:
            return until
        latest = dt_util.utcnow() + timedelta(seconds=seconds)
        return latest if until is None or until > latest else until


    def _heat_demand(
        self, target: float | None, room_temperature: float | None
    ) -> tuple[int | None, str]:
        """Heat demand of the room in percent and where it comes from."""
        if not self.enabled or target is None or room_temperature is None:
            return (0 if self.enabled else None), "keine Regelung"
        openings = self._valve_openings()
        if openings:
            return round(sum(openings) / len(openings)), "Ventile"
        gap = target - room_temperature
        return round(max(0.0, min(1.0, gap / HEAT_DEMAND_FULL_GAP)) * 100), "geschätzt"

    @property
    def room_name(self) -> str:
        return self._room_name()

    @property
    def radiator_power_w(self) -> int:
        """Output of the room's radiators at full demand (for the heat meter)."""
        configured = int(self.config.get(CONF_RADIATOR_POWER) or 0)
        if configured > 0:
            return configured
        return RADIATOR_POWER_PER_THERMOSTAT_W * max(1, len(self._thermostat_ids()))

    def heat_load(self, outdoor: float) -> dict[str, Any] | None:
        """The room's heat load at ``outdoor`` from the learned model, in kW
        of the configured radiator power; None until the model is ready."""
        if not self.room_model.ready:
            return None
        comfort = _as_number((self.data or {}).get("comfort_temperature"))
        if comfort is None:
            comfort = float(
                self.config.get(CONF_COMFORT_TEMPERATURE, DEFAULT_COMFORT_TEMPERATURE)
            )
        load = heat_load(self.room_model.view(outdoor), comfort, outdoor)
        if load is None:
            return None
        power_kw = self.radiator_power_w / 1000
        return {
            "room": self.room_name,
            "comfort_temperature": comfort,
            "load_kw": round(load.share * power_kw, 2),
            "radiator_kw": round(power_kw, 2),
            "share_percent": round(load.share * 100),
            # A tiny learned loss puts this at −300 °C: no real meaning.
            "holds_comfort_down_to": round(max(load.holds_down_to, HOLDS_DOWN_TO_FLOOR), 1),
            "verdict": load.verdict if self.room_model.trusted else "noch ungenau",
            # Below the trusted mark the figures are still rough.
            "trusted": self.room_model.trusted,
        }

    def _house_target(
        self,
        *,
        comfort_temperature: float,
        eco_temperature: float,
        away_temperature: float | None,
        frost_value: object,
        room_temperature: float,
        outdoor_temperature: float | None,
    ) -> tuple[str, str, float] | None:
        """The (mode, status, target) the house mode asks for, if any.

        Abwesend lowers to the away temperature (else eco). Urlaub holds frost
        protection (else away/eco) and heats up in time for the return.
        """
        house = self.hass.data.get(DOMAIN, {}).get(HOUSE_DATA_KEY)
        if house is None:
            return None
        setback = away_temperature if away_temperature is not None else eco_temperature
        if house.mode == HOUSE_AWAY:
            return "house_away", "Haus: Abwesend – abgesenkt", setback
        if house.mode != HOUSE_VACATION:
            return None
        until = house.vacation_until
        if until is not None:
            lead = calculate_lead_minutes(
                room_temperature,
                comfort_temperature,
                self.effective_heating_rate,
                outdoor_temperature,
                int(self.config.get(CONF_MAX_PREHEAT_MINUTES, DEFAULT_MAX_PREHEAT_MINUTES)),
            )
            end = dt_util.as_local(until).strftime("%d.%m. %H:%M")
            if dt_util.utcnow() >= until - timedelta(minutes=lead):
                return (
                    "house_return",
                    f"Rückkehr aus dem Urlaub am {end} Uhr – vorgeheizt",
                    comfort_temperature,
                )
            status = f"Urlaub bis {end} Uhr"
        else:
            status = "Urlaub"
        target = float(frost_value) if frost_value is not None else setback
        return "house_vacation", status, target


    async def async_warm_up(self) -> None:
        """Kurz wärmer: the current target plus a little, for a while.

        Pressed again while it runs, it adds once more (up to three steps)
        and starts the time again; then the room returns to automatic.
        """
        step = float(self.config.get(CONF_WARM_UP_STEP) or DEFAULT_WARM_UP_STEP)
        seconds = int(
            self.config.get(CONF_WARM_UP_DURATION) or DEFAULT_WARM_UP_DURATION
        )
        data = self.data or {}
        base = data.get("target_temperature")
        if base is None:
            base = self.config.get(CONF_COMFORT_TEMPERATURE, DEFAULT_COMFORT_TEMPERATURE)
        if (
            self._warm_up_base is not None
            and self.quick_mode == QUICK_MANUAL
            and self.quick_until is not None
            and self.quick_until == self._warm_up_until
        ):
            steps = min(self._warm_up_steps + 1, 3)
            base = self._warm_up_base
        else:
            steps = 1
            self._warm_up_base = float(base)
        self._warm_up_steps = steps
        self._pending_source = "Kurz wärmer"
        self.boost_until = None
        self.quick_mode = QUICK_MANUAL
        self.quick_temperature = round(float(base) + step * steps, 1)
        self.quick_until = dt_util.utcnow() + timedelta(seconds=seconds)
        self._warm_up_until = self.quick_until
        suggestion = self._note_warm_press()
        await self._save_learning()
        if suggestion is not None:
            await self._push_room(suggestion)
        await self.async_refresh()
