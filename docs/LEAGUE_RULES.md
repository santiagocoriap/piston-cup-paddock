# League rules

Date: October 11, 2026

Status: Adopted for the first release. Ticket #2 records these decisions.

These rules are the default rules version for a new season. An admin can change them for one season. The app must calculate with these values and must not invent other values.

## Points

| Position | Points |
| --- | --- |
| 1 | 25 |
| 2 | 18 |
| 3 | 15 |
| 4 | 12 |
| 5 | 10 |
| 6 | 8 |
| 7 | 6 |
| 8 | 4 |
| 9 | 2 |
| 10 | 1 |
| 11 and lower | 0 |

- There is no bonus for pole position or for the fastest lap.
- Only race sessions give points. Practice and qualifying give no points.

## Classification

- There is no minimum distance. Each driver who starts the race is classified, also after a DNF.
- A DNF driver gets the points for their classified position.
- A DNS driver gets 0 points.
- A DSQ driver gets the points for the last classified position of that race.

## Season tiebreaker

If two or more drivers have equal points, the app compares their results in this order:

1. The number of wins.
2. The number of 2nd places.
3. The number of 3rd places, and so on for each lower position.

If all counts are equal, the drivers share the position.

## Ballast and restrictor

Only a race win adds ballast and restrictor. The step depends on the number of race wins of the driver in the current season.

| Season win | Ballast added | Restrictor added |
| --- | --- | --- |
| 1st | +10 kg | +2 % |
| 2nd | +10 kg | +2 % |
| 3rd | +5 kg | +1 % |
| 4th and later | +3 kg | +1 % |

- The maximum is 45 kg and 5 %.
- The values add up. Each new value applies from the next round.
- A finish of 2nd or lower removes 3 kg and 1 %. A DNF and a DSQ count as a finish of 2nd or lower. The values never go below 0.
- A removal does not change the win count. Example: 3 wins give 25 kg. A 2nd place gives 22 kg. The next win is the 4th season win and adds 3 kg, so the value is 25 kg.
- A driver who does not start a round (DNS or absent) keeps the same values.
- All values and win counts go back to 0 at the start of each season.

Examples for a driver who only wins:

| Season wins | Ballast | Restrictor |
| --- | --- | --- |
| 1 | 10 kg | 2 % |
| 2 | 20 kg | 4 % |
| 3 | 25 kg | 5 % |
| 4 | 28 kg | 5 % |
| 8 | 40 kg | 5 % |
| 9 | 43 kg | 5 % |
| 10 | 45 kg | 5 % |

## Official results and protests

- The app publishes provisional results first.
- An admin approves the results to make them official.
- Drivers have 1 hour to send a protest after the provisional results appear. An admin can change this time for a season.

## Restarts

- Only restarts of a race session count. Restarts in practice or qualifying do not count.
- The driver who crashes first in the abandoned start causes the restart.
- An admin confirms the responsible driver. The app can suggest the driver from the first collision in the data, but it does not confirm the driver.
- A restart for a server or technical problem has no responsible driver.
- The server collector restarts the race by itself after a first-lap incident: a heavy collision, a cut penalty, or a false start. A collision is heavy when a car has new damage (a wheel with any damage, a red engine or gearbox, or 3 or more orange parts (a body side counts only with other parts, never alone)) or lost a lot of speed, or when a car ends outside the track, or when a car flips onto its side or roof (this also counts with no collision). A light touch is not a restart. After the first car has done 90% of lap 1, the race is not restarted by itself. After a crash or a cut penalty, the collector waits 5 seconds and then throws the red flag. Only a false start gets the red flag at once, because a drive through is worth nothing with about 6 drivers. Drivers see the red flag and a countdown of 10 seconds before the restart. The app suggests the driver of the incident. An admin still confirms the driver.

## Track records

- Qualifying records and race records are separate boards.
- A race record comes only from the accepted race start, after the results are official.
- Laps from abandoned starts do not become records.
- A qualifying lap counts after the race result of the same round is official.
- An invalid lap (a cut, or a lap that an admin marks as invalid) and the race laps of a DSQ driver do not become records. They stay in the record history with the reason.
- Equal times give a shared record.

## Safety rating

The league agreed to rules version `safety-1` on 2026-10-12. Rules version `safety-2` replaces it on 2026-11-08.

- Incidents of every start count: the qualifying, the abandoned race starts, and the accepted race start. A crash before a restart counts.
- Incidents come from the collision events of the server collector, grouped as in "Incidents" (3 seconds, shared car).
- Incident points for each driver in an incident:
  - Contact with the track or a wall: 1 point.
  - Contact with another car: 2 points for each car in the contact.
  - An impact faster than 100 km/h counts double.
- Exposure is laps driven in the qualifying and the race, from the result files.
- The rating starts at 2.50. It stays between 0.00 and 4.99.
- As in iRacing, the rating compares incidents with the distance driven. Different from iRacing, the target is the field of the same round, not a fixed number:
  - Driver rate = the incident points of the driver ÷ the laps of the driver.
  - Field rate = the incident points of all drivers ÷ the laps of all drivers, in the same round.
  - Score = (field rate − driver rate) ÷ field rate, from −1 to +1. No incidents give +1. The field rate gives 0. Twice the field rate or more gives −1.
  - When the field has no incidents, a driver with no incidents gets +1.
- Change = 0.40 × score × (laps ÷ 20, at most 1).
  - A gain is multiplied by (4.99 − rating) ÷ 2.49. A loss is multiplied by rating ÷ 2.50. So the changes get smaller near the ends, and 0.00 is hard to reach.
- A driver is provisional until 50 rated laps.
- A round without collector events gives no change. Its status is unknown, not zero incidents.
- Incident points are not blame. Steward decisions and restarts caused stay separate.

## Career level

- Career points are the official points of a driver in all seasons and championships. They do not reset at the end of a season.
- Career level = 1 + (career points ÷ 100), rounded down. For example, 250 points give level 3.
- An admin can add or take away career points, or reset the count to zero, with a reason. The race history does not change.

## Cancelled rounds

The league agreed to this rule on 2026-10-12.

- An admin cancels a round with a reason. A cancelled round gives no points to anyone, and its result does not count in the standings.
- A cancelled round does not change ballast or restrictor. The next round uses the same values.
- A cancelled round counts as a played round for the title math, so it is not a remaining round.
- An admin can restore a cancelled round with a reason. Its result then counts again.
- A cancelled qualifying session gives no pole bonus: the admin enters the result with no pole.
