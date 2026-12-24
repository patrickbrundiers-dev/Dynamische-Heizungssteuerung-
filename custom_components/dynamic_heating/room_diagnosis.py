"""Kalter Raum (0.22.0): why a room stays cold, and what follows from it.

Pure Python without Home Assistant imports, like ``model``.

``ComfortHistory`` keeps, per local day, how long the room was in comfort
and how much of that it stayed clearly below its target with the valves
(nearly) fully open. A room that does so on most of the last days cannot
catch up after a setback; ``holding`` then keeps it from setting back at
night (option "Nicht absenken, wenn der Raum nicht aufholt").

``cold_room_verdict`` turns what the room already knows (radiator test,
valve temperatures, central heating, unusual heat loss, heating curve) into
one verdict with a German text.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from .anomaly import HEAT, LOSS
from .radiator import SUPPLY_COLD, TEST_COLD, TEST_WARM_ROOM_COLD

# Comfort time counts as "short" while the room is this far below target ...
SHORT_GAP = 0.5
# ... and the heat demand (percent) is at least this high.
SHORT_DEMAND = 90.0
# A day is judged with at least this much comfort time (hours) and counts as
# short when at least this share of it was short.
JUDGE_MIN_HOURS = 1.0
SHORT_DAY_SHARE = 0.5
# Of the last WINDOW_DAYS judged days (today not included): holding starts
# with START_DAYS short days and ends with at most RELEASE_DAYS.
WINDOW_DAYS = 5
START_DAYS = 3
RELEASE_DAYS = 1
KEEP_DAYS = 14
# A radiator test counts for the verdict this long (days).
TEST_VALID_DAYS = 14
# One push about a cold room per this many days.
PUSH_EVERY_DAYS = 7

OK = "ok"
UNKNOWN = "unknown"
NO_RESPONSE = "valve_no_response"
RADIATOR_COLD = "radiator_cold"
NO_SUPPLY = "no_supply"
HEAT_LOSS = "heat_loss"
RADIATOR_WEAK = "radiator_weak"
FLOW_TOO_LOW = "flow_too_low"

PROBLEMS = (NO_RESPONSE, RADIATOR_COLD, NO_SUPPLY, HEAT_LOSS, RADIATOR_WEAK, FLOW_TOO_LOW)


@dataclass(slots=True)
class ComfortHistory:
    """Comfort hours and short hours per local day (ISO date)."""

    days: dict[str, list[float]] = field(default_factory=dict)
    holding: bool = False
    pushed: str | None = None

    def observe(
        self,
        today: date,
        hours: float,
        *,
        mode: str | None,
        room: float | None,
        target: float | None,
        demand: float | None,
    ) -> None:
        """Add ``hours`` of the room's state."""
        if hours <= 0 or mode != "comfort" or room is None or target is None:
            return
        item = self.days.setdefault(today.isoformat(), [0.0, 0.0])
        item[0] += hours
        if (
            room < target - SHORT_GAP
            and demand is not None
            and demand >= SHORT_DEMAND
        ):
            item[1] += hours
        oldest = (today - timedelta(days=KEEP_DAYS)).isoformat()
        for key in [key for key in self.days if key < oldest]:
            del self.days[key]

    def judged(self, today: date) -> tuple[int, int]:
        """(judged days, short days) among the last WINDOW_DAYS before today."""
        judged = short = 0
        for back in range(1, WINDOW_DAYS + 1):
            item = self.days.get((today - timedelta(days=back)).isoformat())
            if item is None or item[0] < JUDGE_MIN_HOURS:
                continue
            judged += 1
            if item[1] / item[0] >= SHORT_DAY_SHARE:
                short += 1
        return judged, short

    def update_holding(self, today: date) -> bool:
        """Start or end holding from the judged days; the new state."""
        judged, short = self.judged(today)
        if not self.holding and short >= START_DAYS:
            self.holding = True
        elif self.holding and judged >= START_DAYS and short <= RELEASE_DAYS:
            self.holding = False
        return self.holding

    def push_due(self, today: date) -> bool:
        if self.pushed is None:
            return True
        try:
            last = date.fromisoformat(self.pushed)
        except ValueError:
            return True
        return (today - last).days >= PUSH_EVERY_DAYS

    def as_dict(self) -> dict:
        return {"days": self.days, "holding": self.holding, "pushed": self.pushed}

    @classmethod
    def from_dict(cls, data: object) -> ComfortHistory:
        result = cls()
        if not isinstance(data, dict):
            return result
        days = data.get("days")
        if isinstance(days, dict):
            for key, item in days.items():
                if (
                    isinstance(key, str)
                    and isinstance(item, list)
                    and len(item) == 2
                    and all(isinstance(value, int | float) for value in item)
                ):
                    result.days[key] = [float(item[0]), float(item[1])]
        result.holding = bool(data.get("holding"))
        pushed = data.get("pushed")
        result.pushed = pushed if isinstance(pushed, str) else None
        return result


