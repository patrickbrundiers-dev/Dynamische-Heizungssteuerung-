"""State collection, learning and guarded thermostat control."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .anomaly import HeatLossWatch
from .battery import BatteryWatch
from .const import (
    BLOCK_PRESENCE_KEYS,
    BLOCK_WINDOW_KEYS,
    CALENDAR_TEMPERATURE_KEY,
    COLD_SNAP_BELOW,
    COLD_SNAP_HOURS,
    COLD_SNAP_MIN_SPAN_SECONDS,
    COLD_SNAP_RELEASE,
    CONF_ADDITIONAL_CLIMATE_ENTITIES,
    CONF_AWAY_OFFSET,
    CONF_AWAY_SCHEDULE_MODE,
    CONF_AWAY_TEMPERATURE,
    CONF_BOOST_TEMPERATURE,
    CONF_CLIMATE_ENTITY,
    CONF_COLD_SNAP,
    CONF_COMFORT_TEMPERATURE,
    CONF_COMMAND_DELAY,
    CONF_ECO_SCHEDULE_ENTITY,
    CONF_ECO_TEMPERATURE,
    CONF_FACADE,
    CONF_FROST_AFTER_ABSENCE,
    CONF_FROST_NIGHT_SETBACK,
    CONF_FROST_PROTECTION_TEMPERATURE,
    CONF_HEATING_LIMIT_AVERAGE,
    CONF_HEATING_LIMIT_FALLBACK_OFF,
    CONF_HEATING_LIMIT_TEMPERATURE,
    CONF_HEATING_SEASON_ENTITY,
    CONF_MAX_PREHEAT_MINUTES,
    CONF_OUTDOOR_TEMPERATURE_ENTITY,
    CONF_OUTDOOR_WARMER_MARGIN,
    CONF_OUTDOOR_WARMER_STOP,
    CONF_PREHEAT_WHEN_HOME,
    CONF_RECOVERY_LIMIT,
    CONF_ROOM_EMPTY_RECOVERY,
    CONF_ROOM_TEMPERATURE_ENTITY,
    CONF_WEATHER_ENTITY,
    CONF_WINDOW_TEMPERATURE,
    DECISIONS_KEEP,
    DEFAULT_BOOST_TEMPERATURE,
    DEFAULT_COLD_SNAP,
    DEFAULT_COMFORT_TEMPERATURE,
    DEFAULT_COMMAND_DELAY,
    DEFAULT_COOLING_RATE,
    DEFAULT_DEVICE_NAME,
    DEFAULT_ECO_TEMPERATURE,
    DEFAULT_FROST_AFTER_ABSENCE,
    DEFAULT_FROST_NIGHT_SETBACK,
    DEFAULT_HEATING_LIMIT_AVERAGE,
    DEFAULT_HEATING_RATE,
    DEFAULT_MAX_PREHEAT_MINUTES,
    DEFAULT_OUTDOOR_WARMER_MARGIN,
    DEFAULT_OUTDOOR_WARMER_STOP,
    DEFAULT_PREHEAT_WHEN_HOME,
    DEFAULT_RECOVERY_LIMIT,
    DEFAULT_ROOM_EMPTY_RECOVERY,
    DOMAIN,
    FROST_NIGHT_HOURS,
    FROST_NIGHT_TEMPERATURE,
    HEATING_LIMIT_AVERAGE_HOURS,
    HEATING_LIMIT_HYSTERESIS,
    HEATING_LIMIT_MIN_FORECAST_POINTS,
    INFERRED_HEATING_MARGIN,
    LEVEL_KEYS,
    LEVELS,
    MAX_LEARNED_COOLING_RATE,
    MAX_LEARNED_HEATING_RATE,
    MAX_OVERSHOOT,
    MIN_LEARNED_COOLING_RATE,
    MIN_LEARNED_HEATING_RATE,
    MODE_SWITCH_GRACE_SECONDS,
    OUTDOOR_FALLBACK_GRACE_SECONDS,
    OUTDOOR_HISTORY_INTERVAL_SECONDS,
    OUTDOOR_HISTORY_MIN_SPAN_SECONDS,
    OUTDOOR_WARMER_HYSTERESIS,
    QUICK_AUTO,
    QUICK_BOOST,
    QUICK_DURATIONS,
    QUICK_MANUAL,
    QUICK_MODES,
    QUICK_UNTIL_SCHEDULE,
    RECOVERY_REACH_MARGIN,
    ROOM_FALLBACK_GRACE_SECONDS,
    ROOM_MAX_TEMPERATURE,
    ROOM_OFFSET_MAX,
    ROOM_OFFSET_MIN,
    ROOM_SENSOR_STALE_SECONDS,
    ROOM_TEMPERATURE_PLAUSIBLE_MAX,
    ROOM_TEMPERATURE_PLAUSIBLE_MIN,
    SCHEDULE_TEMPERATURE_ATTRIBUTE,
    SETBACK_FLOOR_STEP,
    SHOWER_COOLDOWN_SECONDS,
    SHOWER_RISE_PERCENT,
    SHOWER_RISE_WINDOW_SECONDS,
    TREND_MIN_SPAN_SECONDS,
    TREND_WINDOW_SECONDS,
    VALVE_OFFSET_MAX,
    VALVE_OFFSET_MIN,
)
from .logic import (
    TrendSample,
    calendar_temperature,
    decide_heating_target,
    description_value,
    evaluate_cold_snap,
    evaluate_heating_limit,
    evaluate_outdoor_warmer,
    fallback_room_temperature,
    frost_night_eco,
    mean_forecast_temperature,
    mean_history_temperature,
    min_forecast_temperature,
    paused_features,
    plausible_temperature,
    preheat_parts_text,
    schedule_comfort_temperature,
    select_forecast_condition,
    select_forecast_temperature,
    temperature_trend,
)
from .model import (
    CoolingCorrection,
    RoomModel,
    SampleCollector,
    UsageProfile,
)
from .pending_push import hold_if_missing
from .plan import Block
from .radiator import (
    SUPPLY_COLD,
    SUPPLY_VERSION,
    RadiatorStats,
    RadiatorTracker,
    RoomResponse,
    SupplyProfile,
)
from .room_apply import ApplyMixin
from .room_cold import ColdRoomMixin
from .room_comfort import ComfortMixin
from .room_diagnosis import ComfortHistory
from .room_insights import InsightsMixin
from .room_learning import LearningMixin
from .room_notify import NotifyMixin
from .room_plan import PlanMixin
from .room_presence import PresenceMixin
from .room_quick import QuickMixin
from .room_supply import SupplyMixin
from .room_util import (
    _INVALID_STATES,
    _LOGGER,
    _NO_OFFSET_MODES,
    _REACH_MODES,
    REACH_TREND_MARGIN,
    ROOM_MODEL_VERSION,
    SELFTEST_DELAY,
    _as_float,
    _as_number,
    _WrittenSetpoint,
)
from .room_valves import ValveMixin
from .room_why import WhyMixin
from .room_windows import WindowMixin
from .routine import (
    Habits,
    HeatStats,
    Homecoming,
    Punctuality,
    ShowerWatch,
)


class DynamicHeatingCoordinator(
    WhyMixin,
    PresenceMixin,
    WindowMixin,
    ValveMixin,
    SupplyMixin,
    LearningMixin,
    PlanMixin,
    NotifyMixin,
    InsightsMixin,
    ColdRoomMixin,
    ComfortMixin,
    ApplyMixin,
    QuickMixin,
    DataUpdateCoordinator[dict[str, Any]],
):
    """Coordinate learning, schedule prediction and optional thermostat control."""

    # Moment (monotonic clock) of the last command to any valve of any room,
    # so the command delay also spaces out several rooms switching at once.
    _last_command: float | None = None

    def __init__(self, hass: HomeAssistant, config: dict[str, Any], entry_id: str) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            # Presence and geofencing use short debounce durations; poll often
            # enough to honour them without creating unbounded service traffic.
            update_interval=timedelta(seconds=10),
        )
        self.hass = hass
        self.config = config
        self.entry_id = entry_id
        self.enabled = False
        # True while the room sensor is unavailable and the thermostats'
        # own readings stand in for it.
        self._room_fallback = False
        # End of a running boost (UTC), None when no boost is active.
        self.boost_until: datetime | None = None
        self.heating_rate = DEFAULT_HEATING_RATE
        self.cooling_rate = DEFAULT_COOLING_RATE
        # Heating and cooling right now as the room model sees them; once it is
        # ready they replace the rates measured by the old sample learner.
        self._model_rates: tuple[float, float] | None = None
        self._store = Store(hass, 1, f"{DOMAIN}_{entry_id}_learning")
        self._heating_sample = TrendSample()
        self._cooling_sample = TrendSample()
        # Comfort event for which preheating already started (see logic).
        self._preheat_event: datetime | None = None
        # Kept between updates so the heating limit releases with hysteresis.
        self._heating_limit_reached = False
        self._outdoor_warmer = False
        # 0.21.0: cold snap (measured outdoor mean far below the limit).
        self._cold_snap = False
        # Debounced window state, kept so the close delay can run out.
        self._window_open = False
        # Window detection from a temperature drop: recent room readings and
        # until when the room is held as if a window were open.
        self._temperature_samples: list[tuple[datetime, float]] = []
        self._drop_until: datetime | None = None
        # Per thermostat: last setpoint written successfully, to avoid
        # re-sending it every update to thermostats that store a slightly
        # different value and to detect manual changes.
        self._written: dict[str, _WrittenSetpoint] = {}
        # Per thermostat: calibration offset and when it was computed.
        self._calibration: dict[str, tuple[float, datetime]] = {}
        # Thermostats currently regulating on the room temperature we feed
        # them, and the last value sent to each external-temperature input.
        self._external_fed: set[str] = set()
        self._external_sent: dict[str, tuple[float, datetime]] = {}
        # Value sent again because the valve did not show it: how often, when.
        self._external_retried: dict[str, tuple[float, int, datetime]] = {}
        # Valve maintenance: last start (persisted) and the running one.
        self._maintenance_last: datetime | None = None
        self._maintenance_started: datetime | None = None
        # (mode, target) during which a manual setpoint change is respected.
        self._manual_override: tuple[str, float] | None = None
        self._forecast_items: list[dict[str, Any]] = []
        self._forecast_fetched_at: datetime | None = None
        # Per proximity source: since when it has been approaching.
        self._proximity_approaching: dict[str, datetime] = {}
        self._proximity_distance_m: float | None = None
        self._proximity_direction: str | None = None
        self._proximity_age_seconds: float | None = None
        self._proximity_status = "Proximity nicht konfiguriert"
        # Last settled decision of the presence sensor; held while a new
        # sensor state is still inside its on/off stability window.
        self._sensor_present: bool | None = None
        # Heating watchdog: since when the room has been well below its target
        # without warming up, and the temperature at that moment.
        self._shortfall_since: datetime | None = None
        self._shortfall_temperature: float | None = None
        self.heating_problem = False
        self.heating_problem_detail: str | None = None
        # Quick selection: the mode picked by hand and when it ends (UTC);
        # a boost is tracked by boost_until instead.
        self.quick_mode = QUICK_AUTO
        self.quick_until: datetime | None = None
        self.quick_duration = QUICK_UNTIL_SCHEDULE
        # Temperature of the manual mode (set on the room thermostat entity).
        self.quick_temperature: float | None = None
        self._next_event: datetime | None = None
        # Comfort schedule picked with the "Zeitplan" select (None = first).
        self.schedule_choice: str | None = None
        # Why nobody counts as present: "none", "room_empty" (somebody is
        # home, the room is empty) or "house_empty"; and since when nobody
        # has been home, for frost protection after a long absence.
        self._absence = "none"
        self._absent_since: datetime | None = None
        # When each person of the room was last seen at home (leaving delay).
        self._seen_home: dict[str, datetime] = {}
        # School-free days (runde 10): today's state as last followed, and
        # whether tomorrow is free (asked once a day).
        self._school_free: bool | None = None
        self._free_tomorrow_cache: tuple[Any, bool] | None = None
        self._tomorrow_note: str | None = None
        # Weeks of the schedule helpers as read for the day plan.
        self._schedule_weekly: dict[str, dict] = {}
        # A hand change above the cap: the value that was asked for.
        self._manual_capped_from: float | None = None
        # Room offset (all targets) and per-valve offsets, both persisted.
        self.room_offset = 0.0
        self.valve_offsets: dict[str, float] = {}
        # Room readings of the last half hour for the temperature trend.
        self._trend_samples: list[tuple[datetime, float]] = []
        # Last (mode, target) announced on the event bus.
        self._last_event_key: tuple[Any, Any] | None = None
        # Per thermostat switch: when turning off its own window detection
        # was last tried, so a failing device is not called every cycle.
        self._trv_window_attempts: dict[str, datetime] = {}
        # Mode, boost, alerts and the presence decision survive a restart.
        self._state_store = Store(hass, 1, f"{DOMAIN}_{entry_id}_state")
        self._saved_state: dict[str, Any] | None = None
        self._week_saved_at: datetime | None = None
        # Figures for the weekly report since its last sending.
        self._week = self._empty_week()
        self._week_last: datetime | None = None
        self._week_window = False
        # Notifications: since when each alert condition holds and whether
        # it was already sent.
        self._alerts: dict[str, tuple[datetime, bool]] = {}
        self._proximity_categories: dict[str, str] = {}
        self._proximity_metrics_dirty = False
        self._proximity_last_state_update: datetime | None = None
        self._proximity_last_update_at: str | None = None
        self._proximity_updates_seen = 0
        self._proximity_update_interval_count = 0
        self._proximity_average_update_interval_s: float | None = None
        self._proximity_stale_events = 0
        self._proximity_invalid_events = 0
        self._proximity_out_of_range_events = 0
        self._proximity_approach_attempts = 0
        self._proximity_confirmed_approaches = 0

        # The model retains only compact quality metrics, not raw location or
        # temperature histories. The pending forecast is ephemeral per event.
        self._heating_samples = 0
        self._cooling_samples = 0
        self._rejected_samples = 0
        self._last_observed_heating_rate: float | None = None
        self._last_observed_cooling_rate: float | None = None
        self._last_learning_type = "none"
        self._last_learning_status = "Noch keine Lernmessung"
        self._last_learning_sample_at: str | None = None
        self._forecast_evaluations = 0
        self._forecast_mae_c: float | None = None
        self._last_forecast_error_c: float | None = None
        self._last_forecast_predicted_temperature: float | None = None
        self._last_forecast_actual_temperature: float | None = None
        self._last_forecast_event: str | None = None
        self._last_forecast_error_at: str | None = None
        self._pending_forecast_event: datetime | None = None
        self._pending_forecast_temperature: float | None = None
        # Outdoor readings of the last two days for the heating limit.
        self._outdoor_history: list[tuple[datetime, float]] = []
        # Per external input: a small change waiting to prove it is stable.
        self._external_pending: dict[str, tuple[float, datetime]] = {}
        # 0.21.0: the room's decisions (persisted) and the last one noted.
        self.decision_log: list[dict[str, Any]] = []
        self._decision_key: tuple | None = None
        # Debounced state of each contact group (windows, doors, zone).
        self._contact_open: dict[str, bool] = {}
        # 0.21.0: contact health (last change seen, recent changes, since when
        # unavailable, current problem per contact).
        self._contact_changed: dict[str, datetime] = {}
        self._contact_flips: dict[str, list[datetime]] = {}
        self._contact_unavailable_since: dict[str, datetime] = {}
        self._contact_problems: dict[str, str] = {}
        # A room reading outside the plausible range (value, sensor) and
        # whether a Repairs issue is open for it.
        self._implausible: tuple[float, str] | None = None
        self._issue_open = False
        # Per valve: since when its setpoint differs from what was written.
        self._divergent_since: dict[str, datetime] = {}
        self._divergence: dict[str, str] = {}
        # 0.21.3: diverging valves that hang well above the written setpoint.
        self._stuck_hot: dict[str, float] = {}
        # 0.21.0: resends per diverging valve, valves in a state of their own
        # (last fix, fixes in a row) and the ones reported for it.
        self._divergence_retries: dict[str, int] = {}
        self._valve_state_fixes: dict[str, tuple[datetime | None, int]] = {}
        self._valve_own_state: dict[str, str] = {}
        # Valves left out of control (persisted) and the ones already closed.
        self.skipped_valves: set[str] = set()
        self._skip_closed: set[str] = set()
        # What set the target last ("Zeitplan", "Raum-Thermostat", ...).
        self.last_change_source: str | None = None
        self.last_change_at: datetime | None = None
        self._pending_source: str | None = None
        # Last state of each device trigger condition (None = not known yet).
        self._trigger_state: dict[str, bool] = {}
        self._trigger_target: float | None = None
        # Overshoot: learned value, number of measurements, and the running
        # measurement (room target, peak, start) after heating stopped.
        self.overshoot = 0.0
        self._overshoot_samples = 0
        self._overshoot_track: tuple[float, float, datetime] | None = None
        self._was_heating = False
        # Radiator test (button): the running one and the last result.
        self._radiator_test: dict[str, Any] | None = None
        self._radiator_test_requested = False
        self.radiator_test_result: dict[str, Any] | None = None
        # Valve maintenance started by hand, and valves woken up for it.
        self._maintenance_requested = False
        self._maintenance_woken: set[str] = set()
        # House calendar in effect for this room (shown in the status).
        self._house_calendar: str | None = None
        # Learned room equation, its running hourly sample and where it
        # learned last (persisted with the learning data).
        self.room_model = RoomModel()
        # How much faster the room cools without heat than the model says.
        self.cooling = CoolingCorrection()
        self._model_collector = SampleCollector()
        self._model_seeded = False
        # Whether heat reaches each radiator, and per hour of the day how
        # often the central heating delivered (persisted).
        self._radiators: dict[str, RadiatorTracker] = {}
        # Whether the room itself warms while the valves are open.
        self._response = RoomResponse()
        self.supply = SupplyProfile()
        self._supply_at: datetime | None = None
        # How often the room is used per weekday and hour (persisted).
        self.usage = UsageProfile()
        self._usage_at: datetime | None = None
        # How each radiator heats up, to compare them (persisted).
        self.radiator_stats: dict[str, RadiatorStats] = {}
        self._seed_version = 0
        # Day plan, the schedule's week behind it and how well it predicted.
        self.plan_points: list = []
        self.plan_info: dict[str, Any] = {}
        self._plan_at: datetime | None = None
        self._plan_key: tuple | None = None
        self._schedule_week: list[Block] | None = None
        self._schedule_week_key: tuple | None = None
        self._schedule_week_at: datetime | None = None
        self._plan_checks: dict[datetime, float] = {}
        self._plan_check_hour: int | None = None
        self.plan_error: float | None = None
        self.plan_checked = 0
        # Self-test after a start: due time, last result, repair and push.
        self._selftest_due: datetime | None = dt_util.utcnow() + SELFTEST_DELAY
        self.selftest: dict[str, Any] | None = None
        self._selftest_issue = False
        self._selftest_sent: tuple[str, ...] = ()
        # "Kurz wärmer": its starting target, steps taken and end.
        self._warm_up_base: float | None = None
        self._warm_up_steps = 0
        self._warm_up_until: datetime | None = None
        # Somebody of the household is home (from the presence evaluation).
        self._household_present = False
        # Start of the running comfort block, for the empty-room grace time.
        self._schedule_was_active: bool | None = None
        self._comfort_ended_at: datetime | None = None
        self._started_at = dt_util.utcnow()
        self._setback_floor: float | None = None
        # Thermostat -> since when it is unreachable.
        self._unreachable_since: dict[str, datetime] = {}
        # Day (ISO) of the last comfort start told in the morning report.
        self._morning_reported: str | None = None
        self._comfort_started_at: datetime | None = None
        # Latest motion of the occupancy sensor (runtime only).
        self._last_motion: datetime | None = None
        # Comfort block that already ended heating early, and the sun pause.
        self._early_stop_event: datetime | None = None
        self._solar_pause = False
        # 0.18.0: local day heating already stopped before the usual
        # departure, sun expected, bundled holding ("join"/"wait"), learning
        # pause ("Heute nicht lernen") and the unusual heat loss watch.
        self._departure_day: date | None = None
        self._solar_ahead_active = False
        self._bundle: str | None = None
        self.learning_paused_until: datetime | None = None
        self.unusual = HeatLossWatch()
        # Calibration run of the room model: planned start and running end.
        self.learn_run_at: datetime | None = None
        self.learn_run_until: datetime | None = None
        self._learn_run_target: float | None = None
        # Warm on time, modes picked by hand, long-term figures (persisted).
        self.punctuality = Punctuality()
        # (outdoor at the next comfort start, degrees to warm up) for the
        # correction from similar mornings; set every cycle.
        self._bias_context: tuple[float | None, float | None] = (None, None)
        self.habits = Habits()
        # Showers seen in the room's humidity (bathrooms, runde 10).
        self.showers = Habits()
        self.batteries = BatteryWatch()
        self.comfort_history = ComfortHistory()
        self.warm_presses: list[str] = []
        self.warm_suggested: str | None = None
        self._battery_seed_at: datetime | None = None
        self._showers_seeded = False
        # Usual homecoming per weekday (persisted), seeded once from the
        # recorder; the day preheating for it began (runtime).
        self.homecoming = Homecoming()
        self._airing_state: str | None = None
        self._homecoming_seeded = False
        self._departures_seeded = False
        self._homecoming_day: date | None = None
        self._shower_watch = ShowerWatch(
            SHOWER_RISE_PERCENT, SHOWER_RISE_WINDOW_SECONDS, SHOWER_COOLDOWN_SECONDS
        )
        self._shower_until: datetime | None = None
        self.heat_stats = HeatStats()
        self._habits_at: datetime | None = None
        self._habit_suggestions: list[dict] = []
        # Push actions: window reminder put off, window ignored until closed,
        # heating alerts muted for today.
        self._window_ignored = False
        self._heating_muted_until: datetime | None = None
        self._unsub_actions: Callable[[], None] | None = None
        # Automations and scripts that set this room's valves (runde 10):
        # automation entity id -> what it did; when each was last pushed.
        self._unsub_foreign: Callable[[], None] | None = None
        self.foreign_control: dict[str, dict[str, Any]] = {}
        self._foreign_notified: dict[str, datetime] = {}
        # Valves whose own schedule was switched on at the last shutdown.
        self._fallback_armed: list[str] = []
        # Tuya valves switched to their own week program on shutdown.
        self._fallback_auto: list[str] = []
        # Valves switched back from their own program: when, per entity.
        self._mode_switched_at: dict[str, datetime] = {}
        self._week_written_at: datetime | None = None
        self._week_written_key: tuple | None = None
        # Valve sensor calibration: (time, room minus raw valve reading).
        self._valve_cal_samples: dict[str, list[tuple[datetime, float]]] = {}
        self._valve_cal_at: dict[str, datetime] = {}
        # (error before, change, value before) of the last write, to see that
        # the reading follows; valves whose reading does not are left alone.
        self._valve_cal_check: dict[str, tuple[float, float, float]] = {}
        self._valve_cal_off: set[str] = set()

    def _runtime_state(self) -> dict[str, Any]:
        """What has to survive a restart of Home Assistant."""
        return {
            "quick_mode": self.quick_mode,
            "quick_until": self.quick_until.isoformat() if self.quick_until else None,
            "quick_duration": self.quick_duration,
            "quick_temperature": self.quick_temperature,
            "boost_until": self.boost_until.isoformat() if self.boost_until else None,
            "alerts": {
                key: [since.isoformat(), sent]
                for key, (since, sent) in self._alerts.items()
            },
            "sensor_present": self._sensor_present,
            "schedule_choice": self.schedule_choice,
            "room_offset": self.room_offset,
            "valve_offsets": dict(self.valve_offsets),
            "absent_since": (
                self._absent_since.isoformat() if self._absent_since else None
            ),
            "skipped_valves": sorted(self.skipped_valves),
            "last_change_source": self.last_change_source,
            "last_change_at": (
                self.last_change_at.isoformat() if self.last_change_at else None
            ),
            "outdoor_history": [
                [at.isoformat(), value] for at, value in self._outdoor_history
            ],
            "shortfall": (
                [
                    self._shortfall_since.isoformat(),
                    self._shortfall_temperature,
                    self.heating_problem,
                ]
                if self._shortfall_since is not None
                and self._shortfall_temperature is not None
                else None
            ),
            "learn_run_at": self.learn_run_at.isoformat() if self.learn_run_at else None,
            "learn_run_until": (
                self.learn_run_until.isoformat() if self.learn_run_until else None
            ),
            "learn_run_target": self._learn_run_target,
            "morning_reported": self._morning_reported,
            "heating_muted_until": (
                self._heating_muted_until.isoformat()
                if self._heating_muted_until else None
            ),
            "fallback_armed": list(self._fallback_armed),
            "fallback_auto": list(self._fallback_auto),
        }

    def _save_runtime_state(self) -> None:
        """Write the runtime state when it changed (debounced).

        The weekly figures change every cycle; they are written along, and on
        their own at most every 15 minutes.
        """
        state = self._runtime_state()
        now = dt_util.utcnow()
        if state != self._saved_state or (
            self._week_saved_at is None
            or now - self._week_saved_at >= timedelta(minutes=15)
        ):
            self._saved_state = state
            self._week_saved_at = now
            data = {
                **state,
                "week": dict(self._week),
                "heat_stats": self.heat_stats.as_dict(),
                # Written along like the week (at most every 15 minutes).
                "decisions": list(self.decision_log),
            }
            self._state_store.async_delay_save(lambda: data, 2)


    async def async_load_state(self) -> None:
        """Restore mode, boost, alerts and presence from before a restart."""
        stored = await self._state_store.async_load()
        if not isinstance(stored, dict):
            return
        now = dt_util.utcnow()

        def moment(value: object) -> datetime | None:
            parsed = dt_util.parse_datetime(value) if isinstance(value, str) else None
            return dt_util.as_utc(parsed) if parsed is not None else None

        if stored.get("quick_duration") in QUICK_DURATIONS:
            self.quick_duration = stored["quick_duration"]
        boost_until = moment(stored.get("boost_until"))
        if boost_until is not None and boost_until > now:
            self.boost_until = boost_until
        quick_until = moment(stored.get("quick_until"))
        quick_temperature = _as_number(stored.get("quick_temperature"))
        mode = stored.get("quick_mode")
        if (
            (mode in QUICK_MODES or (mode == QUICK_MANUAL and quick_temperature is not None))
            and mode not in (QUICK_AUTO, QUICK_BOOST)
            and (quick_until is None or quick_until > now)
        ):
            self.quick_mode = mode
            self.quick_until = quick_until
            if mode == QUICK_MANUAL:
                self.quick_temperature = quick_temperature
        alerts = stored.get("alerts")
        if isinstance(alerts, dict):
            for key, value in alerts.items():
                if isinstance(value, list) and len(value) == 2:
                    since = moment(value[0])
                    if since is not None:
                        self._alerts[str(key)] = (since, bool(value[1]))
        if isinstance(stored.get("sensor_present"), bool):
            self._sensor_present = stored["sensor_present"]
        offset = _as_number(stored.get("room_offset"))
        if offset is not None:
            self.room_offset = max(ROOM_OFFSET_MIN, min(offset, ROOM_OFFSET_MAX))
        valve_offsets = stored.get("valve_offsets")
        if isinstance(valve_offsets, dict):
            for entity_id, value in valve_offsets.items():
                number = _as_number(value)
                if number is not None:
                    self.valve_offsets[str(entity_id)] = max(
                        VALVE_OFFSET_MIN, min(number, VALVE_OFFSET_MAX)
                    )
        if isinstance(stored.get("schedule_choice"), str):
            self.schedule_choice = stored["schedule_choice"]
        self._absent_since = moment(stored.get("absent_since"))
        skipped = stored.get("skipped_valves")
        if isinstance(skipped, list):
            self.skipped_valves = {str(item) for item in skipped}
        if isinstance(stored.get("last_change_source"), str):
            self.last_change_source = stored["last_change_source"][:100]
        self.last_change_at = moment(stored.get("last_change_at"))
        history = stored.get("outdoor_history")
        if isinstance(history, list):
            cutoff = now - timedelta(hours=HEATING_LIMIT_AVERAGE_HOURS)
            for item in history:
                if isinstance(item, list) and len(item) == 2:
                    at = moment(item[0])
                    value = _as_number(item[1])
                    if at is not None and value is not None and at >= cutoff:
                        self._outdoor_history.append((at, value))
        shortfall = stored.get("shortfall")
        if isinstance(shortfall, list) and len(shortfall) == 3:
            since = moment(shortfall[0])
            temperature = _as_number(shortfall[1])
            if since is not None and temperature is not None:
                self._shortfall_since = since
                self._shortfall_temperature = temperature
                self.heating_problem = shortfall[2] is True
        reported = stored.get("morning_reported")
        self._morning_reported = reported if isinstance(reported, str) else None
        self.learn_run_at = moment(stored.get("learn_run_at"))
        learn_until = moment(stored.get("learn_run_until"))
        if learn_until is not None and learn_until > now:
            self.learn_run_until = learn_until
            self._learn_run_target = _as_number(stored.get("learn_run_target"))
        muted = moment(stored.get("heating_muted_until"))
        if muted is not None and muted > now:
            self._heating_muted_until = muted
        armed = stored.get("fallback_armed")
        if isinstance(armed, list):
            self._fallback_armed = [str(item) for item in armed]
        auto = stored.get("fallback_auto")
        if isinstance(auto, list):
            self._fallback_auto = [str(item) for item in auto]
        decisions = stored.get("decisions")
        if isinstance(decisions, list):
            self.decision_log = [
                item for item in decisions
                if isinstance(item, dict) and isinstance(item.get("at"), str)
            ][-DECISIONS_KEEP:]
        self.heat_stats = HeatStats.from_dict(stored.get("heat_stats"))
        week = stored.get("week")
        if isinstance(week, dict):
            for key, default in self._empty_week().items():
                value = week.get(key, default)
                if isinstance(default, str):
                    self._week[key] = value if isinstance(value, str) else default
                elif isinstance(value, (int, float)) and not isinstance(value, bool):
                    self._week[key] = type(default)(value)
        self._saved_state = self._runtime_state()
        self._week_saved_at = now

    async def async_load_learning(self) -> None:
        """Restore learned rates, validating persisted values before using them."""
        stored = await self._store.async_load()
        if not isinstance(stored, dict):
            return

        try:
            heating_rate = float(stored.get("heating_rate", DEFAULT_HEATING_RATE))
        except (TypeError, ValueError):
            heating_rate = DEFAULT_HEATING_RATE
        if math.isfinite(heating_rate):
            self.heating_rate = max(
                MIN_LEARNED_HEATING_RATE,
                min(heating_rate, MAX_LEARNED_HEATING_RATE),
            )

        try:
            cooling_rate = float(stored.get("cooling_rate", DEFAULT_COOLING_RATE))
        except (TypeError, ValueError):
            cooling_rate = DEFAULT_COOLING_RATE
        if math.isfinite(cooling_rate):
            self.cooling_rate = max(
                MIN_LEARNED_COOLING_RATE,
                min(cooling_rate, MAX_LEARNED_COOLING_RATE),
            )

        self._heating_samples = self._stored_count(stored.get("heating_samples"))
        self._cooling_samples = self._stored_count(stored.get("cooling_samples"))
        self._rejected_samples = self._stored_count(stored.get("rejected_samples"))
        self._forecast_evaluations = self._stored_count(
            stored.get("forecast_evaluations")
        )
        self._forecast_mae_c = self._stored_float(stored.get("forecast_mae_c"))
        self._last_forecast_error_c = self._stored_float(
            stored.get("last_forecast_error_c")
        )
        self._last_forecast_predicted_temperature = self._stored_float(
            stored.get("last_forecast_predicted_temperature")
        )
        self._last_forecast_actual_temperature = self._stored_float(
            stored.get("last_forecast_actual_temperature")
        )
        self._last_forecast_event = self._stored_string(stored.get("last_forecast_event"))
        self._last_forecast_error_at = self._stored_string(
            stored.get("last_forecast_error_at")
        )
        self._last_observed_heating_rate = self._stored_float(
            stored.get("last_observed_heating_rate")
        )
        self._last_observed_cooling_rate = self._stored_float(
            stored.get("last_observed_cooling_rate")
        )
        self._last_learning_type = self._stored_string(
            stored.get("last_learning_type")
        ) or "none"
        self._last_learning_status = self._stored_string(
            stored.get("last_learning_status")
        ) or "Noch keine Lernmessung"
        self._last_learning_sample_at = self._stored_string(
            stored.get("last_learning_sample_at")
        )

        self._proximity_updates_seen = self._stored_count(
            stored.get("proximity_updates_seen")
        )
        self._proximity_update_interval_count = self._stored_count(
            stored.get("proximity_update_interval_count")
        )
        self._proximity_average_update_interval_s = self._stored_float(
            stored.get("proximity_average_update_interval_s")
        )
        self._proximity_stale_events = self._stored_count(
            stored.get("proximity_stale_events")
        )
        self._proximity_invalid_events = self._stored_count(
            stored.get("proximity_invalid_events")
        )
        self._proximity_out_of_range_events = self._stored_count(
            stored.get("proximity_out_of_range_events")
        )
        self._proximity_approach_attempts = self._stored_count(
            stored.get("proximity_approach_attempts")
        )
        self._proximity_confirmed_approaches = self._stored_count(
            stored.get("proximity_confirmed_approaches")
        )
        raw_update = self._stored_string(stored.get("proximity_last_state_update"))
        parsed_update = dt_util.parse_datetime(raw_update) if raw_update else None
        self._proximity_last_state_update = (
            dt_util.as_utc(parsed_update) if parsed_update else None
        )
        self._proximity_last_update_at = self._stored_string(
            stored.get("proximity_last_update_at")
        )
        overshoot = self._stored_float(stored.get("overshoot"))
        if overshoot is not None:
            self.overshoot = max(0.0, min(overshoot, MAX_OVERSHOOT))
        self._overshoot_samples = self._stored_count(stored.get("overshoot_samples"))
        if stored.get("room_model_version") == ROOM_MODEL_VERSION:
            self.room_model = RoomModel.from_dict(stored.get("room_model"))
            self._model_seeded = stored.get("room_model_seeded") is True
        else:
            # Learned with an older rule: start over and learn again from
            # the recorder.
            self.room_model = RoomModel()
            self._model_seeded = False
        self.cooling = CoolingCorrection.from_dict(stored.get("cooling_correction"))
        self.supply = (
            SupplyProfile.from_list(
                stored.get("supply_profile"), stored.get("supply_counts")
            )
            if stored.get("supply_version") == SUPPLY_VERSION
            else SupplyProfile()
        )
        self.usage = UsageProfile.from_list(stored.get("usage_profile"))
        self._seed_version = self._stored_count(stored.get("seed_version"))
        raw_stats = stored.get("radiator_stats")
        if isinstance(raw_stats, dict):
            self.radiator_stats = {
                str(entity_id): RadiatorStats.from_dict(data)
                for entity_id, data in raw_stats.items()
            }
        self.plan_error = self._stored_float(stored.get("plan_error"))
        self.plan_checked = self._stored_count(stored.get("plan_checked"))
        self.punctuality = Punctuality.from_dict(stored.get("punctuality"))
        self.habits = Habits.from_dict(stored.get("habits"))
        self.showers = Habits.from_dict(stored.get("showers"))
        self.batteries = BatteryWatch.from_dict(stored.get("batteries"))
        self.comfort_history = ComfortHistory.from_dict(stored.get("comfort_history"))
        raw_presses = stored.get("warm_presses")
        self.warm_presses = (
            [item for item in raw_presses if isinstance(item, str)]
            if isinstance(raw_presses, list)
            else []
        )
        self.warm_suggested = self._stored_string(stored.get("warm_suggested"))
        self._showers_seeded = bool(stored.get("showers_seeded"))
        self.homecoming = Homecoming.from_dict(stored.get("homecoming"))
        self._homecoming_seeded = bool(stored.get("homecoming_seeded"))
        self._departures_seeded = bool(stored.get("departures_seeded"))
        raw_maintenance = self._stored_string(stored.get("valve_maintenance_last"))
        parsed_maintenance = (
            dt_util.parse_datetime(raw_maintenance) if raw_maintenance else None
        )
        self._maintenance_last = (
            dt_util.as_utc(parsed_maintenance) if parsed_maintenance else None
        )

    @staticmethod
    def _climate_setpoint(state: State | None) -> float | None:
        """Read the thermostat setpoint if it is finite and numeric."""
        if state is None:
            return None
        try:
            value = float(state.attributes.get("temperature"))
        except (TypeError, ValueError):
            return None
        return value if math.isfinite(value) else None

    @classmethod
    def _valve_maximum(cls, climate_state: State) -> float:
        """The highest setpoint a thermostat takes: it then opens fully."""
        try:
            maximum = float(climate_state.attributes.get("max_temp"))
        except (TypeError, ValueError):
            maximum = ROOM_MAX_TEMPERATURE
        if not math.isfinite(maximum):
            maximum = ROOM_MAX_TEMPERATURE
        return cls._fit_to_thermostat(maximum, climate_state)

    @staticmethod
    def _fit_to_thermostat(
        target: float, climate_state: State, *, round_up: bool = False
    ) -> float:
        """Clamp to the thermostat limits and round to its setpoint step.

        Without rounding, a thermostat with 0.5 °C steps stores 21.0 for a
        requested 21.2 and the difference triggers a new write every update.
        ``round_up`` rounds to the next step instead: a setback floor is the
        lowest the room may go, so 21.3 on a 1 °C thermostat must become 22,
        not 21, or the room is not warm again when comfort starts.
        """
        attributes = climate_state.attributes
        try:
            min_temp = float(attributes.get("min_temp", target))
            max_temp = float(attributes.get("max_temp", target))
        except (TypeError, ValueError):
            min_temp = max_temp = target
        if not min_temp <= max_temp:
            min_temp = max_temp = target

        try:
            step = float(attributes.get("target_temp_step") or 0)
        except (TypeError, ValueError):
            step = 0
        if math.isfinite(step) and step > 0:
            steps = target / step
            steps = math.ceil(steps - 1e-6) if round_up else round(steps)
            target = round(steps * step, 2)
        return max(min_temp, min(target, max_temp))

    @staticmethod
    def _is_heating(
        climate_state: State | None,
        room_temperature: float,
        setpoint: float | None,
    ) -> bool:
        """Return whether the thermostat is heating.

        Some thermostats do not report ``hvac_action``. For those, a heating
        mode with a setpoint clearly above the room counts as a heating phase;
        the margin keeps the valve's own control band out of the measurement.
        """
        if climate_state is None:
            return False
        action = climate_state.attributes.get("hvac_action")
        if action is not None:
            return action == "heating"
        return (
            climate_state.state in ("heat", "heat_cool", "auto")
            and setpoint is not None
            and setpoint - room_temperature >= INFERRED_HEATING_MARGIN
        )

    def _state(self, key: str) -> State | None:
        entity_id = self.config.get(key)
        return self.hass.states.get(entity_id) if entity_id else None

    @staticmethod
    def _valid(state: State | None) -> bool:
        return state is not None and state.state not in _INVALID_STATES

    def _parse_next_event(self, schedule_state: State | None) -> datetime | None:
        """Parse the schedule integration's next_event attribute."""
        raw = schedule_state.attributes.get("next_event") if schedule_state else None
        if isinstance(raw, datetime):
            event = raw
        elif isinstance(raw, str):
            event = dt_util.parse_datetime(raw)
        else:
            return None
        if event is None:
            return None
        if event.tzinfo is None:
            timezone = dt_util.get_time_zone(self.hass.config.time_zone or "UTC")
            if timezone is None:
                return None
            event = event.replace(tzinfo=timezone)
        return event

    def _parse_local_time(self, raw: object) -> datetime | None:
        """A calendar's naive local start/end time as an aware datetime."""
        if isinstance(raw, datetime):
            moment = raw
        elif isinstance(raw, str):
            moment = dt_util.parse_datetime(raw)
        else:
            return None
        if moment is None:
            return None
        if moment.tzinfo is None:
            timezone = dt_util.get_time_zone(self.hass.config.time_zone or "UTC")
            if timezone is None:
                return None
            moment = moment.replace(tzinfo=timezone)
        return moment

    def _schedule_view(
        self, state: State
    ) -> tuple[bool, datetime | None, float | None]:
        """(active, next switch, block temperature) of a schedule or calendar.

        A calendar counts as active during an event; its description may hold
        ``temperature: 22`` like the additional data of a schedule block.
        """
        active = state.state == "on"
        if state.domain == "calendar":
            next_event = self._parse_local_time(
                state.attributes.get("end_time" if active else "start_time")
            )
            if next_event is not None and next_event <= dt_util.now():
                next_event = None
            temperature = (
                calendar_temperature(
                    state.attributes.get("description"), CALENDAR_TEMPERATURE_KEY
                )
                if active
                else None
            )
            if active and temperature is None:
                name = description_value(state.attributes.get("description"), LEVEL_KEYS)
                temperature = self._level_temperature(name)
            return active, next_event, temperature
        temperature = (
            schedule_comfort_temperature(
                state.attributes.get(SCHEDULE_TEMPERATURE_ATTRIBUTE)
            )
            if active
            else None
        )
        if active and temperature is None:
            temperature = self._block_level(state.attributes)
        return active, self._parse_next_event(state), temperature

    def _level_temperature(self, name: object) -> float | None:
        """Temperature of a level such as "abend", kept by the house."""
        if not isinstance(name, str) or not name.strip():
            return None
        key = name.strip().casefold()
        house = self._house()
        if house is not None:
            return house.level(key)
        item = LEVELS.get(key)
        return None if item is None else item[1]

    def _levels_key(self) -> tuple[float | None, ...]:
        """The current level temperatures, so caches notice a change."""
        return tuple(self._level_temperature(key) for key in LEVELS)

    def level_options(self) -> list[dict[str, Any]]:
        """The temperature levels for the schedule editor."""
        return [
            {"key": key, "name": name, "temperature": self._level_temperature(key)}
            for key, (name, _default) in LEVELS.items()
        ]

    def _block_level(self, data: object) -> float | None:
        """Temperature of the level a schedule block names (``stufe: abend``)."""
        if not hasattr(data, "get"):
            return None
        for key in LEVEL_KEYS:
            value = data.get(key)
            if value is not None:
                return self._level_temperature(str(value))
        return None


    def _track_trend(self, room_temperature: float) -> float | None:
        """Keep the last half hour of room readings; return the trend."""
        now = dt_util.utcnow()
        self._trend_samples.append((now, room_temperature))
        cutoff = now - timedelta(seconds=TREND_WINDOW_SECONDS)
        self._trend_samples = [
            sample for sample in self._trend_samples if sample[0] >= cutoff
        ]
        return temperature_trend(self._trend_samples, TREND_MIN_SPAN_SECONDS)


    async def async_set_room_offset(self, offset: float) -> None:
        """Shift every target of the room by ``offset``."""
        self.room_offset = max(ROOM_OFFSET_MIN, min(float(offset), ROOM_OFFSET_MAX))
        await self.async_refresh()


    async def async_set_option(self, key: str, value: Any) -> None:
        """Change one setting from an entity, without reloading the room."""
        self.config[key] = value
        await self.async_refresh()


    def _heating_limit_basis(
        self, current: float | None, forecast_items: list[dict[str, Any]]
    ) -> tuple[float | None, str | None]:
        """The outdoor value the heating limit is judged by, and its source.

        With averaging (default): the mean forecast of the next two days,
        else the mean of the outdoor readings of the last two days, else the
        current value.
        """
        now = dt_util.utcnow()
        if current is not None and (
            not self._outdoor_history
            or (now - self._outdoor_history[-1][0]).total_seconds()
            >= OUTDOOR_HISTORY_INTERVAL_SECONDS
        ):
            self._outdoor_history.append((now, current))
        cutoff = now - timedelta(hours=HEATING_LIMIT_AVERAGE_HOURS)
        self._outdoor_history = [
            sample for sample in self._outdoor_history if sample[0] >= cutoff
        ]
        if not self.config.get(CONF_HEATING_LIMIT_AVERAGE, DEFAULT_HEATING_LIMIT_AVERAGE):
            return current, None if current is None else "current"
        average = mean_forecast_temperature(
            forecast_items,
            dt_util.now(),
            HEATING_LIMIT_AVERAGE_HOURS,
            HEATING_LIMIT_MIN_FORECAST_POINTS,
        )
        if average is not None:
            return average, "forecast"
        average = mean_history_temperature(
            self._outdoor_history, OUTDOOR_HISTORY_MIN_SPAN_SECONDS
        )
        if average is not None:
            return average, "history"
        return current, None if current is None else "current"

    def _outdoor_temperature(self) -> float | None:
        """Read the outdoor sensor, falling back to the weather entity."""
        temperature = _as_float(self._state(CONF_OUTDOOR_TEMPERATURE_ENTITY))
        if temperature is not None:
            return temperature
        if (
            self.config.get(CONF_OUTDOOR_TEMPERATURE_ENTITY)
            and (dt_util.utcnow() - self._started_at).total_seconds()
            < OUTDOOR_FALLBACK_GRACE_SECONDS
        ):
            # Right after a start the own sensor comes a moment later; the
            # weather entity in between can be degrees off and would show up
            # in the heating limit's average.
            return None
        weather_id = self.config.get(CONF_WEATHER_ENTITY)
        weather_state = self.hass.states.get(weather_id) if weather_id else None
        if not self._valid(weather_state):
            return None
        try:
            value = float(weather_state.attributes.get("temperature"))
        except (TypeError, ValueError):
            return None
        return value if math.isfinite(value) else None

    async def _async_get_forecast_items(self) -> list[dict[str, Any]]:
        """Fetch hourly forecast at most every 30 minutes, if configured."""
        entity_id = self.config.get(CONF_WEATHER_ENTITY)
        if not entity_id:
            return []

        now = dt_util.utcnow()
        if (
            self._forecast_fetched_at is not None
            and now - self._forecast_fetched_at < timedelta(minutes=30)
        ):
            return self._forecast_items

        self._forecast_fetched_at = now
        if not self._valid(self.hass.states.get(entity_id)):
            self._forecast_items = []
            return []

        try:
            response = await self.hass.services.async_call(
                "weather",
                "get_forecasts",
                {"entity_id": entity_id, "type": "hourly"},
                blocking=True,
                return_response=True,
            )
            entity_result = response.get(entity_id, {}) if isinstance(response, dict) else {}
            items = entity_result.get("forecast", []) if isinstance(entity_result, dict) else []
            self._forecast_items = (
                [item for item in items if isinstance(item, dict)]
                if isinstance(items, list)
                else []
            )
        except (HomeAssistantError, TypeError, ValueError, AttributeError) as err:
            _LOGGER.warning(
                "Hourly weather forecast unavailable for %s: %s", entity_id, err
            )
            self._forecast_items = []

        return self._forecast_items

    def _waiting_result(
        self,
        status: str,
        room_temperature: float | None,
        outdoor_temperature: float | None,
    ) -> dict[str, Any]:
        """Return a consistent no-control result for unavailable prerequisites."""
        return {
            "status": status,
            "mode": "waiting",
            "target_temperature": None,
            "current_setpoint": None,
            "room_temperature": room_temperature,
            "outdoor_temperature": outdoor_temperature,
            "heating_rate": self.heating_rate,
            "cooling_rate": self.cooling_rate,
            "preheat_minutes": 0,
            "projected_temperature": None,
            "forecast_condition": None,
            "solar_adjustment_minutes": 0,
            "enabled": self.enabled,
            "proximity_status": self._proximity_status,
            "proximity_distance_m": self._proximity_distance_m,
            "proximity_direction": self._proximity_direction,
            "proximity_age_seconds": self._proximity_age_seconds,
            **self._learning_diagnostics(),
        }


    def _thermostat_ids(self) -> list[str]:
        """Primary thermostat first, then additional ones of the same room."""
        ids = [self.config[CONF_CLIMATE_ENTITY]]
        for entity_id in self.config.get(CONF_ADDITIONAL_CLIMATE_ENTITIES) or []:
            if entity_id not in ids:
                ids.append(entity_id)
        return ids


    def _room_temperature(self) -> float | None:
        """The room sensor's reading, or None when it failed or went silent.

        A reading outside the plausible range (typical of a dying battery)
        is dropped and remembered for the Repairs issue.
        """
        state = self._state(CONF_ROOM_TEMPERATURE_ENTITY)
        value = _as_float(state)
        if value is None:
            return None
        if not plausible_temperature(
            value, ROOM_TEMPERATURE_PLAUSIBLE_MIN, ROOM_TEMPERATURE_PLAUSIBLE_MAX
        ):
            self._implausible = (value, state.entity_id)
            return None
        self._implausible = None
        reported = getattr(state, "last_reported", None) or state.last_updated
        if (dt_util.utcnow() - reported).total_seconds() > ROOM_SENSOR_STALE_SECONDS:
            return None
        return value


    def _thermostat_temperature(self, entity_id: str) -> float | None:
        """The thermostat's own temperature reading, if it reports one."""
        state = self.hass.states.get(entity_id)
        if not self._valid(state):
            return None
        return self._stored_float(state.attributes.get("current_temperature"))

    def _changed_manually(self, entity_id: str, state: State) -> bool:
        """True when a confirmed setpoint was changed at the thermostat."""
        written = self._written.get(entity_id)
        current = self._climate_setpoint(state)
        if written is None or current is None:
            return False
        if abs(current - written.target) < 0.2:
            written.confirmed = True
            return False
        switched = self._mode_switched_at.get(entity_id)
        if (
            switched is not None
            and (dt_util.utcnow() - switched).total_seconds()
            < MODE_SWITCH_GRACE_SECONDS
        ):
            # The valve set its own value when its mode changed (13.10.:
            # Bad 22 -> 20 °C right after "heat"): send the target again.
            self._written.pop(entity_id, None)
            return False
        return written.confirmed

    @property
    def effective_heating_rate(self) -> float:
        """°C per hour of full heating: the room model's, else the measured one."""
        return self.heating_rate if self._model_rates is None else self._model_rates[0]

    @property
    def effective_cooling_rate(self) -> float:
        """°C per hour without heating: the room model's, else the measured one."""
        return self.cooling_rate if self._model_rates is None else self._model_rates[1]

    async def _async_update_data(self) -> dict[str, Any]:
        """Run one control cycle and attach the thermostats' health."""
        await self._disarm_valve_fallback()
        await self._sync_external_temperature()
        await self._sync_trv_window_detection()
        await self._sync_valve_week_schedule()
        self._follow_school_free()
        result = await self._async_control_cycle()
        await self._calibrate_valve_sensors(result)
        self._update_repair_issue()
        self._check_foreign_control(result)
        self._announce_mode(result)
        self._pending_source = None
        result["last_change_source"] = self.last_change_source
        result["last_change_at"] = (
            self.last_change_at.isoformat() if self.last_change_at else None
        )
        result["thermostat_warnings"] = self._thermostat_warnings()
        result["contact_problems"] = {
            self._friendly_name(entity_id): text
            for entity_id, text in self._contact_problems.items()
        }
        result["heating_problem"] = self.heating_problem
        result["heating_problem_detail"] = self.heating_problem_detail
        result["heat_demand"], result["heat_demand_source"] = self._heat_demand(
            result.get("target_temperature"), result.get("room_temperature")
        )
        supply_learned = self._observe_radiators(result)
        supply_learned = self._observe_cooling(result) or supply_learned
        await self._update_plan(result)
        routine_learned = self._observe_routine(result)
        routine_learned = self._observe_homecoming(result) or routine_learned
        await self._morning_report(result)
        shower_seen = self._observe_shower(result)
        self._update_airing(result)
        self._update_data_quality(result)
        self.learning_paused(result)
        await self._observe_unusual(result)
        cold_save = self._observe_cold_room(result)
        self._alarm_result(result)
        result["bundle"] = self._bundle
        batteries_changed = self._observe_batteries(result)
        habit = self._update_habits(result)
        await self._maybe_selftest(result)
        await self._send_notifications(result)
        if habit is not None:
            await self._push_room(f"Zeitplan-Vorschlag: {habit}")
            routine_learned = True
        result["external_temperature_thermostats"] = sorted(self._external_fed)
        result["quick_duration"] = self.quick_duration
        if (
            await self._observe_model(result)
            or supply_learned
            or routine_learned
            or shower_seen
            or batteries_changed
            or cold_save
        ):
            await self._save_learning()
        self._fire_triggers(result)
        self._track_week(result)
        self._record_decision(result)
        self._save_runtime_state()
        return result

    def _observe_routine(self, result: dict[str, Any]) -> bool:
        """Punctuality and long-term figures; True when a morning was judged."""
        now = dt_util.now()
        demand = result.get("heat_demand") if self.enabled else None
        self.heat_stats.observe(
            now,
            demand,
            result.get("outdoor_temperature"),
            power_kw=self.radiator_power_w / 1000,
            supplied=SUPPLY_COLD
            not in (result.get("radiator_supply"), result.get("house_supply")),
        )
        result["heating_hours_total"] = round(self.heat_stats.heating_hours, 2)
        today = now.date()
        result["heat_energy_total"] = round(self.heat_stats.energy_kwh, 2)
        result["heat_energy_today"] = self.heat_stats.energy_between(today, today)
        result["heat_energy_yesterday"] = self.heat_stats.energy_between(
            today - timedelta(days=1), today - timedelta(days=1)
        )
        result["heat_energy_7_days"] = self.heat_stats.energy_between(
            today - timedelta(days=6), today
        )
        result["radiator_power_w"] = self.radiator_power_w
        result["degree_days_total"] = round(self.heat_stats.degree_days, 2)
        result["hours_per_degree_day"] = self.heat_stats.hours_per_degree_day(
            now.date()
        )
        result["learn_run_at"] = (
            self.learn_run_at.isoformat() if self.learn_run_at else None
        )
        result["learn_run_until"] = (
            self.learn_run_until.isoformat() if self.learn_run_until else None
        )
        judged = False
        if self.enabled and self._punctual() and not self._room_fallback:
            # In UTC: minutes early or late stay right across a clock change.
            late = self.punctuality.observe(
                dt_util.as_utc(now),
                room=result.get("room_temperature"),
                mode=result.get("mode"),
                next_event=(
                    dt_util.as_local(self._next_event) if self._next_event else None
                ),
                target=result.get("target_temperature"),
                supply_cold=SUPPLY_COLD
                in (result.get("radiator_supply"), result.get("house_supply"))
                or bool(result.get("supply_usually_off")),
                outdoor=self._bias_context[0],
                bias=self._lead_bias(),
            )
            if late is not None:
                judged = True
                if late > 0:
                    self._log(f"Komfortbeginn: {late} Minuten zu spät warm")
                elif late < 0:
                    self._log(f"Komfortbeginn: {-late} Minuten zu früh warm")
                else:
                    self._log("Komfortbeginn: pünktlich warm")
        result["punctuality"] = self.punctuality.summary()
        result["punctuality_bias"] = self._lead_bias()
        result["punctuality_running_bias"] = round(self.punctuality.bias_minutes)
        result["punctuality_similar"] = self.punctuality.similar_ready()
        result["punctuality_mornings"] = len(self.punctuality.history)
        result["punctuality_results"] = [
            {"date": day, "minutes_late": late}
            for day, late in self.punctuality.results
        ]
        return judged


    @property
    def device_name(self) -> str:
        """Name of the room's device: "<area> Heizung" when the area is known."""
        area = self._area_name()
        return f"{area} Heizung" if area else DEFAULT_DEVICE_NAME

    def _area_name(self) -> str | None:
        climate_id = self.config.get(CONF_CLIMATE_ENTITY)
        entry = er.async_get(self.hass).async_get(climate_id) if climate_id else None
        area_id = entry.area_id if entry is not None else None
        if entry is not None and area_id is None and entry.device_id:
            device = dr.async_get(self.hass).async_get(entry.device_id)
            area_id = device.area_id if device is not None else None
        area = ar.async_get(self.hass).async_get_area(area_id) if area_id else None
        return area.name if area is not None else None

    def _room_name(self) -> str:
        """The area of the room's main thermostat, else the entry title."""
        climate_id = self.config.get(CONF_CLIMATE_ENTITY)
        entry = er.async_get(self.hass).async_get(climate_id) if climate_id else None
        area_id = entry.area_id if entry is not None else None
        if entry is not None and area_id is None and entry.device_id:
            device = dr.async_get(self.hass).async_get(entry.device_id)
            area_id = device.area_id if device is not None else None
        area = ar.async_get(self.hass).async_get_area(area_id) if area_id else None
        if area is not None:
            return area.name
        config_entry = self.hass.config_entries.async_get_entry(self.entry_id)
        return config_entry.title if config_entry is not None else "Heizung"


    def _friendly_name(self, entity_id: str) -> str:
        state = self.hass.states.get(entity_id)
        name = state.attributes.get("friendly_name") if state is not None else None
        return str(name).strip(" -") if name else entity_id


    async def _pace(self) -> None:
        """Wait the command delay since the last command to a valve."""
        delay = float(self.config.get(CONF_COMMAND_DELAY) or DEFAULT_COMMAND_DELAY)
        cls = DynamicHeatingCoordinator
        if delay > 0 and cls._last_command is not None:
            wait = cls._last_command + delay - time.monotonic()
            if wait > 0:
                await asyncio.sleep(min(wait, delay))
        cls._last_command = time.monotonic()

    def _log(self, message: str) -> None:
        """Write a line to the logbook of the room's status sensor."""
        self._note_message(message)
        if not self.hass.services.has_service("logbook", "log"):
            return
        data: dict[str, Any] = {
            "name": f"Heizung {self.room_name}",
            "message": message,
            "domain": DOMAIN,
        }
        entity_id = er.async_get(self.hass).async_get_entity_id(
            "sensor", DOMAIN, f"{self.entry_id}_status"
        )
        if entity_id:
            data["entity_id"] = entity_id
        self.hass.async_create_task(
            self.hass.services.async_call("logbook", "log", data, blocking=False)
        )

    def _device_id(self) -> str | None:
        """The room's device in the device registry."""
        # Looked up through the config entry: async_get_device by identifiers
        # is deprecated and stops working in Home Assistant 2027.8.
        registry = dr.async_get(self.hass)
        for device in dr.async_entries_for_config_entry(registry, self.entry_id):
            if (DOMAIN, self.entry_id) in device.identifiers:
                return device.id
        return None


    async def _call(self, domain: str, service: str, data: dict[str, Any]) -> bool:
        """Call a service; log and return False instead of raising."""
        if domain in ("climate", "number", "select", "switch"):
            await self._pace()
        if hold_if_missing(self.hass, self.entry_id, domain, service, data):
            return True
        try:
            await self.hass.services.async_call(domain, service, data, blocking=True)
        except HomeAssistantError as err:
            _LOGGER.warning("Could not call %s.%s with %s: %s", domain, service, data, err)
            return False
        return True


    async def _async_control_cycle(self) -> dict[str, Any]:
        """Read Home Assistant states, calculate a target and optionally apply it."""
        room_temperature = self._room_temperature()
        schedule_id = self.active_schedule
        schedule_state = self.hass.states.get(schedule_id) if schedule_id else None
        climate_state = self._state(CONF_CLIMATE_ENTITY)
        outdoor_temperature = self._outdoor_temperature()

        self._room_fallback = room_temperature is None
        if (
            self._room_fallback
            and self.config.get(CONF_ROOM_TEMPERATURE_ENTITY)
            and (dt_util.utcnow() - self._started_at).total_seconds()
            < ROOM_FALLBACK_GRACE_SECONDS
        ):
            # Right after a start the room sensor comes a moment later; the
            # valves' readings next to the radiator (21–23 °C) would show up
            # as the room temperature and in its history.
            return self._waiting_result(
                "Temperatursensor nicht verfügbar – keine Sollwertänderung",
                None,
                outdoor_temperature,
            )
        if self._room_fallback:
            room_temperature = fallback_room_temperature(
                [self._thermostat_temperature(entity_id) for entity_id in self._thermostat_ids()]
            )
        if room_temperature is None:
            return self._waiting_result(
                "Temperatursensor nicht verfügbar – keine Sollwertänderung",
                None,
                outdoor_temperature,
            )

        if not self._valid(climate_state):
            return self._waiting_result(
                "Thermostat nicht verfügbar – keine Sollwertänderung",
                room_temperature,
                outdoor_temperature,
            )

        if not self._valid(schedule_state):
            return self._waiting_result(
                "Zeitplan nicht verfügbar – keine Sollwertänderung",
                room_temperature,
                outdoor_temperature,
            )

        schedule_active, next_event, slot_comfort = self._schedule_view(
            schedule_state
        )
        # 0.23.0: the phone's alarm moves the morning comfort start.
        schedule_active, next_event = self._alarm_view(
            schedule_state, schedule_active, next_event
        )
        # A running block may pause the window contacts or presence, e.g.
        # "fenster: aus" for airing at full heat, "anwesenheit: aus" for guests.
        paused = (
            paused_features(
                dict(schedule_state.attributes),
                schedule_state.attributes.get("description"),
                {"window": BLOCK_WINDOW_KEYS, "presence": BLOCK_PRESENCE_KEYS},
            )
            if schedule_active
            else set()
        )

        contacts = self._evaluate_contacts()
        if contacts is None:
            return self._waiting_result(
                "Fensterkontakt nicht verfügbar – keine Sollwertänderung",
                room_temperature,
                outdoor_temperature,
            )
        window_open, window_contact_open = contacts
        self._window_open = window_open
        window_drop = self._window_drop(room_temperature)
        window_open = window_open or window_drop
        if "window" in paused:
            window_open = window_drop = False
            self._window_open = False
        if self._window_ignored:
            if window_contact_open:
                # "Heizung trotzdem an" on the window push: until it closes.
                window_open = window_drop = False
                self._window_open = False
                paused = set(paused) | {"window"}
            else:
                self._window_ignored = False

        present, presence_status = self._evaluate_presence()
        if present is not None and self._observe_usage(present):
            await self._save_learning()
        if self._proximity_metrics_dirty:
            self._proximity_metrics_dirty = False
            await self._save_learning()
        if "presence" in paused:
            present, presence_status = True, "Anwesenheit im Zeitplan-Block abgeschaltet"
            self._absence = "none"
            self._absent_since = None
        if present is None:
            return self._waiting_result(presence_status, room_temperature, outdoor_temperature)

        comfort_temperature = float(
            self.config.get(CONF_COMFORT_TEMPERATURE, DEFAULT_COMFORT_TEMPERATURE)
        )
        _schedule, house_comfort, house_temperature, house_end, house_event = (
            self._house_calendar_view()
        )
        self._house_calendar = house_event
        if house_comfort:
            if not schedule_active:
                schedule_active = True
                next_event = house_end
            if house_temperature is not None:
                slot_comfort = house_temperature
        if slot_comfort is not None:
            comfort_temperature = slot_comfort
        cold_raise = self._cold_comfort_raise(outdoor_temperature)
        comfort_temperature += cold_raise
        now_utc = dt_util.utcnow()
        if not schedule_active:
            self._comfort_started_at = None
            if self._schedule_was_active:
                self._comfort_ended_at = now_utc
        elif self._schedule_was_active is False:
            self._comfort_started_at = now_utc
        self._schedule_was_active = schedule_active
        occupancy = self._occupancy(now_utc, schedule_active)
        if occupancy == "extend":
            # Still in use after the block ended: comfort without an end, so
            # nothing stops it early.
            schedule_active, next_event = True, None
            presence_status = "Raum wird noch genutzt – Komfort gehalten"
        elif occupancy == "unused" and self._absence == "none" and "presence" not in paused:
            present = False
            presence_status = "Seit Komfortbeginn keine Bewegung – abgesenkt bis zur ersten Bewegung"
            self._absence = "room_empty"
        solar_kw, wind = self._weather_inputs()
        view = self._model_view(outdoor_temperature, solar_kw, wind)
        # Preheat timing uses the model once it is ready; what changes the
        # setback or stops heating waits until it has proven itself.
        trusted = view if self.room_model.trusted else None
        self._model_rates = (
            None
            if view is None
            else (
                round(max(view.rate(room_temperature, 1.0), 0.0), 3),
                round(max(-view.rate(room_temperature, 0.0), 0.0), 3),
            )
        )
        if self.boost_until is not None and dt_util.utcnow() >= self.boost_until:
            self.boost_until = None
        boost_temperature = (
            float(self.config.get(CONF_BOOST_TEMPERATURE) or DEFAULT_BOOST_TEMPERATURE)
            if self.boost_until is not None
            else None
        )
        eco_temperature = float(
            self.config.get(CONF_ECO_TEMPERATURE, DEFAULT_ECO_TEMPERATURE)
        )
        eco_schedule = self._state(CONF_ECO_SCHEDULE_ENTITY)
        slot_eco = (
            self._schedule_view(eco_schedule)[2]
            if self._valid(eco_schedule)
            else None
        )
        if slot_eco is not None:
            # Never above comfort: eco is the setback.
            eco_temperature = min(slot_eco, comfort_temperature)
        away_value = self.config.get(CONF_AWAY_TEMPERATURE)
        away_temperature = None if away_value is None else float(away_value)
        window_value = self.config.get(CONF_WINDOW_TEMPERATURE)
        frost_value = self.config.get(CONF_FROST_PROTECTION_TEMPERATURE)
        heating_season = True
        season_id = self.config.get(CONF_HEATING_SEASON_ENTITY)
        if season_id:
            season_state = self.hass.states.get(season_id)
            # An unknown season keeps heating; frost risk outweighs savings.
            if self._valid(season_state):
                heating_season = season_state.state == "on"
        try:
            off_temperature = float(climate_state.attributes.get("min_temp"))
        except (TypeError, ValueError):
            off_temperature = None
        try:
            max_temperature = float(climate_state.attributes.get("max_temp"))
        except (TypeError, ValueError):
            max_temperature = None
        if self._absence == "room_empty" and schedule_active:
            hold = self._hold_comfort(now_utc)
            if hold is not None:
                # Comfort just started or the room is usually used now: an
                # empty room keeps comfort for now.
                present, presence_status = True, hold
        reduced_comfort: tuple[str, float] | None = None
        # Targets that are a lower limit (recovery floors): they are rounded
        # up to the thermostat step, never down below the limit.
        floor_targets: list[float] = []
        away_offset = self.config.get(CONF_AWAY_OFFSET)
        if away_offset and (
            self._absence == "room_empty"
            or (
                self._absence == "house_empty"
                and self.config.get(CONF_AWAY_SCHEDULE_MODE)
            )
        ):
            reduced = max(eco_temperature, comfort_temperature - float(away_offset))
            value = f"{float(away_offset):g}".replace(".", ",")
            status = (
                f"Raum leer – Komfort minus {value} °C"
                if self._absence == "room_empty"
                else f"Niemand zuhause – Komfort minus {value} °C"
            )
            if self._absence == "room_empty" and trusted is not None and self.config.get(
                CONF_RECOVERY_LIMIT, DEFAULT_RECOVERY_LIMIT
            ):
                seconds = int(
                    self.config.get(CONF_ROOM_EMPTY_RECOVERY)
                    or DEFAULT_ROOM_EMPTY_RECOVERY
                )
                floor = self._recovery_floor(
                    trusted, comfort_temperature, room_temperature, seconds
                )
                if floor > reduced:
                    reduced = min(floor, comfort_temperature)
                    floor_targets.append(reduced)
                    status = (
                        "Raum leer – nur bis "
                        + f"{reduced:.1f}".replace(".", ",")
                        + f" °C abgesenkt, in {seconds // 60} min wieder warm"
                    )
            reduced_comfort = (status, reduced)
        long_absence_temperature: float | None = None
        frost_after = int(
            self.config.get(CONF_FROST_AFTER_ABSENCE) or DEFAULT_FROST_AFTER_ABSENCE
        )
        if (
            frost_after > 0
            and self._absent_since is not None
            and (dt_util.utcnow() - self._absent_since).total_seconds() >= frost_after
        ):
            long_absence_temperature = (
                float(frost_value)
                if frost_value is not None
                else off_temperature
                if off_temperature is not None
                else eco_temperature
            )
        forecast_items = await self._async_get_forecast_items()
        # 0.21.0: in a frost night only half the setback, so walls cool less
        # and the morning start after the boiler's night pause is safe.
        frost_night: float | None = None
        if not schedule_active and self.config.get(
            CONF_FROST_NIGHT_SETBACK, DEFAULT_FROST_NIGHT_SETBACK
        ):
            lowest = min_forecast_temperature(
                forecast_items, dt_util.now(), FROST_NIGHT_HOURS
            )
            if lowest is not None and lowest <= FROST_NIGHT_TEMPERATURE:
                raised = frost_night_eco(eco_temperature, comfort_temperature)
                if raised > eco_temperature:
                    eco_temperature = raised
                    frost_night = lowest
        limit_basis, limit_source = self._heating_limit_basis(
            outdoor_temperature, forecast_items
        )
        limit_value = self.config.get(CONF_HEATING_LIMIT_TEMPERATURE)
        if (
            limit_basis is None
            and limit_value is not None
            and self.config.get(CONF_HEATING_LIMIT_FALLBACK_OFF)
        ):
            # No outdoor temperature at all: heat or not, as configured.
            self._heating_limit_reached = True
            limit_source = "fallback"
        else:
            self._heating_limit_reached = evaluate_heating_limit(
                limit_basis,
                None if limit_value is None else float(limit_value),
                self._heating_limit_reached,
                HEATING_LIMIT_HYSTERESIS,
            )
        # 0.21.0: "Heute heizen" (house) and a cold snap lift the heating limit;
        # the limit's own state keeps its hysteresis underneath.
        house = self._house()
        self._cold_snap, cold_snap_mean = (
            evaluate_cold_snap(
                self._outdoor_history,
                dt_util.utcnow(),
                None if limit_value is None else float(limit_value),
                self._cold_snap,
                hours=COLD_SNAP_HOURS,
                below=COLD_SNAP_BELOW,
                release=COLD_SNAP_RELEASE,
                min_span_seconds=COLD_SNAP_MIN_SPAN_SECONDS,
            )
            # Only where the forecast decides: the measured past then shows
            # a cold front the forecast mean has not caught up with.
            if self.config.get(CONF_COLD_SNAP, DEFAULT_COLD_SNAP)
            and limit_source == "forecast"
            else (False, None)
        )
        limit_lifted: str | None = None
        if self._heating_limit_reached:
            if house is not None and house.heat_today_active():
                limit_lifted = "heat_today"
            elif self._cold_snap:
                limit_lifted = "cold_snap"
        limit_reached = self._heating_limit_reached and limit_lifted is None
        if heating_season and not self._room_fallback and self.config.get(
            CONF_OUTDOOR_WARMER_STOP, DEFAULT_OUTDOOR_WARMER_STOP
        ):
            # Judged by the current outdoor value, not the heating limit's
            # average: a warm afternoon outside needs no heat inside.
            self._outdoor_warmer = evaluate_outdoor_warmer(
                outdoor_temperature,
                room_temperature,
                self._outdoor_warmer,
                float(
                    self.config.get(
                        CONF_OUTDOOR_WARMER_MARGIN, DEFAULT_OUTDOOR_WARMER_MARGIN
                    )
                    or 0.0
                ),
                OUTDOOR_WARMER_HYSTERESIS,
            )
        else:
            self._outdoor_warmer = False

        # Valve readings are not the room temperature: never learn from them.
        if not self._room_fallback:
            await self._evaluate_pending_forecast(
                now=dt_util.utcnow(),
                room_temperature=room_temperature,
                schedule_active=schedule_active,
                present=present,
                window_open=window_open,
            )

            await self._learn(
                room_temperature,
                climate_state,
                window_open=window_open,
                schedule_active=schedule_active,
                eco_temperature=eco_temperature,
            )

        self._next_event = next_event
        if self._preheat_event is not None and self._preheat_event != next_event:
            self._preheat_event = None
        # Durations to the next block are taken in UTC: two local times on
        # either side of a clock change subtract to the wrong length.
        utc_now = dt_util.utcnow()
        forecast_condition = select_forecast_condition(
            forecast_items, next_event, utc_now
        )
        forecast_temperature = select_forecast_temperature(
            forecast_items, next_event, utc_now
        )
        if forecast_temperature is not None and next_event is not None:
            forecast_temperature = round(
                forecast_temperature
                + self._forecast_correction(outdoor_temperature, next_event),
                1,
            )
        quick = self._quick_target(
            comfort_temperature,
            eco_temperature,
            frost_value,
            off_temperature,
            away_temperature,
            max_temperature,
        )
        maintenance_temperature: float | None = None
        if quick is not None and quick[0] == "quick_maintenance":
            maintenance_temperature = quick[2]
        max_preheat = int(
            self.config.get(CONF_MAX_PREHEAT_MINUTES, DEFAULT_MAX_PREHEAT_MINUTES)
        )
        preheat_limit = self._preheat_limit(max_preheat, next_event)
        # The weather at the next comfort start; the sun is not counted on.
        event_view = (
            None
            if view is None
            else view.with_weather(outdoor=forecast_temperature, solar_kw=0.0)
        )
        setback_floor: float | None = None
        if (
            event_view is not None
            and trusted is not None
            and self.config.get(CONF_RECOVERY_LIMIT, DEFAULT_RECOVERY_LIMIT)
            and self._absence != "house_empty"
            and not limit_reached
        ):
            setback_floor = self._recovery_floor(
                event_view, comfort_temperature, room_temperature, max_preheat * 60
            )
            previous = self._setback_floor
            if (
                previous is not None
                and abs(setback_floor - previous) < SETBACK_FLOOR_STEP - 1e-9
            ):
                setback_floor = previous
        self._setback_floor = setback_floor
        # 0.22.0: no setback while the room cannot catch up, mould floor.
        extra_floor, extra_reason = (None, None)
        if (
            heating_season
            and self._absence != "house_empty"
            and not limit_reached
            and not schedule_active
        ):
            extra_floor, extra_reason = self._extra_floor(comfort_temperature)
            if extra_floor is not None and (
                setback_floor is None or extra_floor > setback_floor
            ):
                setback_floor = extra_floor
            else:
                extra_floor = extra_reason = None
        if setback_floor is not None:
            floor_targets.append(setback_floor)
        self._bias_context = (
            forecast_temperature
            if forecast_temperature is not None
            else outdoor_temperature,
            max(0.0, comfort_temperature - room_temperature),
        )
        decision = decide_heating_target(
            now=utc_now,
            schedule_active=schedule_active,
            next_event=next_event,
            room_temperature=room_temperature,
            outdoor_temperature=outdoor_temperature,
            comfort_temperature=comfort_temperature,
            eco_temperature=eco_temperature,
            heating_rate_c_per_hour=self.effective_heating_rate,
            cooling_rate_c_per_hour=self.effective_cooling_rate,
            # A sunny forecast shortens preheating only when the sun then
            # shines on the room's own facade (0.21.0).
            forecast_condition=(
                None
                if next_event is not None and self._facade_sun(next_event) is False
                else forecast_condition
            ),
            forecast_temperature=forecast_temperature,
            max_preheat_minutes=preheat_limit,
            lead_bias_minutes=self._lead_bias(),
            window_open=window_open,
            present=present,
            preheat_started=self._preheat_event is not None,
            away_temperature=away_temperature,
            heating_limit_reached=limit_reached,
            window_temperature=None if window_value is None else float(window_value),
            frost_protection_temperature=(
                None if frost_value is None else float(frost_value)
            ),
            heating_season=heating_season,
            outdoor_warmer=self._outdoor_warmer,
            off_temperature=off_temperature,
            boost_temperature=boost_temperature,
            maintenance_temperature=maintenance_temperature,
            reduced_comfort=reduced_comfort,
            long_absence_temperature=long_absence_temperature,
            overshoot=self.overshoot,
            room_model=event_view,
            setback_floor=setback_floor,
            household_present=(
                self._household_present
                and bool(
                    self.config.get(CONF_PREHEAT_WHEN_HOME, DEFAULT_PREHEAT_WHEN_HOME)
                )
            ),
            quick_mode=self._learn_run(room_temperature, max_temperature)
            or (None if maintenance_temperature is not None else quick)
            or self._force_target(comfort_temperature, eco_temperature)
            or self._house_target(
                comfort_temperature=comfort_temperature,
                eco_temperature=eco_temperature,
                away_temperature=away_temperature,
                frost_value=frost_value,
                room_temperature=room_temperature,
                outdoor_temperature=outdoor_temperature,
            ),
        )
        if decision.mode == "window" and window_drop and not self._window_open:
            end = dt_util.as_local(self._drop_until).strftime("%H:%M")
            decision = replace(
                decision,
                status=f"Temperatursturz – Fenster vermutlich offen (bis {end} Uhr)",
            )
        if decision.mode == "maintenance" and quick is not None:
            decision = replace(decision, status=quick[1])
        if decision.mode == "boost":
            end = dt_util.as_local(self.boost_until).strftime("%H:%M")
            decision = replace(decision, status=f"Boost bis {end} Uhr")
        if decision.mode == "heating_limit" and limit_source in ("forecast", "history"):
            span = "nächste 2 Tage" if limit_source == "forecast" else "letzte 2 Tage"
            value = f"{limit_basis:.1f}".replace(".", ",")
            decision = replace(
                decision,
                status=f"Heizgrenze erreicht (Ø {span} {value} °C) – abgesenkt",
            )
        if (
            extra_reason is not None
            and decision.mode == "eco"
            and decision.target_temperature is not None
            and abs(decision.target_temperature - extra_floor) < 1e-6
        ):
            decision = replace(
                decision,
                status=self._extra_floor_status(
                    decision.status, extra_reason, extra_floor
                ),
            )
        if self._alarm_reason is not None and decision.mode in ("eco", "preheat"):
            decision = replace(decision, status=self._alarm_status(decision.status))
        if frost_night is not None and decision.mode == "eco":
            value = f"{frost_night:.0f}".replace("-", "−")
            decision = replace(
                decision,
                status=f"{decision.status} – Frostnacht ({value} °C): halb abgesenkt",
            )
        if limit_lifted is not None and decision.mode in (
            "comfort", "preheat", "eco", "homecoming"
        ):
            if limit_lifted == "heat_today":
                end = dt_util.as_local(house.heat_today_until).strftime("%H:%M")
                lifted = f"Heute heizen bis {end} Uhr"
            else:
                value = f"{cold_snap_mean:.1f}".replace(".", ",")
                lifted = f"Kälteeinbruch (Ø {COLD_SNAP_HOURS} h {value} °C)"
            decision = replace(
                decision, status=f"{decision.status} – Heizgrenze aufgehoben: {lifted}"
            )
        if cold_raise and decision.mode in ("comfort", "preheat", "homecoming"):
            decision = replace(
                decision,
                status=f"{decision.status} (+"
                + f"{cold_raise:.1f}".replace(".", ",")
                + " °C wegen Kälte)",
            )
        decision = self._early_stop(
            decision,
            room_temperature=room_temperature,
            comfort_temperature=comfort_temperature,
            eco_temperature=eco_temperature,
            next_event=next_event,
            schedule_active=schedule_active,
            view=trusted,
        )
        decision = self._departure_stop(
            decision,
            room_temperature=room_temperature,
            comfort_temperature=comfort_temperature,
            eco_temperature=eco_temperature,
            view=trusted,
        )
        decision = self._sun_pause(
            decision, room_temperature, eco_temperature, trusted
        )
        decision = self._solar_ahead(
            decision, room_temperature, eco_temperature, trusted
        )
        reachable = (
            None if trusted is None else round(trusted.reachable(room_temperature), 1)
        )
        trend = temperature_trend(self._trend_samples, TREND_MIN_SPAN_SECONDS)
        if (
            reachable is not None
            and trusted is not None
            and trend is not None
            and trend > trusted.rate(room_temperature, 1.0) + REACH_TREND_MARGIN
        ):
            # The room warms faster than the model allows (a new room whose
            # model was learned under other control): no forecast from it.
            reachable = None
        if (
            reachable is not None
            and decision.target_temperature is not None
            and decision.mode in _REACH_MODES
            and decision.target_temperature > reachable + 0.2
        ):
            decision = replace(
                decision,
                status=f"{decision.status} – heute erreichbar ca. "
                + f"{reachable:.1f}".replace(".", ",")
                + " °C",
            )
        decision = self._supply_wait(
            decision,
            comfort_temperature=comfort_temperature,
            eco_temperature=eco_temperature,
            schedule_active=schedule_active,
        )
        decision = self._bundle_holding(decision, room_temperature)
        decision = self._homecoming_preheat(
            decision,
            room_temperature=room_temperature,
            outdoor_temperature=outdoor_temperature,
            comfort_temperature=comfort_temperature,
            schedule_active=schedule_active,
            next_event=next_event,
            view=event_view,
            max_preheat=preheat_limit,
        )
        if decision.mode == "preheat":
            self._preheat_event = next_event
        floor_hold = (
            decision.mode in ("eco", "away_reduced")
            and decision.target_temperature is not None
            and any(
                abs(decision.target_temperature - floor) < 1e-6
                for floor in floor_targets
            )
        )
        if (
            self.room_offset
            and decision.target_temperature is not None
            and decision.mode not in _NO_OFFSET_MODES
        ):
            decision = replace(
                decision,
                target_temperature=decision.target_temperature + self.room_offset,
            )

        if not self._room_fallback:
            self._update_pending_forecast(
                now=dt_util.utcnow(),
                next_event=next_event,
                projected_temperature=decision.projected_temperature,
                schedule_active=schedule_active,
                present=present,
                window_open=window_open,
            )

        target_temperature = self._fit_to_thermostat(
            decision.target_temperature,
            climate_state,
            round_up=floor_hold,
        )

        result: dict[str, Any] = {
            "status": decision.status,
            "mode": decision.mode,
            "target_temperature": target_temperature,
            "current_setpoint": self._climate_setpoint(climate_state),
            "room_temperature": room_temperature,
            "room_temperature_source": (
                "thermostats" if self._room_fallback else "sensor"
            ),
            "outdoor_temperature": outdoor_temperature,
            "heating_rate": self.effective_heating_rate,
            "cooling_rate": self.effective_cooling_rate,
            "preheat_minutes": decision.preheat_minutes,
            "projected_temperature": decision.projected_temperature,
            "forecast_condition": forecast_condition,
            "forecast_temperature": forecast_temperature,
            "solar_adjustment_minutes": decision.solar_adjustment_minutes,
            "preheat_parts": decision.preheat_parts,
            "cold_comfort_raise": cold_raise,
            "preheat_breakdown": (
                preheat_parts_text(decision.preheat_parts)
                if decision.preheat_parts
                else None
            ),
            "schedule_active": schedule_active,
            "active_schedule": schedule_id,
            "eco_temperature": eco_temperature,
            "schedule_eco_temperature": slot_eco,
            "absence": self._absence,
            "room_offset": self.room_offset,
            "temperature_trend": (
                None if self._room_fallback else self._track_trend(room_temperature)
            ),
            "absent_since": (
                self._absent_since.isoformat() if self._absent_since else None
            ),
            "next_event": next_event.isoformat() if next_event else None,
            "window_open": window_open,
            "window_contact_open": window_contact_open,
            "heating_season": heating_season,
            "comfort_temperature": comfort_temperature,
            "schedule_comfort_temperature": slot_comfort,
            "boost_until": (
                self.boost_until.isoformat() if self.boost_until is not None else None
            ),
            "quick_mode": self.current_quick_mode,
            "quick_until": (
                self.quick_until.isoformat() if self.quick_until is not None else None
            ),
            "heating_limit_reached": self._heating_limit_reached,
            "heating_limit_lifted": limit_lifted,
            "cold_snap": self._cold_snap,
            "cold_snap_mean": cold_snap_mean,
            "frost_night": frost_night,
            "facade": self.config.get(CONF_FACADE),
            "sun_on_facade": self._facade_sun(),
            "outdoor_warmer": self._outdoor_warmer,
            "heating_limit_basis": limit_basis,
            "heating_limit_source": limit_source,
            "paused_features": sorted(paused),
            "house_calendar": house_event,
            "overshoot": self.overshoot,
            "present": present,
            "presence_status": presence_status,
            "enabled": self.enabled,
            "decision_status": decision.status,
            "control_error": False,
            "manual_override": False,
            "proximity_status": self._proximity_status,
            "proximity_distance_m": self._proximity_distance_m,
            "proximity_direction": self._proximity_direction,
            "proximity_age_seconds": self._proximity_age_seconds,
            "reachable_temperature": reachable,
            "setback_floor": setback_floor,
            **self._learning_diagnostics(),
            **self._model_diagnostics(view),
        }

        if self._room_fallback:
            result["status"] = (
                f"{result['status']} – Raumfühler nicht verfügbar, "
                "Ersatzwert aus den Thermostaten"
            )
        result["valve_maintenance"] = None
        result["radiator_test"] = (
            self.radiator_test_result["text"] if self.radiator_test_result else None
        )
        if decision.mode == "maintenance":
            # The valves are fully open anyway; a pending start is dropped.
            self._maintenance_requested = False
        if (
            self.enabled
            and decision.mode != "maintenance"
            and await self._run_valve_maintenance(window_open, result)
        ):
            return result
        if self.enabled and await self._run_radiator_test(window_open, result):
            return result
        if self.enabled and decision.target_temperature is not None:
            await self._apply_target(
                decision.mode, decision.target_temperature, room_temperature, result
            )
            # Only watch while the thermostats really got the target: not with
            # an open window, a manual override or every thermostat off.
            # Only what the radiators can reach at all is a fair target.
            watch_target = target_temperature
            if reachable is not None and watch_target is not None:
                watch_target = min(watch_target, reachable - RECOVERY_REACH_MARGIN)
            self._update_heating_watchdog(
                watch_target,
                room_temperature,
                watch=bool(result.get("thermostat_setpoints"))
                and not (window_open or result["manual_override"])
                and decision.mode not in ("maintenance", "learn_run"),
            )
        else:
            self._update_heating_watchdog(None, room_temperature, watch=False)
            self._written.clear()
            self._calibration.clear()
            self._maintenance_started = None
            self._radiator_test = None
            self._manual_override = None
            self._skip_closed.clear()
            self._divergent_since.clear()
            self._divergence = {}
            self._stuck_hot = {}
            for entity_id in sorted(self._maintenance_woken):
                await self._call(
                    "climate", "set_hvac_mode", {"entity_id": entity_id, "hvac_mode": "off"}
                )
            self._maintenance_woken.clear()

        return result
