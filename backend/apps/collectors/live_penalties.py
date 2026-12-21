"""The penalties of the race that counts, from the live events of the Real Penalty interface.

The collector stores each event as "rp_event". The events have no lap, so the lap comes from the
lap_completed events of the same night. The Real Penalty log of the race has the same penalties.
The app shows the live ones, and uses the log to check them: see apps/imports/penalty_services.py.
"""

from collections import defaultdict
from datetime import timedelta

from apps.competition.models import Round
from apps.imports.real_penalty import LogPenalty

from .models import CollectorEvent

WINDOW = timedelta(hours=12)
RACE = 3  # The AC session type of a race.
# Real Penalty sends newSession when it starts, so an event of it close to the start of the race
# shows that the link ran from the beginning. Without it, a part of the race can be missing.
START_GAP = timedelta(seconds=30)


def penalty_name(code: str) -> str:
    """The name that the Real Penalty log gives to a penalty code."""
    if code == "dt":
        return "Drive Through"
    if code.startswith("sg") and code[2:].isdigit():
        return f"Stop & go {code[2:]} seconds"
    return code


def _driver(event: dict) -> tuple[str, str]:
    driver = event.get("driver") or {}
    return str(driver.get("guid") or ""), str(driver.get("name") or "")


def live_race_penalties(round_: Round) -> list[LogPenalty] | None:
    """The penalties of the last race start of the round night. None when the collector did not
    get the Real Penalty events of that start from its beginning: the log is the only source."""
    if round_.scheduled_at is None:
        return None
    events = list(
        CollectorEvent.objects.filter(
            token__championship_id=round_.season.championship_id,
            occurred_at__gte=round_.scheduled_at - WINDOW,
            occurred_at__lte=round_.scheduled_at + WINDOW,
            kind__in=["session_started", "lap_completed", "rp_event"],
        ).order_by("occurred_at", "token_id", "run_id", "seq")
    )
    new_sessions = [
        e.occurred_at
        for e in events
        if e.kind == "rp_event" and (e.data or {}).get("type") == "newSession"
    ]
    last: list[CollectorEvent] = []  # The events of the last race start, from its start.
    current: list[CollectorEvent] = []
    for event in events:
        if event.kind == "session_started":
            if current:
                last = current  # The race start ends at the next session start.
            is_race = (event.data or {}).get("type") == RACE
            current = [event] if is_race else []
        elif current:
            current.append(event)
    last = current or last
    if not last:
        return None
    started = last[0].occurred_at
    if not any(abs(at - started) <= START_GAP for at in new_sessions):
        return None  # Real Penalty can send newSession just before the AC server event.

    laps: dict[str, int] = defaultdict(int)
    found: list[LogPenalty] = []
    for event in last:
        data = event.data or {}
        if event.kind == "lap_completed":
            laps[str(data.get("guid") or f"car:{data.get('car_id')}")] += 1
            continue
        if event.kind != "rp_event":
            continue
        kind = data.get("type")
        guid, name = _driver(data)
        penalty = data.get("penalty") or {}
        if kind == "newPenalty":
            found.append(
                LogPenalty(
                    "new",
                    guid,
                    name,
                    event.occurred_at,
                    penalty=penalty_name(str(penalty.get("code", ""))),
                    cause=str(penalty.get("cause", "")),
                    lap=laps[guid] + 1,
                    penalty_id=str(penalty.get("id", "")),
                )
            )
        elif kind == "penaltyTaken":
            found.append(
                LogPenalty(
                    "taken",
                    guid,
                    name,
                    event.occurred_at,
                    penalty=penalty_name(str(penalty.get("code", ""))),
                    lap=laps[guid] + 1,
                    penalty_id=str(penalty.get("id", "")),
                )
            )
        elif kind == "endRace" and int(data.get("seconds_penalty") or 0) > 0:
            found.append(
                LogPenalty(
                    "time", guid, name, event.occurred_at, seconds=int(data["seconds_penalty"])
                )
            )
        elif kind == "dsq":
            found.append(
                LogPenalty("dsq", guid, name, event.occurred_at, cause=str(data.get("cause", "")))
            )
    return found
