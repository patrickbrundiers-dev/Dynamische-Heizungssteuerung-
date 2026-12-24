"""House-wide mode (Zuhause, Abwesend, Urlaub) shared by all rooms."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import (
    async_call_later,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .battery import describe_days
from .const import (
    BATTERY_BUNDLE_DAYS,
    BEDTIME_SENSOR_SECONDS,
    CONF_BED_SENSORS,
    CONF_GAS_ENTITY,
    CONF_GAS_KWH_PER_M3,
    DEFAULT_GAS_KWH_PER_M3,
    GAS_MIN_ESTIMATED_KWH,
    GAS_WINDOW_DAYS,
    HEAT_TODAY_SECONDS,
    CONF_HEATING_LIMIT_TEMPERATURE,
    CONF_OUTDOOR_TEMPERATURE_ENTITY,
    CONF_WEATHER_ENTITY,
    HEAT_PRICE_DEFAULT,
    WEEK_AHEAD_DAYS,
    BATTERY_NOTIFY_DAYS,
    BATTERY_NOTIFY_INTERVAL_DAYS,
    HEAT_LOAD_OUTDOOR,
    CALENDAR_TEMPERATURE_KEY,
    CONF_HOUSE_CALENDAR,
    HOUSE_CALENDAR_COMFORT_KEYS,
    HOUSE_CALENDAR_SCHEDULE_KEYS,
    SCHEDULE_TEMPERATURE_ATTRIBUTE,
    CONF_NOTIFY_SERVICE,
    DOMAIN,
    REPORT_HOUR,
    REPORT_WEEKDAY,
    HOUSE_AWAY,
    HOUSE_HOME,
    HOUSE_MODES,
    HOUSE_VACATION,
    LEVELS,
    QUICK_AUTO,
    QUICK_COZY,
    QUICK_MORNING_HOUR,
    QUICK_SLEEP,
)
from .house_insights import (
    BALANCE_SUGGEST_DIFFERENCE,
    CYCLE_DEMAND,
    CycleWatch,
    FlowStats,
    GasCalibration,
    RoomRate,
    balance_point,
    week_ahead,
    week_ahead_text,
)
from .pending_push import hold_if_missing
from .routine import Bedtime, bedtime_night, bedtime_text
from .radiator import (
    SUPPLY_COLD,
    SUPPLY_VERSION,
    SUPPLY_WARM,
    SupplyProfile,
    house_supply,
)
from .logic import (
    calendar_temperature,
    description_value,
    is_on_word,
    schedule_comfort_temperature,
)

_LOGGER = logging.getLogger(__name__)

# The boiler has to stay cold this long before the house says so.
SUPPLY_NOTIFY_AFTER = timedelta(minutes=60)
# No push about the boiler at night: a pause then is common and a push would
# only wake someone; still cold in the morning, it is told then.
SUPPLY_QUIET_FROM = 22
SUPPLY_QUIET_UNTIL = 7

if TYPE_CHECKING:
    from .coordinator import DynamicHeatingCoordinator


class HouseManager:
    """Holds the house mode and the end of a vacation for every room."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.mode = HOUSE_HOME
        self.vacation_until: datetime | None = None
        self._store = Store(hass, 1, f"{DOMAIN}_house")
        self._listeners: list[Callable[[], None]] = []
        self._unsubs: list[Callable[[], None]] = []
        # When the central heating delivers, learned from all rooms together
        # (there is one boiler for the whole house; persisted).
        self.supply = SupplyProfile()
        self.supply_state: str | None = None
        self._supply_at: datetime | None = None
        self._cold_since: datetime | None = None
        self._cold_sent = False
        # Local day of the last battery push (persisted).
        self.battery_notified: str | None = None
        # Temperature levels for schedule blocks ("stufe: abend", persisted).
        self.levels: dict[str, float] = {key: item[1] for key, item in LEVELS.items()}
        # 0.18.0 (persisted): heating curve statistics, heating phases,
        # bundled holding (switch) and the price of a kWh of heat.
        self.flow = FlowStats()
        self.cycles = CycleWatch()
        self.gas = GasCalibration()
        self.bundle_holding = False
        self.heat_price = HEAT_PRICE_DEFAULT
        # 0.21.0 (persisted): "Heute heizen" until, the learned bedtime, the
        # switch "Gute Nacht automatisch" and the last evening of a Gute Nacht.
        self.heat_today_until: datetime | None = None
        self.bedtime = Bedtime()
        self.auto_good_night = False
        self.good_night_evening: str | None = None
        self._insights_at: datetime | None = None
        self._insights_saved_at: datetime | None = None
        # Daily mean outdoor temperatures from the recorder (day ISO -> °C)
        # and the week ahead, both refreshed now and then (runtime only).
        self.outdoor_means: dict[str, float] = {}
        self._outdoor_means_at: datetime | None = None
        self.week: dict[str, Any] | None = None
        self._week_at: datetime | None = None

    def rooms(self) -> list[DynamicHeatingCoordinator]:
        """All rooms that are set up right now."""
        from .coordinator import DynamicHeatingCoordinator

        return [
            value
            for value in self.hass.data.get(DOMAIN, {}).values()
            if isinstance(value, DynamicHeatingCoordinator)
        ]

    async def async_load(self) -> None:
        """Restore mode and vacation end, then watch for the vacation to end."""
        stored = await self._store.async_load()
        if isinstance(stored, dict):
            if stored.get("mode") in HOUSE_MODES:
                self.mode = stored["mode"]
            raw = stored.get("vacation_until")
            parsed = dt_util.parse_datetime(raw) if isinstance(raw, str) else None
            self.vacation_until = dt_util.as_utc(parsed) if parsed else None
            raw_notified = stored.get("battery_notified")
            self.battery_notified = raw_notified if isinstance(raw_notified, str) else None
            raw_levels = stored.get("levels")
            if isinstance(raw_levels, dict):
                for key, value in raw_levels.items():
                    if key in self.levels and isinstance(value, (int, float)):
                        self.levels[key] = float(value)
            self.flow = FlowStats.from_dict(stored.get("flow"))
            self.cycles = CycleWatch.from_dict(stored.get("cycles"))
            self.gas = GasCalibration.from_dict(stored.get("gas"))
            self.bundle_holding = bool(stored.get("bundle_holding"))
            raw_today = stored.get("heat_today_until")
            parsed_today = (
                dt_util.parse_datetime(raw_today) if isinstance(raw_today, str) else None
            )
            self.heat_today_until = dt_util.as_utc(parsed_today) if parsed_today else None
            self.bedtime = Bedtime.from_dict(stored.get("bedtime"))
            self.auto_good_night = bool(stored.get("auto_good_night"))
            evening = stored.get("good_night_evening")
            self.good_night_evening = evening if isinstance(evening, str) else None
            price = stored.get("heat_price")
            if isinstance(price, (int, float)) and 0 <= price <= 100:
                self.heat_price = float(price)
            if stored.get("supply_version") == SUPPLY_VERSION:
                self.supply = SupplyProfile.from_list(
                    stored.get("supply_profile"), stored.get("supply_counts")
                )
        self._unsubs = [
            async_track_time_interval(
                self.hass, self._async_observe_supply, timedelta(minutes=1)
            ),
            async_track_time_interval(
                self.hass, self._async_check_vacation, timedelta(minutes=1)
            ),
            async_track_time_interval(
                self.hass, self._async_bedtime_tick, timedelta(minutes=1)
            ),
            async_track_time_interval(
                self.hass, self._async_refresh_insights_tick, timedelta(minutes=30)
            ),
            # Once the rooms are up after a start.
            async_call_later(self.hass, 300, self._async_refresh_insights_tick),
            async_track_time_change(
                self.hass, self._async_weekly, hour=REPORT_HOUR, minute=0, second=0
            ),
        ]
        await self._async_check_vacation()

    async def _async_refresh_insights_tick(self, _now: Any = None) -> None:
        try:
            await self.async_refresh_insights()
        except Exception:  # noqa: BLE001 - insights must never break the house
            _LOGGER.debug("House insights failed", exc_info=True)

    async def async_unload(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs = []

    async def _async_weekly(self, now: datetime) -> None:
        if dt_util.as_local(now).weekday() == REPORT_WEEKDAY:
            # The report names the batteries itself.
            await self.async_send_report(reset=True)
            from .learning_backup import async_export_learning

            try:
                await async_export_learning(self.hass, now)
            except OSError as err:
                _LOGGER.warning("Sicherung des Lernstands fehlgeschlagen: %s", err)
        else:
            await self.async_battery_notice()

    def batteries_due(self, within_days: int = BATTERY_BUNDLE_DAYS) -> list[tuple[str, int]]:
        """Batteries of all rooms due within ``within_days`` (label, days),
        soonest first."""
        due = []
        for room in self.rooms():
            for battery in (room.data or {}).get("batteries") or []:
                days = battery.get("days_left")
                if days is not None and days <= within_days:
                    due.append((f"{room.room_name}: {battery['name']}", days))
        return sorted(due, key=lambda item: item[1])

    def heat_load(self, outdoor: float = HEAT_LOAD_OUTDOOR) -> dict[str, Any]:
        """Heat load of every room with a learned model at ``outdoor``."""
        rooms = [
            load
            for room in sorted(self.rooms(), key=lambda room: room.room_name)
            if (load := room.heat_load(outdoor)) is not None
        ]
        total = round(sum(item["load_kw"] for item in rooms), 1)

        def number(value: float) -> str:
            return f"{value:.1f}".replace(".", ",").replace("-", "−")

        if rooms:
            text = (
                f"Bei {number(outdoor)} °C braucht das Haus etwa {number(total)} kW: "
                + ", ".join(
                    f"{item['room']} {number(item['load_kw'])} kW"
                    + ("" if item["trusted"] else " (noch ungenau)")
                    for item in rooms
                )
                + "."
            )
            # Only rooms whose model has proven itself get a verdict.
            judged = [item for item in rooms if item["trusted"]]
            short = [item for item in judged if item["share_percent"] > 100]
            tight = [item for item in judged if 60 < item["share_percent"] <= 100]
            if short:
                text += " Zu schwach: " + ", ".join(
                    f"{item['room']} (hält {number(item['comfort_temperature'])} °C "
                    f"nur bis {number(item['holds_comfort_down_to'])} °C)"
                    for item in short
                ) + "."
            if tight:
                text += " Mit niedrigerer Vorlauftemperatur knapp: " + ", ".join(
                    item["room"] for item in tight
                ) + "."
            if judged and not short and not tight:
                text += (
                    " Alle Heizkörper reichen auch mit niedrigerer Vorlauftemperatur."
                    if len(judged) == len(rooms)
                    else " Wo das Raummodell schon sicher ist, reichen die Heizkörper "
                    "auch mit niedrigerer Vorlauftemperatur."
                )
        else:
            text = "Noch kein Raum hat genug gelernt, um die Heizlast zu schätzen."
        return {
            "outdoor_temperature": outdoor,
            "total_kw": total,
            "rooms": rooms,
            "text": text,
        }

    def battery_text(self) -> str | None:
        due = self.batteries_due()
        if not due:
            return None
        return "Batterien fällig: " + ", ".join(
            f"{label} {describe_days(days)}" for label, days in due
        )

    async def async_battery_notice(self) -> bool:
        """One push for all batteries due soon, once the first is due within
        two weeks; at most once a week so they are changed together."""
        due = self.batteries_due()
        if not due or due[0][1] > BATTERY_NOTIFY_DAYS:
            return False
        today = dt_util.now().date()
        if self.battery_notified is not None:
            try:
                last = datetime.fromisoformat(self.battery_notified).date()
            except ValueError:
                last = None
            if last is not None and (today - last).days < BATTERY_NOTIFY_INTERVAL_DAYS:
                return False
        lines = [f"{label} {describe_days(days)}" for label, days in due]
        message = "Am besten alle auf einmal tauschen:\n" + "\n".join(lines)
        if not await self._async_push("Batterien bald leer", message):
            return False
        self.battery_notified = today.isoformat()
        await self._async_save()
        return True

    def _notify_service(self) -> str | None:
        """The house's notify service, else the first room's."""
        service = self.entry.options.get(CONF_NOTIFY_SERVICE)
        if service:
            return service
        for room in self.rooms():
            if room.config.get(CONF_NOTIFY_SERVICE):
                return room.config[CONF_NOTIFY_SERVICE]
        return None

    def report_text(self) -> str:
        labels = {HOUSE_HOME: "Zuhause", HOUSE_AWAY: "Abwesend", HOUSE_VACATION: "Urlaub"}
        lines = [room.week_summary() for room in sorted(
            self.rooms(), key=lambda room: room.room_name
        )]
        if batteries := self.battery_text():
            lines.append(batteries)
        curve = self.heating_curve()
        if curve["state"] != "zu_wenig_daten":
            lines.append(f"Heizkurve: {curve['text']}")
        balance = self.balance()
        if balance.get("suggest"):
            lines.append(f"Heizgrenze: {balance['text']}")
        phases = self.heating_phases()
        if phases["cycling"]:
            lines.append(f"Heizphasen: {phases['text']}")
        if self.week:
            lines.append(self.week["text"])
        lines.append(f"Hausmodus: {labels.get(self.mode, self.mode)}")
        return "\n".join(lines)

    async def async_send_report(self, *, reset: bool) -> bool:
        """Push the weekly report; afterwards a new week starts if ``reset``."""
        sent = bool(self.rooms()) and await self._async_push(
            "Wochenbericht Heizung", self.report_text()
        )
        if reset:
            for room in self.rooms():
                room.reset_week()
        return sent

    async def _async_push(self, title: str, message: str) -> bool:
        """Send a push through the house's notify service."""
        service = (self._notify_service() or "").strip()
        if not service:
            return False
        domain, _, name = service.partition(".")
        if not name:
            domain, name = "notify", domain
        data = {"title": title, "message": message}
        try:
            if not hold_if_missing(self.hass, self.entry.entry_id, domain, name, data):
                await self.hass.services.async_call(domain, name, data, blocking=True)
        except HomeAssistantError as err:
            _LOGGER.warning("%s could not be sent: %s", title, err)
            return False
        return True

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    async def _async_save(self) -> None:
        await self._store.async_save(
            {
                "mode": self.mode,
                "vacation_until": (
                    self.vacation_until.isoformat() if self.vacation_until else None
                ),
                "supply_profile": self.supply.as_list(),
                "supply_counts": self.supply.count_list(),
                "supply_version": SUPPLY_VERSION,
                "battery_notified": self.battery_notified,
                "levels": self.levels,
                "flow": self.flow.as_dict(),
                "cycles": self.cycles.as_dict(),
                "gas": self.gas.as_dict(),
                "bundle_holding": self.bundle_holding,
                "heat_price": self.heat_price,
                "heat_today_until": (
                    self.heat_today_until.isoformat() if self.heat_today_until else None
                ),
                "bedtime": self.bedtime.as_dict(),
                "auto_good_night": self.auto_good_night,
                "good_night_evening": self.good_night_evening,
            }
        )

    def level(self, key: str) -> float | None:
        """Temperature of a level, None for an unknown name."""
        return self.levels.get(key)

    async def async_set_level(self, key: str, value: float) -> None:
        """Change a level; every room picks it up with its next cycle."""
        self.levels[key] = round(float(value), 1)
        await self._async_save()
        for listener in list(self._listeners):
            listener()
        for room in self.rooms():
            room.async_update_listeners()
            await room.async_request_refresh()

    def supply_verdict(self, overrides: dict[str, str | None] | None = None) -> str | None:
        """Does the central heating deliver right now, judged by all rooms?

        ``overrides`` holds a room's verdict of the running cycle (entry id ->
        verdict), which is newer than the room's last data.
        """
        verdicts = dict(overrides or {})
        for room in self.rooms():
            if room.entry_id not in verdicts and room.enabled and room.data:
                # Only rooms asking for heat tell about the boiler.
                verdicts[room.entry_id] = room.data.get(
                    "supply_judged", room.data.get("radiator_supply")
                )
        return house_supply(list(verdicts.values()))

    def supply_profile(self) -> SupplyProfile | None:
        """The house's learned delivery hours, once it knows any."""
        return self.supply if self.supply.known else None

    async def _async_observe_supply(self, _now: Any = None) -> None:
        """Learn the boiler's hours and tell once when it delivers nothing."""
        if not self.supply.known:
            # Start from what the rooms learned on their own.
            for room in self.rooms():
                self.supply.merge(room.supply)
        now = dt_util.utcnow()
        local = dt_util.as_local(now)
        verdict = self.supply_verdict()
        changed = verdict != self.supply_state
        self.supply_state = verdict
        seconds = 0.0 if self._supply_at is None else (now - self._supply_at).total_seconds()
        self._supply_at = now
        saved = False
        if self.supply.observe(local.hour, verdict, seconds):
            await self._async_save()
            saved = True
        self._observe_insights(now)
        if not saved and (
            self._insights_saved_at is None
            or now - self._insights_saved_at >= timedelta(minutes=30)
        ):
            self._insights_saved_at = now
            await self._async_save()
        await self._notify_supply(verdict, now)
        if changed:
            for listener in list(self._listeners):
                listener()

    # --- 0.18.0: heating curve, heating limit, week ahead, phases -------------

    def _observe_insights(self, now: datetime) -> None:
        """Feed the heating curve statistics and the heating phases."""
        hours = (
            0.0
            if self._insights_at is None
            else (now - self._insights_at).total_seconds() / 3600
        )
        self._insights_at = now
        if not 0 < hours <= 0.25:
            hours = 0.0
        today = dt_util.as_local(now).date()
        asking = False
        for room in self.rooms():
            data = room.data or {}
            if not room.enabled or not data:
                continue
            demand = data.get("heat_demand")
            if demand is not None and float(demand) >= CYCLE_DEMAND:
                asking = True
            self.flow.observe(
                room.room_name,
                today,
                hours,
                outdoor=data.get("outdoor_temperature"),
                mode=data.get("mode"),
                room_temperature=data.get("room_temperature"),
                target=data.get("target_temperature"),
                demand=None if demand is None else float(demand),
            )
        self.cycles.observe(today, asking, hours * 60)
        gas = self.gas_kwh()
        estimated = self.estimated_kwh()
        if gas is not None and estimated is not None:
            self.gas.observe(today, gas, estimated)

    # --- 0.23.0: gas meter against the estimated heat -------------------------

    def gas_kwh(self) -> float | None:
        """The gas meter in kWh (m³ converted), None without one."""
        entity_id = self.entry.options.get(CONF_GAS_ENTITY)
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None:
            return None
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None
        unit = str(state.attributes.get("unit_of_measurement") or "").lower()
        if unit in ("m³", "m3"):
            factor = float(
                self.entry.options.get(CONF_GAS_KWH_PER_M3) or DEFAULT_GAS_KWH_PER_M3
            )
            return value * factor
        if unit == "wh":
            return value / 1000
        if unit == "mwh":
            return value * 1000
        return value

    def estimated_kwh(self) -> float | None:
        """Sum of the rooms' heat meters, None while no room has one."""
        values = [
            float(room.data["heat_energy_total"])
            for room in self.rooms()
            if room.data and room.data.get("heat_energy_total") is not None
        ]
        return sum(values) if values else None

    def gas_calibration(self) -> dict[str, Any]:
        """Factor gas / estimate and the rooms' last 7 days corrected by it."""
        result = self.gas.verdict(
            dt_util.as_local(dt_util.utcnow()).date(),
            self.gas_kwh(),
            self.estimated_kwh(),
            window=GAS_WINDOW_DAYS,
            min_estimated=GAS_MIN_ESTIMATED_KWH,
        )
        factor = result["factor"]
        result["rooms_7_days"] = {
            room.room_name: round(
                float(room.data["heat_energy_7_days"]) * (factor or 1.0), 1
            )
            for room in self.rooms()
            if room.data and room.data.get("heat_energy_7_days") is not None
        }
        result["corrected"] = factor is not None
        return result

    def heating_curve(self) -> dict[str, Any]:
        return self.flow.verdict()

    def heating_phases(self) -> dict[str, Any]:
        return self.cycles.verdict(dt_util.now().date())

    def heating_limits(self) -> dict[str, float | None]:
        return {
            room.room_name: (
                None
                if room.config.get(CONF_HEATING_LIMIT_TEMPERATURE) is None
                else float(room.config[CONF_HEATING_LIMIT_TEMPERATURE])
            )
            for room in self.rooms()
        }

    async def async_refresh_insights(self) -> None:
        """Outdoor daily means (recorder) and the week ahead, now and then."""
        now = dt_util.utcnow()
        if self._outdoor_means_at is None or now - self._outdoor_means_at >= timedelta(
            hours=6
        ):
            self._outdoor_means_at = now
            await self._async_load_outdoor_means(now)
        if self._week_at is None or now - self._week_at >= timedelta(hours=3):
            self._week_at = now
            await self._async_update_week(now)

    async def _async_load_outdoor_means(self, now: datetime) -> None:
        entity_id = next(
            (
                room.config.get(CONF_OUTDOOR_TEMPERATURE_ENTITY)
                for room in self.rooms()
                if room.config.get(CONF_OUTDOOR_TEMPERATURE_ENTITY)
            ),
            None,
        )
        if not entity_id or "recorder" not in self.hass.config.components:
            return
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.statistics import (
            statistics_during_period,
        )

        try:
            daily = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass,
                now - timedelta(days=40),
                now,
                {entity_id},
                "day",
                None,
                {"mean"},
            )
        except Exception:  # noqa: BLE001 - statistics are a bonus, never fatal
            _LOGGER.debug("Outdoor statistics not available", exc_info=True)
            return
        means = {}
        for row in daily.get(entity_id, []):
            start = row.get("start")
            mean = row.get("mean")
            if start is None or mean is None:
                continue
            moment = (
                dt_util.utc_from_timestamp(start)
                if isinstance(start, (int, float))
                else start
            )
            means[dt_util.as_local(moment).date().isoformat()] = float(mean)
        self.outdoor_means = means

    def balance(self) -> dict[str, Any]:
        """The learned heating limit and whether it differs from the set one."""
        today = dt_util.now().date()
        totals: dict[str, float] = {}
        means: dict[str, tuple[float, float]] = {}
        for room in self.rooms():
            for day, hours, mean, covered in room.heat_stats.daily(today):
                totals[day] = totals.get(day, 0.0) + hours
                if mean is not None and covered >= means.get(day, (0.0, 0.0))[1]:
                    means[day] = (mean, covered)
        points = []
        for day, hours in sorted(totals.items()):
            if day in means and means[day][1] >= 20:
                outdoor = means[day][0]
            elif day in self.outdoor_means:
                outdoor = self.outdoor_means[day]
            else:
                continue
            points.append((outdoor, hours))
        fit = balance_point(points)
        limits = {name: value for name, value in self.heating_limits().items() if value is not None}
        result: dict[str, Any] = {
            "balance_point": None,
            "days_available": len(points),
            "set_limits": limits,
            "suggest": False,
        }
        if fit is None:
            result["text"] = (
                f"Noch nicht genug Heiztage ({len(points)} Tage mit Daten, "
                "mindestens 10 mit Heizen und 3 °C Unterschied nötig)."
            )
            return result
        result.update(fit)
        value = fit["balance_point"]
        shown = f"{value:.1f}".replace(".", ",")
        different = [
            name for name, limit in limits.items()
            if abs(limit - value) >= BALANCE_SUGGEST_DIFFERENCE
        ]
        result["suggest"] = bool(different)
        if not limits:
            result["text"] = (
                f"Dein Haus braucht ab etwa {shown} °C Tagesmittel keine Heizung mehr. "
                "Eine Heizgrenze ist in keinem Raum eingestellt."
            )
        elif different:
            set_values = sorted({limits[name] for name in different})
            set_text = " / ".join(f"{item:.1f}".replace(".", ",") for item in set_values)
            result["text"] = (
                f"Dein Haus braucht ab etwa {shown} °C Tagesmittel keine Heizung mehr, "
                f"eingestellt sind {set_text} °C ({', '.join(sorted(different))}). "
                "Mit „Heizgrenze übernehmen“ wird der gelernte Wert gesetzt."
            )
        else:
            result["text"] = (
                f"Die eingestellte Heizgrenze passt: Dein Haus braucht ab etwa {shown} °C "
                "Tagesmittel keine Heizung mehr."
            )
        return result

    async def async_apply_balance_point(self) -> list[str]:
        """Set the learned heating limit in every room that has one set."""
        info = self.balance()
        value = info.get("balance_point")
        if value is None:
            return []
        changed = []
        for room in self.rooms():
            entry = self.hass.config_entries.async_get_entry(room.entry_id)
            current = room.config.get(CONF_HEATING_LIMIT_TEMPERATURE)
            if entry is None or current is None or float(current) == value:
                continue
            self.hass.config_entries.async_update_entry(
                entry, options={**entry.options, CONF_HEATING_LIMIT_TEMPERATURE: value}
            )
            # The room reads its options at start: reload it.
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
            changed.append(room.room_name)
        return sorted(changed)

    async def _async_update_week(self, now: datetime) -> None:
        forecast = await self._async_daily_forecast(now)
        rooms = []
        today = dt_util.as_local(now).date()
        for room in self.rooms():
            rate = room.heat_stats.hours_per_degree_day(today)
            if rate is None or not room.enabled:
                continue
            limit = room.config.get(CONF_HEATING_LIMIT_TEMPERATURE)
            rooms.append(
                RoomRate(
                    room.room_name,
                    rate,
                    room.radiator_power_w / 1000,
                    None if limit is None else float(limit),
                )
            )
        if not forecast or not rooms:
            self.week = None
        else:
            self.week = week_ahead(forecast[:WEEK_AHEAD_DAYS], rooms, self.heat_price)
            self.week["text"] = week_ahead_text(self.week)
        for listener in list(self._listeners):
            listener()

    async def _async_daily_forecast(self, now: datetime) -> list[tuple[Any, float]]:
        """(local date, mean °C) of the coming days, today's rest included."""
        entity_id = next(
            (
                room.config.get(CONF_WEATHER_ENTITY)
                for room in self.rooms()
                if room.config.get(CONF_WEATHER_ENTITY)
            ),
            None,
        )
        if not entity_id or self.hass.states.get(entity_id) is None:
            return []
        items: list[dict] = []
        for kind in ("daily", "hourly"):
            try:
                response = await self.hass.services.async_call(
                    "weather",
                    "get_forecasts",
                    {"entity_id": entity_id, "type": kind},
                    blocking=True,
                    return_response=True,
                )
            except (HomeAssistantError, TypeError, ValueError, AttributeError):
                continue
            result = response.get(entity_id, {}) if isinstance(response, dict) else {}
            raw = result.get("forecast", []) if isinstance(result, dict) else []
            items = [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []
            if items:
                break
        days: dict[Any, list[float]] = {}
        for item in items:
            raw_at = item.get("datetime")
            moment = dt_util.parse_datetime(raw_at) if isinstance(raw_at, str) else None
            try:
                high = float(item.get("temperature"))
            except (TypeError, ValueError):
                continue
            low = item.get("templow")
            try:
                value = (high + float(low)) / 2 if low is not None else high
            except (TypeError, ValueError):
                value = high
            if moment is None:
                continue
            day = dt_util.as_local(moment).date()
            if day < dt_util.as_local(now).date():
                continue
            days.setdefault(day, []).append(value)
        return [
            (day, sum(values) / len(values))
            for day, values in sorted(days.items())
            if values
        ]

    def departure(self) -> dict[str, Any]:
        """The usual departure, from the room that has seen the most."""
        best = None
        for room in self.rooms():
            if best is None or (
                room.homecoming.departure_count() > best.homecoming.departure_count()
            ):
                best = room
        if best is None or not best.homecoming.departure_count():
            return {"today": None, "week": {}, "count": 0, "room": None}
        today = dt_util.now()
        minute = best.homecoming.usual_departure(today.weekday(), today.date())
        return {
            "today": None if minute is None else f"{minute // 60:02d}:{minute % 60:02d}",
            "week": best.homecoming.week(today.date(), departures=True),
            "count": best.homecoming.departure_count(),
            "room": best.room_name,
        }

    async def async_set_bundle_holding(self, value: bool) -> None:
        self.bundle_holding = bool(value)
        await self._async_save()
        for listener in list(self._listeners):
            listener()
        for room in self.rooms():
            await room.async_request_refresh()

    # --- 0.21.0: Heute heizen, bedtime, Gute Nacht automatisch -------------

    def heat_today_active(self, now: datetime | None = None) -> bool:
        """"Heute heizen": the heating limit does not apply right now."""
        until = self.heat_today_until
        return until is not None and (now or dt_util.utcnow()) < until

    async def async_set_heat_today(self, value: bool) -> None:
        """Switch "Heute heizen" on (for 24 hours) or off."""
        self.heat_today_until = (
            dt_util.utcnow() + timedelta(seconds=HEAT_TODAY_SECONDS) if value else None
        )
        await self._async_save()
        for listener in list(self._listeners):
            listener()
        for room in self.rooms():
            room._pending_source = "Heute heizen"
            await room.async_request_refresh()

    async def async_set_auto_good_night(self, value: bool) -> None:
        self.auto_good_night = bool(value)
        await self._async_save()
        for listener in list(self._listeners):
            listener()

    def bedtime_info(self) -> dict[str, Any]:
        """The usual bedtime tonight and per weekday."""
        local = dt_util.now()
        night = bedtime_night(local)
        evening = night[0] if night is not None else local.date()
        minute = self.bedtime.usual(evening.weekday(), evening)
        return {
            "state": None if minute is None else bedtime_text(minute),
            "minute": minute,
            "week": self.bedtime.week(evening),
            "count": self.bedtime.count(),
            "sensors": list(self._bed_sensors()),
            "auto_good_night": self.auto_good_night,
        }

    def _bed_sensors(self) -> list[str]:
        value = self.entry.options.get(CONF_BED_SENSORS) or []
        return [value] if isinstance(value, str) else list(value)

    async def note_bedtime(self, at: datetime | None = None) -> bool:
        """Record a bedtime (local time); True when it was new for the night."""
        local = dt_util.as_local(at or dt_util.utcnow())
        if not self.bedtime.record(local):
            return False
        await self._async_save()
        for listener in list(self._listeners):
            listener()
        return True

    async def _async_bedtime_tick(self, _now: Any = None) -> None:
        """Learn the bedtime from bed sensors; run Gute Nacht automatically."""
        now = dt_util.utcnow()
        local = dt_util.as_local(now)
        night = bedtime_night(local)
        if night is None:
            return
        evening, minute_now = night
        if not self.bedtime.recorded(evening):
            for entity_id in self._bed_sensors():
                state = self.hass.states.get(entity_id)
                if (
                    state is not None
                    and state.state == "on"
                    and (now - state.last_changed).total_seconds() >= BEDTIME_SENSOR_SECONDS
                    and bedtime_night(dt_util.as_local(state.last_changed)) is not None
                    and bedtime_night(dt_util.as_local(state.last_changed))[0] == evening
                ):
                    await self.note_bedtime(state.last_changed)
                    break
        if not self.auto_good_night or self.mode != HOUSE_HOME:
            return
        if self.good_night_evening == evening.isoformat():
            return
        usual = self.bedtime.usual(evening.weekday(), evening)
        if usual is None or not usual <= minute_now < usual + 60:
            return
        if not any(room._household_present for room in self.rooms() if room.enabled):
            return
        lowered = await self.async_good_night(automatic=True)
        if lowered:
            await self._async_push(
                "Gute Nacht",
                f"Übliche Schlafenszeit {bedtime_text(usual)} Uhr – abgesenkt: "
                + ", ".join(lowered),
            )

    async def async_set_heat_price(self, value: float) -> None:
        self.heat_price = round(float(value), 1)
        await self._async_save()
        self._week_at = None
        await self.async_refresh_insights()

    def supply_text(self) -> str:
        """The central heating's state in a few words."""
        state = self.supply_state
        hour = dt_util.now().hour
        if state == SUPPLY_WARM:
            return "Liefert Wärme"
        if state == SUPPLY_COLD:
            text = "Liefert keine Wärme"
            if self.supply.usually_off(hour):
                next_hour = self.supply.next_on_hour(hour)
                text += (
                    f" (um diese Zeit üblich, meist ab {next_hour}:00 Uhr)"
                    if next_hour is not None
                    else " (um diese Zeit üblich)"
                )
            return text
        if state == "waiting":
            return "Heizkörper werden warm"
        if state == "idle":
            return "Kein Heizbedarf"
        return "Unbekannt"

    async def _notify_supply(self, verdict: str | None, now: datetime) -> None:
        """One push for the whole house when the boiler delivers nothing."""
        if verdict != SUPPLY_COLD:
            if self._cold_sent and verdict == SUPPLY_WARM:
                await self._push("Die Zentralheizung liefert wieder Wärme.")
            if verdict != "waiting":
                self._cold_since = None
                self._cold_sent = False
            return
        if self._cold_since is None:
            self._cold_since = now
        if self._cold_sent or (now - self._cold_since) < SUPPLY_NOTIFY_AFTER:
            return
        hour = dt_util.as_local(now).hour
        if self.supply.usually_off(hour):
            return
        if hour >= SUPPLY_QUIET_FROM or hour < SUPPLY_QUIET_UNTIL:
            return
        since = dt_util.as_local(self._cold_since).strftime("%H:%M")
        self._cold_sent = await self._push(
            "Die Zentralheizung liefert keine Wärme: in keinem Raum werden die "
            f"Heizkörper warm (seit {since} Uhr), obwohl die Ventile offen sind. "
            "Therme prüfen (aus, Absenkung oder Störung)."
        )

    async def _push(self, message: str) -> bool:
        service = (self._notify_service() or "").strip()
        if not service:
            return False
        domain, _, name = service.partition(".")
        if not name:
            domain, name = "notify", domain
        data = {"title": "Heizung Haus", "message": message}
        if hold_if_missing(self.hass, self.entry.entry_id, domain, name, data):
            return True
        try:
            await self.hass.services.async_call(domain, name, data, blocking=True)
        except HomeAssistantError as err:
            _LOGGER.warning("House notification could not be sent: %s", err)
            return False
        return True

    async def _async_changed(self) -> None:
        await self._async_save()
        for listener in list(self._listeners):
            listener()
        for room in self.rooms():
            await room.async_refresh()

    async def async_set_mode(self, mode: str) -> None:
        """Switch the house mode; leaving home resets hand-picked room modes."""
        if mode not in HOUSE_MODES:
            return
        if mode != HOUSE_HOME and mode != self.mode:
            for room in self.rooms():
                room.quick_mode = QUICK_AUTO
                room.quick_until = None
                room.boost_until = None
        for room in self.rooms():
            room._pending_source = "Hausmodus"
        self.mode = mode
        await self._async_changed()

    async def async_good_night(self, automatic: bool = False) -> list[str]:
        """"Gute Nacht": rooms in comfort time go to night setback now.

        Each such room sleeps until its comfort block ends; from there the
        schedule goes on as usual (eco, preheating in the morning). Rooms
        outside comfort time stay as they are, so no preheating is lost.
        Returns the names of the rooms that were lowered.
        """
        now = dt_util.utcnow()
        local = dt_util.as_local(now)
        morning = local.replace(
            hour=QUICK_MORNING_HOUR, minute=0, second=0, microsecond=0
        )
        if morning <= local:
            morning += timedelta(days=1)
        lowered = []
        for room in self.rooms():
            data = room.data or {}
            if not room.enabled or not data.get("schedule_active"):
                continue
            if room.quick_mode == QUICK_COZY:
                # A running "Wohlfühlen" was started on purpose for the evening.
                continue
            end = room._next_event
            room.boost_until = None
            room.quick_mode = QUICK_SLEEP
            room.quick_until = (
                end if end is not None and end > now else dt_util.as_utc(morning)
            )
            room._pending_source = (
                "Gute Nacht (automatisch)" if automatic else "Gute Nacht"
            )
            lowered.append(room.room_name)
        night = bedtime_night(local)
        if night is not None:
            self.good_night_evening = night[0].isoformat()
            if not automatic:
                # Pressed by hand in the evening: that is when the house sleeps.
                self.bedtime.record(local)
            await self._async_save()
        for room in self.rooms():
            if room.room_name in lowered:
                await room.async_refresh()
        return sorted(lowered)

    async def async_set_vacation_until(self, value: datetime | None) -> None:
        """Set when the vacation ends (and the house returns to Zuhause)."""
        self.vacation_until = dt_util.as_utc(value) if value is not None else None
        await self._async_changed()

    async def _async_check_vacation(self, _now: Any = None) -> None:
        """At the end of the vacation the house is back to Zuhause."""
        if (
            self.mode == HOUSE_VACATION
            and self.vacation_until is not None
            and dt_util.utcnow() >= self.vacation_until
        ):
            self.mode = HOUSE_HOME
            await self._async_changed()

    def calendar_overlay(
        self,
    ) -> tuple[str | None, str | None, bool, float | None, datetime | None] | None:
        """The running event of the house calendar, if any.

        Returns (event name, schedule it names, comfort time, temperature,
        end). A calendar's event names a schedule by its title or by
        ``zeitplan: <name>`` in the description; ``komfort: an`` or
        ``temperature: 21`` make it comfort time. A schedule helper carries
        the same keys in its block data.
        """
        entity_id = self.entry.options.get(CONF_HOUSE_CALENDAR)
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None or state.state != "on":
            return None
        attributes = state.attributes
        if state.domain == "calendar":
            name = attributes.get("message")
            description = attributes.get("description")
            schedule = description_value(description, HOUSE_CALENDAR_SCHEDULE_KEYS)
            comfort_value = description_value(description, HOUSE_CALENDAR_COMFORT_KEYS)
            temperature = calendar_temperature(description, CALENDAR_TEMPERATURE_KEY)
            raw_end = attributes.get("end_time")
        else:
            name = attributes.get("friendly_name")
            lowered = {str(key).casefold(): value for key, value in attributes.items()}
            schedule = next(
                (str(lowered[key]) for key in HOUSE_CALENDAR_SCHEDULE_KEYS if key in lowered),
                None,
            )
            comfort_value = next(
                (lowered[key] for key in HOUSE_CALENDAR_COMFORT_KEYS if key in lowered),
                None,
            )
            temperature = schedule_comfort_temperature(
                attributes.get(SCHEDULE_TEMPERATURE_ATTRIBUTE)
            )
            raw_end = attributes.get("next_event")
        end = None
        if isinstance(raw_end, datetime):
            end = raw_end
        elif isinstance(raw_end, str):
            end = dt_util.parse_datetime(raw_end)
        if end is not None and end.tzinfo is None:
            end = end.replace(tzinfo=dt_util.get_default_time_zone())
        comfort = temperature is not None or is_on_word(comfort_value)
        return (
            str(name) if name else None,
            schedule,
            comfort,
            temperature,
            dt_util.as_utc(end) if end is not None else None,
        )

    @property
    def away(self) -> bool:
        return self.mode == HOUSE_AWAY

    def homecoming(self) -> dict[str, Any]:
        """The usual homecoming, from the room that has seen the most."""
        best = None
        for room in self.rooms():
            if best is None or room.homecoming.count() > best.homecoming.count():
                best = room
        if best is None or not best.homecoming.count():
            return {"today": None, "week": {}, "count": 0, "room": None}
        today = dt_util.now()
        minute = best.homecoming.usual(today.weekday(), today.date())
        return {
            "today": None if minute is None else f"{minute // 60:02d}:{minute % 60:02d}",
            "week": best.homecoming.week(today.date()),
            "count": best.homecoming.count(),
            "room": best.room_name,
        }

    def rooms_overview(self) -> list[dict[str, Any]]:
        """Short state of every room for the overview sensor and card."""
        overview = []
        for room in self.rooms():
            data = room.data or {}
            overview.append(
                {
                    "room": room.room_name,
                    "entry_id": room.entry_id,
                    "room_temperature": data.get("room_temperature"),
                    "target_temperature": data.get("target_temperature"),
                    "status": data.get("status"),
                    "mode": data.get("mode"),
                    "quick_mode": data.get("quick_mode"),
                    "enabled": room.enabled,
                    "problem": bool(
                        data.get("heating_problem") or data.get("thermostat_warnings")
                    ),
                }
            )
        return sorted(overview, key=lambda item: item["room"])
