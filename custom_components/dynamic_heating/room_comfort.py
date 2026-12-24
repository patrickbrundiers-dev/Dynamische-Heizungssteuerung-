"""Komfort mit weniger Handarbeit (0.23.0): alarm clock and "Mir ist kalt".

Part of the room coordinator (``DynamicHeatingCoordinator``); the methods
use its state.

* The phone's next alarm moves the morning comfort start: an alarm up to
  three hours before the next comfort block makes the room warm by then, one
  up to three hours after a block began holds the setback until the alarm
  (and preheats for it). Only alarms between 03:00 and 12:00 count.
* Every "Kurz wärmer" / "Mir ist kalt" is remembered for a week. After three
  in seven days a push suggests a higher comfort temperature, once in two
  weeks.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import State
from homeassistant.util import dt as dt_util

from .const import (
    ALARM_FROM_HOUR,
    ALARM_MAX_SHIFT_SECONDS,
    ALARM_TO_HOUR,
    CONF_ALARM_ENTITY,
    CONF_COMFORT_TEMPERATURE,
    DEFAULT_COMFORT_TEMPERATURE,
    WARM_PRESS_DAYS,
    WARM_PRESS_SUGGEST,
    WARM_PRESS_SUGGEST_EVERY_DAYS,
)


def alarm_shift(
    now: datetime,
    alarm: datetime | None,
    *,
    schedule_active: bool,
    next_event: datetime | None,
    block_started: datetime | None,
    from_hour: int = ALARM_FROM_HOUR,
    to_hour: int = ALARM_TO_HOUR,
    max_shift: float = ALARM_MAX_SHIFT_SECONDS,
) -> tuple[bool, datetime | None, str | None]:
    """(schedule_active, next_event, reason) after looking at the alarm.

    reason is "earlier", "later" or None (nothing changed).
    """
    if alarm is None or alarm <= now:
        return schedule_active, next_event, None
    local_hour = dt_util.as_local(alarm).hour
    if not from_hour <= local_hour < to_hour:
        return schedule_active, next_event, None
    if (
        not schedule_active
        and next_event is not None
        and alarm < next_event
        and (next_event - alarm).total_seconds() <= max_shift
    ):
        return False, alarm, "earlier"
    if (
        schedule_active
        and block_started is not None
        and alarm > block_started
        and (alarm - block_started).total_seconds() <= max_shift
    ):
        return False, alarm, "later"
    return schedule_active, next_event, None


def _alarm_time(state: State | None) -> datetime | None:
    if state is None or state.state in ("unknown", "unavailable", ""):
        return None
    moment = dt_util.parse_datetime(state.state)
    return None if moment is None or moment.tzinfo is None else dt_util.as_utc(moment)


class ComfortMixin:
    """Alarm clock comfort and the "Mir ist kalt" memory."""

    warm_presses: list[str]
    warm_suggested: str | None
    _alarm_reason: str | None = None
    _alarm_at: datetime | None = None

    def _alarm_view(
        self,
        schedule_state: State,
        schedule_active: bool,
        next_event: datetime | None,
    ) -> tuple[bool, datetime | None]:
        """Move the morning comfort start to the alarm, if one is set."""
        entity_id = self.config.get(CONF_ALARM_ENTITY)
        if not entity_id:
            self._alarm_reason = self._alarm_at = None
            return schedule_active, next_event
        alarm = _alarm_time(self.hass.states.get(entity_id))
        block_started = (
            dt_util.as_utc(schedule_state.last_changed)
            if schedule_active and schedule_state.state == "on"
            else None
        )
        active, event, reason = alarm_shift(
            dt_util.utcnow(),
            alarm,
            schedule_active=schedule_active,
            next_event=next_event,
            block_started=block_started,
        )
        self._alarm_reason = reason
        self._alarm_at = alarm
        return active, event

    def _alarm_status(self, status: str) -> str:
        if self._alarm_reason is None or self._alarm_at is None:
            return status
        clock = dt_util.as_local(self._alarm_at).strftime("%H:%M")
        if self._alarm_reason == "earlier":
            return f"{status} – Wecker {clock} Uhr: früher warm"
        return f"{status} – Wecker {clock} Uhr: Komfort erst dann"

    def _alarm_result(self, result: dict[str, Any]) -> None:
        result["alarm"] = (
            dt_util.as_local(self._alarm_at).isoformat() if self._alarm_at else None
        )
        result["alarm_shift"] = self._alarm_reason

    def _note_warm_press(self) -> str | None:
        """Remember a press; a suggestion text when it is time for one."""
        now = dt_util.now()
        oldest = now - timedelta(days=WARM_PRESS_DAYS)
        presses = [
            item for item in self.warm_presses
            if (moment := dt_util.parse_datetime(item)) is not None and moment >= oldest
        ]
        presses.append(now.isoformat())
        self.warm_presses = presses
        if len(presses) < WARM_PRESS_SUGGEST:
            return None
        if self.warm_suggested:
            last = dt_util.parse_datetime(self.warm_suggested)
            if last is not None and now - last < timedelta(
                days=WARM_PRESS_SUGGEST_EVERY_DAYS
            ):
                return None
        self.warm_suggested = now.isoformat()
        comfort = float(
            self.config.get(CONF_COMFORT_TEMPERATURE, DEFAULT_COMFORT_TEMPERATURE)
        )
        value = f"{comfort:.1f}".replace(".", ",")
        higher = f"{comfort + 0.5:.1f}".replace(".", ",")
        return (
            f"Diese Woche {len(presses)}-mal „Kurz wärmer“ bzw. „Mir ist kalt“. "
            f"Komforttemperatur von {value} auf {higher} °C anheben? "
            "(Raum-Einstellungen → Temperaturen)"
        )
