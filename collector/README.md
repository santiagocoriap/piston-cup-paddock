# Server collector

The collector runs on the computer of the AC server. It sends new result files and Real Penalty logs to the app. It can also listen to the UDP plugin events.

The collector only reads, with three exceptions: "Enviar al servidor" (off by default), the request for car positions (off by default), and the automatic restarts (on by default). See below. If the app is not available, the collector keeps the files and sends them later.

## Install (Windows program)

1. In the app, open the championship page. In "Colectores", make a key.
2. Click "Descargar colector". You get `paddock-collector.zip`. The key is in it, so keep it secret.
3. Unzip it on the server computer, for example to `C:\PaddockCollector`.
4. Double-click `instalar.bat`. A setup window opens. It finds Assetto Corsa in the Steam folders, and from it the results folder, Real Penalty, the Real Penalty logs, and the newest Content Manager preset. Each field has a "Buscar…" button.
5. Click "Guardar". The shortcut "Iniciar Paddock" comes on the desktop.

The window also has "Recibir los datos en vivo del servidor a través de Real Penalty", on by default. Real Penalty gets the UDP events of the server, and it sends a copy to the collector on port 12000 (`[Plugins_Relay]` in the Real Penalty `settings.ini`, with a copy of the old file as `settings.ini.paddock-backup`). The laps of the Paddock script need these events to match. Real Penalty reads the change at its next start.

To change the folders later, click the icon next to the clock, then "Configurar…". Or run `paddock-collector.exe --setup`. The program also shows the window when the results folder is missing.

Windows SmartScreen can show "Windows protected your PC", because the program has no code signature. Click "More info", then "Run anyway".

To remove the shortcut, double-click `desinstalar.bat`.

### Before each race

Open "Iniciar Paddock" in place of Real Penalty. It starts Real Penalty in its own window, and the collector with no window. Then start the server in Content Manager as before.

- The collector does not start with Windows. It runs only for the race night.
- It stops by itself 15 minutes after the AC server stops, when it sent everything (`stop_after_minutes`). The wait is always longer than the wait for the last Real Penalty log.
- If the server never starts, it stops after 6 hours.
- A second click finds the first collector and does not start one more. It still starts Real Penalty when Real Penalty does not run.
- The log is `collector.log`, next to `collector.ini`. A wrong `collector.ini` shows a message.
- While it runs, an icon next to the Windows clock shows the state. A click on the icon opens a menu: "Reinicio automático" (on or off), "Configurar…" (the setup window, then the collector starts again), "Abrir registro", and "Salir".

### The Real Penalty web filter

Real Penalty 4.09.02 reads the AC server web page `/ENTRY` every few seconds. Sometimes that page shows "DC" (disconnected) for a driver who still drives. Real Penalty then closes the driver and the link to the driver's app. Real Penalty then adds the driver again with no app link and kicks the driver: "Client app not active". The kick happens again at each rejoin, until a new session starts.

The collector stops this loop with a filter:

1. Before it starts Real Penalty, the collector copies the server `server_cfg.ini` to `server_cfg.paddock.ini` in the Real Penalty folder. The copy has the port of the filter (`HTTP_PORT=47616`).
2. It sets `AC_CFG_FILE` in the Real Penalty `settings.ini` to that copy.
3. Real Penalty reads the web pages through the filter. The filter changes "DC" to a ping only while the server still sends the positions of that car. A driver who really leaves sends no positions, so the "DC" stays.
4. When the collector stops, it sets `AC_CFG_FILE` back.

Each change goes into `collector.log` as a warning ("the AC server showed DC for …"). The page goes into the folder `realpenalty-filter`, next to `collector.ini`.

- The filter needs the live data (`udp_port` and `request_positions`). Without it, the collector does not change Real Penalty.
- Start Real Penalty with "Iniciar Paddock". A Real Penalty that you start by hand while the collector runs also uses the filter.
- If you click "Salir" during a race, Real Penalty gets no web pages until its next start. Its other checks continue.
- To turn the filter off, set `realpenalty_filter = false` in `collector.ini`.

### Automatic restarts

The league rule: a crash in the first lap of a race restarts the race. The collector does the restart by itself.

1. These incidents start a restart:
   - A collision with a car or with the track, at 30 km/h or more (`restart_min_impact_kmh`).
   - A Real Penalty cut penalty.
   - A false start: a Real Penalty jump start penalty or DSQ.
2. Only in a race, from the start lights until the first car completes lap 1. On a long track, only in the first 2 minutes after the start (`restart_window_seconds`).
3. The collector saves the restart and its cause on disk. It sends them to the app during the countdown.
4. Each driver sees a red flag with a countdown of 10 seconds (`restart_countdown_seconds`). The Paddock script shows it on the screen. The chat also shows it.
5. The collector restarts the race session. The new start can restart again. There is no limit.

- If the app does not answer, the restart still happens. The collector sends the restart to the app later.
- The app shows the cause and the driver in the restarts of the round. A steward still confirms the responsible driver.
- To stop automatic restarts, click "Reinicio automático" in the tray menu. The collector keeps the choice in `collector.ini` (`auto_restart`). A click during the countdown cancels the restart.
- It needs the live data: `udp_port` and `server_udp_port`.
- An admin can still restart by hand, as before.

