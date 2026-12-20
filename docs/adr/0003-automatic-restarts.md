# 0003 Automatic restarts

Date: December 2, 2026

Status: Accepted

## Context

The league rule restarts a race after a crash in the first lap. An admin must see the crash, type the restart command, and later record the cause. The admin also drives, so the restart comes late or not at all, and the cause is lost.

Record 0002 says that the collector never restarts the AC server and never sends a command, other than the request for car positions.

## Decision

The collector restarts the race session by itself, with these limits:

1. **Triggers.** A collision with a car or the track at `restart_min_impact_kmh` (30 km/h) or more, a Real Penalty cut penalty, or a Real Penalty false start (a jump start penalty or DSQ). The collector reads the UDP events and the newest Real Penalty race log.
2. **Only the first lap of a race.** From the start lights until the first car completes lap 1, and at most `restart_window_seconds` (120 s) after the start.
3. **The data comes first.** The collector stores the restart event (`auto_restart`, with the cause and the drivers) in its spool before the countdown, and sends it to the app during the countdown. When the app does not answer, the restart still happens, and the event goes later.
4. **A red flag.** During a countdown of 10 seconds, the collector sends chat messages that start with "BANDERA ROJA". The Paddock script shows them as a red flag with the countdown.
5. **Two new commands only.** The chat message (`ACSP_BROADCAST_CHAT`) and the restart of the session (`ACSP_RESTART_SESSION`). The collector still never starts or stops the AC server.
6. **On by default, with a switch.** The setting `auto_restart` is on. "Reinicio automático" in the tray menu turns it off and on, and stops a countdown. There is no limit on the number of restarts.
7. **The app suggests, a steward decides.** The app uses the trigger for the reason and the responsible driver of the restart. The review status stays "pending".

## Update, December 14, 2026

- **The window** (item 2) ends when the first car has done 90% of lap 1 (`restart_window_percent`), from the car positions. Without positions, the old rule stays. A false start counts a moment before the lights.
- **The red flag** (item 4) comes 5 seconds after a crash or a cut penalty (`restart_crash_delay_seconds`), and at once after a false start. The restart comes 10 seconds after the red flag. With the Real Penalty interface on, Real Penalty also shows its red flag.
- **A heavy hit only** (item 1). The impact speed of the AC server event is not reliable (132 km/h for a car that moved at 5 km/h), so a collision is judged 5 seconds after it, for each car in it: the new damage that the Paddock script of each driver reports in a chat message (a wheel with any damage, a red engine or gearbox, or 3 or more orange parts; a body side never alone), the most speed lost in one second, a car outside the track, and a car on its side or upside down (always heavy, and also a trigger by itself, for a roll with no collision). The collision event comes 0 to 4 seconds after the impact, so the evidence is searched in the 6 seconds before the event. A light hit gets no red flag. Without a damage report and without speed data, the impact speed of the event still decides. The collector reads the chat messages of the script and never stores them.
- **No old restart.** A Real Penalty log is read one time and never again, a log line older than 10 seconds is ignored, a countdown stops when the session ends or a new one starts, and a restart that is more than 15 seconds late is cancelled. Before this, an old log that was the newest again made the collector read its old jump start as new, and restart the next start.

## Consequences

- A first-lap crash restarts the race in about 10 seconds, with no admin action.
- A false trigger (for example a Real Penalty jump start penalty that is wrong) also restarts the race. The tray switch stops it.
- A cut penalty in the first lap is rare: Real Penalty gives it after 3 cut warnings.
- The restart needs `server_udp_port`. Without it, the collector logs an error and the race continues.