def cold_room_verdict(
    *,
    short_days: int,
    judged_days: int,
    short_now: bool,
    valve_stuck: bool,
    test_code: str | None,
    test_text: str | None,
    radiator_supply: str | None,
    house_supply: str | None,
    unusual_kind: str | None,
    weak_radiators: list[str],
    curve_short: bool,
) -> tuple[str, str]:
    """(code, German text): why the room stays cold, or that it does not."""
    cold = short_days >= 2 or short_now
    if valve_stuck:
        return NO_RESPONSE, (
            "Ein Ventil nimmt keine Befehle an – Kindersicherung, Batterie und "
            "Funkverbindung prüfen."
        )
    if not cold:
        if judged_days == 0:
            return UNKNOWN, "Noch keine Komfortzeit ausgewertet."
        return OK, "Alles in Ordnung – der Raum wird in der Komfortzeit warm."
    if test_code == TEST_COLD:
        return RADIATOR_COLD, f"Heizkörpertest: {test_text}"
    if house_supply == SUPPLY_COLD:
        return NO_SUPPLY, (
            "Die Zentralheizung liefert gerade keine Wärme – an der Therme "
            "Betrieb, Nachtpause und Wassertemperatur prüfen."
        )
    if radiator_supply == SUPPLY_COLD:
        return RADIATOR_COLD, (
            "Ventil offen, aber der Heizkörper bleibt kalt – entlüften oder "
            "Ventilstift prüfen, danach den Heizkörpertest starten."
        )
    if weak_radiators:
        return RADIATOR_WEAK, (
            "Ein Heizkörper wird deutlich weniger warm als die anderen ("
            + ", ".join(weak_radiators)
            + ") – entlüften oder Voreinstellung am Ventil prüfen."
        )
    if unusual_kind == LOSS or test_code == TEST_WARM_ROOM_COLD:
        return HEAT_LOSS, (
            "Der Raum verliert ungewöhnlich viel Wärme – gekipptes Fenster, "
            "offene Tür oder kalte Außenwand?"
        )
    if unusual_kind == HEAT:
        return RADIATOR_COLD, (
            "Der Raum wird trotz offenem Ventil kaum wärmer – Heizkörper "
            "entlüften oder Ventilstift prüfen, danach den Heizkörpertest starten."
        )
    if curve_short or short_days >= 2:
        return FLOW_TOO_LOW, (
            "Der Heizkörper wird warm, reicht aber nicht – die Heizkurve der "
            "Therme etwas anheben (Niveau +2 bis +3 K)."
        )
    return OK, "Gerade unter dem Ziel, aber noch kein Muster erkennbar."


def replay_history(
    history: ComfortHistory,
    status: list[tuple[float, str | None, float | None, float | None]],
    rooms: list[tuple[float, float]],
    start: float,
    end: float,
    *,
    step: float = 900.0,
    local_date=None,
) -> int:
    """Feed recorded states into ``history`` on a fixed grid; steps used.

    ``status`` holds (timestamp, mode, target, demand), ``rooms`` (timestamp,
    room temperature), both sorted. ``local_date`` turns a timestamp into the
    local day.
    """
    used = 0
    si = ri = -1
    moment = start
    while moment < end:
        while si + 1 < len(status) and status[si + 1][0] <= moment:
            si += 1
        while ri + 1 < len(rooms) and rooms[ri + 1][0] <= moment:
            ri += 1
        if si >= 0 and ri >= 0:
            _, mode, target, demand = status[si]
            before = sum(item[0] for item in history.days.values())
            history.observe(
                local_date(moment),
                step / 3600,
                mode=mode,
                room=rooms[ri][1],
                target=target,
                demand=demand,
            )
            if sum(item[0] for item in history.days.values()) > before:
                used += 1
        moment += step
    return used