### Health

Every 5 minutes, the collector tells the app its version, the files that wait to go, and its last warning or error. The championship page shows them in "Salud". If a race has no result file 3 hours after its start, the results admins get an alert.

### Updates

At each start, the collector asks the app for a newer version. It downloads the program from the app, checks the SHA-256 sum, and starts the new program. The old file stays as `paddock-collector.old.exe` until the next start.

### New version (for the developers)

1. Change `VERSION` in `paddock_collector.py`.
2. Push a tag with the same version: `git tag collector-v1.2.0`, then `git push origin collector-v1.2.0`.
3. GitHub Actions builds `paddock-collector.exe` and makes a release with `SHA256SUMS` (`.github/workflows/collector.yml`).
4. The app sees the release within one hour. The collectors update within one day.

`COLLECTOR_RELEASE_REPO` in the app settings names the repository with the releases.

## Install with Python (other systems, or for development)

1. Install Python 3.11 or newer. The collector needs no other package.
2. Copy this folder to the server computer.
3. Copy `collector.example.ini` to `collector.ini`. Put in the app address, the key, and the server folders.
4. Check the key:

   ```
   python paddock_collector.py --config collector.ini --check
   ```

5. Start the collector:

   ```
   python paddock_collector.py --config collector.ini
   ```

On Windows, `python paddock_collector.py --config collector.ini --install` puts the shortcut for this command on the desktop. The Python script does not update itself.

## What happens to a file

- A result file goes to the app about 10 seconds after the AC server writes it.
- A Real Penalty log goes to the app when a newer log starts, or after 10 minutes with no change.
- The app finds the round from the track and the time of the file. It makes an import preview.
- When the preview has no problem, the app applies it by itself. The race result is provisional until an admin approves it. A driver with fewer laps than the winner gets a "check DNF" note for the admin.
- When the preview has a problem (a GUID or a car that does not match, other handicaps, or a round that already has a result), the file waits for an admin. The admin sees it in the pending list.
- The restarts and the served penalties of the Real Penalty logs go in by themselves when the race result and the final race log are both in the app. Time penalties and disqualifications wait for an admin.
- A championship admin can turn off the automatic publication on the championship page.
- If the app finds no round, the file waits in "Colectores" on the championship page. An admin chooses the round there.
- The same file sent again adds nothing.

## Enviar al servidor (optional)

With this, an admin sends the race setup from the round page of the app: the drivers with their ballast and restrictor, the track, the announced conditions, and the Paddock script for the drivers. The collector writes it into the Content Manager preset of the league server.

1. In `collector.ini`, set `preset_dir` to the preset folder, for example `C:\assettocorsa\server\presets\SERVER_01`.
2. Set `write_server_config = true`.
3. Before a race, stop the server and close Content Manager. On the round page, open "Administrar" and click "Enviar al servidor".
4. Wait for "Escrito en el servidor" in the dialog (about 30 seconds). Then open Content Manager and start the preset.

The push waits while Content Manager is open. Content Manager keeps the preset in its memory and saves that copy over the files when it starts the server. It reads the files again only when it opens.

After the league drivers, the entry list gets open slots with the league cars, so a driver can change to an extra car. The admins set the number on the championship page (10 by default), and they can change it for one push in the dialog. The spectator slots of the preset, such as Race Control, stay.

The dialog has a list of the Content Manager presets of the server, with the names that Content Manager shows. The collector sends the list with each ping. A push to another preset writes into that preset, and the collector uses that preset from then on (it saves it in `collector.ini`). The app accepts only a preset folder next to the preset of `collector.ini`.

The collector writes only while the server is stopped. Before it writes, it copies the old files to `paddock-backups` in the preset folder. To go back, copy them from there. Close the preset editor of Content Manager before the push, so it does not write over the new files.

## UDP plugin events (optional)

Real Penalty already uses the UDP plugin connection. Content Manager can send the same events to more plugins:

1. In Content Manager, open the server preset. Go to Advanced, CM plugin, Extra plugins.
2. Add a plugin with the address `127.0.0.1:6973` (or any free port).
3. Set `udp_port = 6973` in `collector.ini`.

The collector records session starts and ends, connections, laps, and collisions. It accepts packets only from the same computer.

At each session start, the collector also sends the weather and the temperatures of the server. To also send the time of day and the start grip, set `server_cfg` in `collector.ini` to the `server_cfg.ini` that the server uses. With Content Manager, it is in the cfg folder of the server preset. The collector only reads it.

### Car positions for the replay (optional)

The replay needs car positions. The AC server sends them only to a plugin that asks for them.

1. Find `UDP_PLUGIN_LOCAL_PORT` in the `server_cfg.ini` of the server.
2. In `collector.ini`, set `server_udp_port` to that port, and set `request_positions = true`.

At each new session the collector sends one packet to the server: the request for positions every 200 ms. The only other commands are the chat messages and the restart of the automatic restarts. The old `live_logger.py` did the same next to Real Penalty.
