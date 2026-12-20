#!/usr/bin/env python3
"""Piston Cup Paddock server collector.

Runs next to the Assetto Corsa server. It sends new result files, Real Penalty logs, and
(optionally) UDP plugin events to the app.

Safety rules:
- It only reads the server folders, with one exception: with write_server_config on, it writes
  the race setup that an admin sends from the app ("Enviar al servidor") into the Content
  Manager preset. It writes only while the AC server is stopped, it keeps a copy of the old
  files first, and it changes only its own keys. It never starts or stops the server.
- It sends packets to the AC server for two things only. With request_positions on: the request
  for car positions (REALTIMEPOS_INTERVAL). With auto_restart on: the chat messages of the red
  flag and the restart of the race session, after a crash, a cut penalty, or a false start in
  the first lap of a race (see "Automatic restarts"). It never sends any other command.
- It gives Real Penalty one command by itself: the red flag of an automatic restart (see "The
  Real Penalty server interface"). It does this only when the Real Penalty settings turn the
  interface on.
- It keeps a copy of each file and each event in its own spool folder first. An app outage
  only delays the upload. The game server never waits for the collector.
- It accepts UDP packets only from this computer (127.0.0.1 or ::1).

Only the Python standard library. Python 3.11 or newer. Run:
    python paddock_collector.py --config collector.ini

The Windows program (paddock-collector.exe, built by GitHub Actions) also has:
    --install     show the setup window, then put the shortcut "Iniciar Paddock" on the desktop
    --setup       show the setup window only (the folders of the AC server)
    --uninstall   remove the shortcut
While it runs, an icon next to the Windows clock shows the state. Its menu has "Reinicio
automático" (on or off), "Configurar…", "Abrir registro", and "Salir".
The admin uses the shortcut before a race, in place of Real Penalty: the collector starts Real
Penalty (realpenalty_exe in collector.ini) and itself. The collector stops by itself after the AC
server stops. It never starts with Windows. At each start, it asks the app for a new version.
"""

from __future__ import annotations

import argparse
import base64
import configparser
import hashlib
import io
import json
import logging
import logging.handlers
import math
import os
import re
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import zlib
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

log = logging.getLogger("paddock_collector")

VERSION = "1.11.0"
UPDATE_SECONDS = 24 * 3600
SHORTCUT_NAME = "Iniciar Paddock.lnk"
# Only one collector runs on a PC: the second one cannot take this local port, and it stops.
INSTANCE_PORT = 47615
# Without an AC server, the collector stops after this time. A forgotten collector stops too.
NO_SERVER_SECONDS = 6 * 3600
EVENT_BATCH = 200
PING_SECONDS = 300  # The app shows a collector as stopped after 15 minutes without a ping.
LOCAL_ADDRESSES = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}

# AC server UDP plugin protocol (from the Kunos SDK example).
NEW_SESSION = 50
NEW_CONNECTION = 51
CONNECTION_CLOSED = 52
CAR_UPDATE = 53
END_SESSION = 55
CLIENT_LOADED = 58
LAP_COMPLETED = 73
CLIENT_EVENT = 130
CE_COLLISION_WITH_CAR = 10
CE_COLLISION_WITH_ENV = 11
REALTIMEPOS_INTERVAL = 200
CHAT = 57
BROADCAST_CHAT = 203
RESTART_SESSION = 208
RACE = 3  # The session type of a race in NEW_SESSION.
POSITION_CHUNK_SECONDS = 5


# Settings


@dataclass
class Settings:
    app_url: str
    key: str
    results_dir: Path | None
    penalty_dir: Path | None
    spool_dir: Path
    udp_port: int = 0
    server_udp_port: int = 0  # UDP_PLUGIN_LOCAL_PORT of server_cfg.ini.
    request_positions: bool = False
    position_interval_ms: int = 200
    result_stable_seconds: int = 10
    log_stable_seconds: int = 600
    poll_seconds: int = 15
    since: str = ""  # Files older than this date (YYYY-MM-DD) are not sent.
    # The server_cfg.ini that the AC server uses. The collector reads the time of day and the
    # start grip from it at each new session. Empty: the app gets no time of day and no grip.
    server_cfg: Path | None = None
    # The Content Manager preset folder of the league server, for "Enviar al servidor".
    preset_dir: Path | None = None
    # Off by default: the collector only reads. The server owner turns it on.
    write_server_config: bool = False
    # Free slots after the league drivers, when the app sends no number (an old app).
    open_slots: int = 10
    # ac_penalty.exe. The collector starts it, when it does not run yet. Empty: not started.
    realpenalty_exe: Path | None = None
    # The web filter between Real Penalty and the AC server (see "The Real Penalty web filter").
    realpenalty_filter: bool = True
    # The collector stops this many minutes after the AC server stops. 0: it never stops.
    stop_after_minutes: int = 15
    # Automatic restarts (see "Automatic restarts"). The tray menu can turn them on and off.
    auto_restart: bool = True
    # The impact speed of the UDP event is not a good measure of a hit. It counts only when a hit
    # has no damage report and no car speed (see "Automatic restarts").
    restart_min_impact_kmh: float = 30.0
    # A car that loses this much speed within a second of a hit had a heavy hit. Needs positions.
    restart_min_speed_loss_kmh: float = 50.0
    # The restart window closes when the first car has done this part of lap 1 (needs the car
    # positions). Without positions, it closes at restart_window_seconds after the start.
    restart_window_percent: int = 90
    restart_window_seconds: int = 120
    # After a crash or a cut penalty, the collector waits this long before the red flag. Only a
    # false start gets the red flag at once.
    restart_crash_delay_seconds: int = 5
    # From the red flag to the restart.
    restart_countdown_seconds: int = 10
    # collector.ini. A push to another preset saves the new preset there.
    config_path: Path | None = None

    @classmethod
    def load(cls, path: Path) -> Settings:
        parser = configparser.ConfigParser()
        if not parser.read(path, encoding="utf-8"):
            raise SystemExit(f"Cannot read {path}")
        app, server, collector = parser["app"], parser["server"], parser["collector"]

        def folder(value: str) -> Path | None:
            return Path(value) if value.strip() else None

        return cls(
            app_url=app["url"].rstrip("/"),
            key=app["key"].strip(),
            results_dir=folder(server.get("results_dir", "")),
            server_cfg=folder(server.get("server_cfg", ""))
            or (
                Path(server["preset_dir"]) / "server_cfg.ini"
                if server.get("preset_dir", "").strip()
                else None
            ),
            preset_dir=folder(server.get("preset_dir", "")),
            write_server_config=collector.getboolean("write_server_config", False),
            open_slots=max(0, collector.getint("open_slots", 10)),
            realpenalty_exe=folder(server.get("realpenalty_exe", "")),
            realpenalty_filter=collector.getboolean("realpenalty_filter", True),
            stop_after_minutes=max(0, collector.getint("stop_after_minutes", 15)),
            auto_restart=collector.getboolean("auto_restart", True),
            restart_min_impact_kmh=max(0.0, collector.getfloat("restart_min_impact_kmh", 30.0)),
            restart_min_speed_loss_kmh=max(
                0.0, collector.getfloat("restart_min_speed_loss_kmh", 50.0)
            ),
            restart_window_percent=max(
                10, min(100, collector.getint("restart_window_percent", 90))
            ),
            restart_window_seconds=max(0, collector.getint("restart_window_seconds", 120)),
            restart_crash_delay_seconds=max(
                0, min(30, collector.getint("restart_crash_delay_seconds", 5))
            ),
            restart_countdown_seconds=max(
                3, min(60, collector.getint("restart_countdown_seconds", 10))
            ),
            config_path=path,
            penalty_dir=folder(server.get("realpenalty_logs_dir", "")),
            spool_dir=Path(collector.get("spool_dir", "spool")),
            udp_port=collector.getint("udp_port", 0),
            server_udp_port=collector.getint("server_udp_port", 0),
            request_positions=collector.getboolean("request_positions", False),
            position_interval_ms=max(100, collector.getint("position_interval_ms", 200)),
            result_stable_seconds=collector.getint("result_stable_seconds", 10),
            log_stable_seconds=collector.getint("log_stable_seconds", 600),
            poll_seconds=collector.getint("poll_seconds", 15),
            since=collector.get("since", "").strip(),
        )


# Local state


class State:
    """A small SQLite file in the spool folder. Each thread opens its own connection."""

    def __init__(self, path: Path):
        self.path = path
        with self._connect() as db:
            db.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS files (
                    sha256 TEXT PRIMARY KEY, name TEXT, kind TEXT, spooled TEXT,
                    sent_at TEXT, status TEXT
                );
                CREATE TABLE IF NOT EXISTS events (
                    run_id TEXT, seq INTEGER, body TEXT, sent INTEGER DEFAULT 0,
                    PRIMARY KEY (run_id, seq)
                );
                CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value TEXT);
                """
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=30)

    def meta(self, name: str, default: str = "") -> str:
        with self._connect() as db:
            row = db.execute("SELECT value FROM meta WHERE name = ?", (name,)).fetchone()
        return row[0] if row else default

    def set_meta(self, name: str, value: str) -> None:
        with self._connect() as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (name, value))

    def known(self, sha256: str) -> bool:
        with self._connect() as db:
            return (
                db.execute("SELECT 1 FROM files WHERE sha256 = ?", (sha256,)).fetchone() is not None
            )

    def add_file(self, sha256: str, name: str, kind: str, spooled: Path) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO files (sha256, name, kind, spooled) VALUES (?, ?, ?, ?)",
                (sha256, name, kind, str(spooled)),
            )

    def unsent_files(self) -> list[tuple[str, str, str, str]]:
        with self._connect() as db:
            return db.execute(
                "SELECT sha256, name, kind, spooled FROM files WHERE sent_at IS NULL"
            ).fetchall()

    def mark_file(self, sha256: str, status: str) -> None:
        with self._connect() as db:
            db.execute(
                "UPDATE files SET sent_at = ?, status = ? WHERE sha256 = ?",
                (now_iso(), status, sha256),
            )

    def add_event(self, run_id: str, seq: int, body: dict) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO events (run_id, seq, body) VALUES (?, ?, ?)",
                (run_id, seq, json.dumps(body)),
            )

    def unsent_events(self, limit: int) -> list[tuple[str, int, str]]:
        with self._connect() as db:
            return db.execute(
                "SELECT run_id, seq, body FROM events WHERE sent = 0 ORDER BY run_id, seq LIMIT ?",
                (limit,),
            ).fetchall()

    def mark_events(self, run_id: str, seqs: list[int]) -> None:
        with self._connect() as db:
            db.executemany(
                "UPDATE events SET sent = 1 WHERE run_id = ? AND seq = ?",
                [(run_id, seq) for seq in seqs],
            )


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


# Files


def stable(path: Path, seconds: int, now: float) -> bool:
    """True when the file did not change for the given time."""
    return now - path.stat().st_mtime >= seconds


def candidates(settings: Settings, now: float) -> list[tuple[Path, str]]:
    """The finished files of the server folders. A Real Penalty log counts as finished when
    a newer log exists, or when it did not change for log_stable_seconds."""
    since = 0.0
    if settings.since:
        since = datetime.strptime(settings.since, "%Y-%m-%d").timestamp()
    found: list[tuple[Path, str]] = []
    if settings.results_dir and settings.results_dir.is_dir():
        for path in settings.results_dir.glob("*.json"):
            if path.stat().st_mtime >= since and stable(path, settings.result_stable_seconds, now):
                found.append((path, "result"))
    if settings.penalty_dir and settings.penalty_dir.is_dir():
        # Real Penalty writes two series at the same time: output_<time>.log and
        # practice_penalty_<time>.log (also qualify_ and race_). A log is finished when a newer
        # log of the same series exists. A log of the other series says nothing about it.
        series: dict[str, list[Path]] = {}
        for path in settings.penalty_dir.glob("*.log"):
            series.setdefault(log_series(path.name), []).append(path)
        for logs in series.values():
            logs.sort(key=lambda p: p.name)  # The name ends with the start time.
            for index, path in enumerate(logs):
                if path.stat().st_mtime < since:
                    continue
                newer_exists = index < len(logs) - 1
                if newer_exists or stable(path, settings.log_stable_seconds, now):
                    found.append((path, "penalty_log"))
    return found


def log_series(name: str) -> str:
    """ "practice_penalty_20261014_205243.log" -> "practice_penalty"."""
    return re.sub(r"_?\d[\d_]*\.log$", "", name, flags=re.IGNORECASE) or name


def spool_files(settings: Settings, state: State, now: float) -> int:
    """Copy each new finished file to the spool folder. The upload reads the copy."""
    added = 0
    folder = settings.spool_dir / "files"
    folder.mkdir(parents=True, exist_ok=True)
    for path, kind in candidates(settings, now):
        try:
            content = path.read_bytes()
        except OSError as error:  # The server can hold the file for a moment.
            log.warning("Cannot read %s: %s", path, error)
            continue
        sha256 = hashlib.sha256(content).hexdigest()
        if state.known(sha256):
            continue
        copy = folder / f"{sha256[:16]}-{path.name}"
        copy.write_bytes(content)
        state.add_file(sha256, path.name, kind, copy)
        log.info("New %s: %s", kind, path.name)
        added += 1
    return added


# Upload


class App:
    def __init__(self, settings: Settings):
        self.settings = settings

    def _request(self, path: str, body: bytes, content_type: str) -> dict:
        request = urllib.request.Request(
            self.settings.app_url + path,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {self.settings.key}",
                "Content-Type": content_type,
                "User-Agent": f"paddock-collector/{VERSION}",
            },
        )
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read() or b"{}")

    def send_file(self, name: str, kind: str, content: bytes) -> dict:
        boundary = uuid.uuid4().hex
        body = io.BytesIO()
        body.write(f'--{boundary}\r\nContent-Disposition: form-data; name="kind"\r\n\r\n'.encode())
        body.write(f"{kind}\r\n".encode())
        body.write(
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
            f'filename="{name}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode()
        )
        body.write(content)
        body.write(f"\r\n--{boundary}--\r\n".encode())
        return self._request(
            "/api/collector/files", body.getvalue(), f"multipart/form-data; boundary={boundary}"
        )

    def ping(self) -> None:
        """Tell the app that the collector runs, also when there is nothing to send."""
        request = urllib.request.Request(
            self.settings.app_url + "/api/collector/ping",
            headers={
                "Authorization": f"Bearer {self.settings.key}",
                "User-Agent": f"paddock-collector/{VERSION}",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            response.read()

    def send_events(self, run_id: str, events: list[dict]) -> dict:
        body = json.dumps({"run_id": run_id, "events": events}).encode()
        return self._request("/api/collector/events", body, "application/json")

    def send_status(self, status: dict) -> dict:
        body = json.dumps(status).encode()
        return self._request("/api/collector/status", body, "application/json")

    def get_command(self) -> dict:
        request = urllib.request.Request(
            self.settings.app_url + "/api/collector/commands",
            headers={
                "Authorization": f"Bearer {self.settings.key}",
                "User-Agent": f"paddock-collector/{VERSION}",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read() or b"{}")

    def report(self, push_id: int, status: str, error: str = "") -> dict:
        body = json.dumps({"status": status, "error": error}).encode()
        return self._request(f"/api/collector/commands/{push_id}", body, "application/json")

    def _get(self, path: str, timeout: int = 30) -> bytes:
        request = urllib.request.Request(
            self.settings.app_url + path,
            headers={
                "Authorization": f"Bearer {self.settings.key}",
                "User-Agent": f"paddock-collector/{VERSION}",
            },
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()

    def get_version(self) -> dict:
        return json.loads(self._get("/api/collector/version") or b"{}")

    def download_program(self) -> bytes:
        return self._get("/api/collector/download", timeout=300)


# Update (the Windows program only)


def newer(version: str, than: str) -> bool:
    def parts(text: str) -> tuple[int, ...]:
        return tuple(int(n) for n in re.findall(r"\d+", text)[:3])

    return parts(version) > parts(than)


def program_path() -> Path | None:
    """The .exe of the Windows program. None when Python runs the script: no self-update."""
    return Path(sys.executable).resolve() if getattr(sys, "frozen", False) else None


def apply_update(exe: Path, data: bytes, sha256: str) -> None:
    """Put the new program in the place of the old one. Windows lets a running program file
    get a new name, so the old file becomes <name>.old.exe. The next start deletes it."""
    if hashlib.sha256(data).hexdigest() != sha256.lower():
        raise ValueError("The new program has a wrong SHA-256 sum")
    new = exe.with_name(f"{exe.stem}.new.exe")
    old = exe.with_name(f"{exe.stem}.old.exe")
    new.write_bytes(data)
    old.unlink(missing_ok=True)
    exe.replace(old)
    new.replace(exe)


def remove_old_program(exe: Path | None) -> None:
    if exe is None:
        return
    try:
        exe.with_name(f"{exe.stem}.old.exe").unlink(missing_ok=True)
    except OSError:
        pass  # The old program still stops. The next start tries again.


def check_update(app: App, exe: Path | None) -> bool:
    """True when a new program is in place. The caller then starts it."""
    if exe is None:
        return False
    found = app.get_version()
    version, sha256 = found.get("version"), found.get("sha256")
    if not version or not sha256 or not newer(version, VERSION):
        return False
    log.info("Updating the collector from %s to %s", VERSION, version)
    apply_update(exe, app.download_program(), sha256)
    return True


def restart(exe: Path) -> None:
    # PYINSTALLER_RESET_ENVIRONMENT: the new program unpacks its own files, not the files of
    # this program, which go away when this program stops.
    env = {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
    release_instance()  # The new program must get the port of the single collector.
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", 0
    )
    subprocess.Popen([str(exe), *sys.argv[1:]], env=env, creationflags=flags, close_fds=True)
    logging.shutdown()
    os._exit(0)


# The icon next to the Windows clock: the state, and a menu to set up, read the log, or stop.

STOP = threading.Event()  # "Salir": the main loop stops at once.
AGAIN = threading.Event()  # After "Configurar…": the collector starts again with the new folders.
STATUS = {"text": "Paddock: arrancando"}

MENU_SETUP, MENU_LOG, MENU_EXIT, MENU_AUTO_RESTART = 1, 2, 3, 4
# On: the collector restarts the race after a first-lap incident. main() sets it from
# collector.ini. The tray menu turns it on and off. Off also stops a countdown that runs.
AUTO_RESTART = threading.Event()


def set_auto_restart(on: bool, config: Path | None) -> None:
    """Turn the automatic restarts on or off, and keep the choice in collector.ini."""
    if on:
        AUTO_RESTART.set()
    else:
        AUTO_RESTART.clear()
    log.info("Automatic restarts %s", "on" if on else "off")
    if config is None or not config.exists():
        return
    try:
        text, newline = read_text(config)
        write_text(
            config, ini_set(text, "collector", "auto_restart", "true" if on else "false"), newline
        )
    except OSError as error:
        log.warning("Cannot save auto_restart in %s: %s", config, error)


def set_status(text: str) -> None:
    STATUS["text"] = f"Paddock: {text}"[:127]


def own_command(*arguments: str) -> list[str]:
    """This program with other arguments: the .exe, or Python with this script."""
    if getattr(sys, "frozen", False):
        return [sys.executable, *arguments]
    return [sys.executable, str(Path(__file__).resolve()), *arguments]


def tray_action(command: int, config: Path, run_setup=None, open_file=None) -> None:
    """What a menu item does. run_setup and open_file are for the tests."""
    if command == MENU_SETUP:
        run_setup = run_setup or (
            lambda: subprocess.run(own_command("--setup", "--config", str(config)), check=False)
        )
        if run_setup().returncode == 0:
            log.info("New setup saved. The collector starts again.")
            AGAIN.set()
            STOP.set()
    elif command == MENU_AUTO_RESTART:
        set_auto_restart(not AUTO_RESTART.is_set(), config)
    elif command == MENU_LOG:
        (open_file or os.startfile)(str(config.parent / "collector.log"))
    elif command == MENU_EXIT:
        log.info("Stopped from the icon.")
        STOP.set()


class Tray(threading.Thread):
    """The tray icon, with the Windows API through ctypes (no extra package)."""

    def __init__(self, config: Path):
        super().__init__(daemon=True, name="tray")
        self.config = config

    def run(self) -> None:
        try:
            self._loop()
        except Exception:  # Without the icon, the collector still works.
            log.exception("Tray icon error")

    def _loop(self) -> None:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        lresult = ctypes.c_ssize_t
        wndproc = ctypes.WINFUNCTYPE(
            lresult, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
        )

        class WndClass(ctypes.Structure):
            _fields_ = [
                ("style", wintypes.UINT),
                ("lpfnWndProc", wndproc),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
            ]

        class NotifyIconData(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("hWnd", wintypes.HWND),
                ("uID", wintypes.UINT),
                ("uFlags", wintypes.UINT),
                ("uCallbackMessage", wintypes.UINT),
                ("hIcon", wintypes.HICON),
                ("szTip", wintypes.WCHAR * 128),
                ("dwState", wintypes.DWORD),
                ("dwStateMask", wintypes.DWORD),
                ("szInfo", wintypes.WCHAR * 256),
                ("uVersion", wintypes.UINT),
                ("szInfoTitle", wintypes.WCHAR * 64),
                ("dwInfoFlags", wintypes.DWORD),
                ("guidItem", ctypes.c_byte * 16),
                ("hBalloonIcon", wintypes.HICON),
            ]

        user32.DefWindowProcW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.DefWindowProcW.restype = lresult
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.HMENU,
            wintypes.HINSTANCE,
            wintypes.LPVOID,
        ]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.TrackPopupMenu.argtypes = [
            wintypes.HMENU,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.LPVOID,
        ]
        user32.TrackPopupMenu.restype = ctypes.c_int
        user32.AppendMenuW.argtypes = [
            wintypes.HMENU,
            wintypes.UINT,
            ctypes.c_size_t,
            wintypes.LPCWSTR,
        ]
        user32.CreatePopupMenu.restype = wintypes.HMENU
        user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, wintypes.LPVOID]
        user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
        user32.LoadIconW.restype = wintypes.HICON
        shell32.ExtractIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT]
        shell32.ExtractIconW.restype = wintypes.HICON
        shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NotifyIconData)]
        kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE

        wm_destroy, wm_timer, wm_tray = 0x0002, 0x0113, 0x0400 + 20
        wm_lbuttonup, wm_rbuttonup = 0x0202, 0x0205
        nim_add, nim_modify, nim_delete = 0, 1, 2
        nif_message, nif_icon, nif_tip = 1, 2, 4

        instance = kernel32.GetModuleHandleW(None)
        icon = shell32.ExtractIconW(instance, sys.executable, 0) if program_path() else None
        icon = icon or user32.LoadIconW(None, ctypes.cast(ctypes.c_void_p(32512), wintypes.LPCWSTR))
        data = NotifyIconData()
        shown = {"tip": ""}

        def update_tip(hwnd) -> None:
            if STATUS["text"] != shown["tip"]:
                shown["tip"] = data.szTip = STATUS["text"]
                shell32.Shell_NotifyIconW(nim_modify, ctypes.byref(data))

        def show_menu(hwnd) -> None:
            menu = user32.CreatePopupMenu()
            user32.AppendMenuW(menu, 0x0001, 0, f"Paddock colector {VERSION}")  # Grayed.
            user32.AppendMenuW(menu, 0x0800, 0, None)  # A line.
            checked = 0x0008 if AUTO_RESTART.is_set() else 0  # MF_CHECKED
            user32.AppendMenuW(menu, checked, MENU_AUTO_RESTART, "Reinicio automático")
            user32.AppendMenuW(menu, 0x0800, 0, None)
            user32.AppendMenuW(menu, 0, MENU_SETUP, "Configurar…")
            user32.AppendMenuW(menu, 0, MENU_LOG, "Abrir registro")
            user32.AppendMenuW(menu, 0x0800, 0, None)
            user32.AppendMenuW(menu, 0, MENU_EXIT, "Salir")
            point = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(point))
            user32.SetForegroundWindow(hwnd)  # Else the menu does not close on a click outside.
            command = user32.TrackPopupMenu(menu, 0x0100 | 0x0002, point.x, point.y, 0, hwnd, None)
            user32.DestroyMenu(menu)
            if command:
                threading.Thread(
                    target=tray_action, args=(command, self.config), daemon=True
                ).start()

        def proc(hwnd, message, wparam, lparam):
            if message == wm_tray and lparam in (wm_lbuttonup, wm_rbuttonup):
                show_menu(hwnd)
                return 0
            if message == wm_timer:
                if STOP.is_set():
                    user32.DestroyWindow(hwnd)
                else:
                    update_tip(hwnd)
                return 0
            if message == wm_destroy:
                shell32.Shell_NotifyIconW(nim_delete, ctypes.byref(data))
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd, message, wparam, lparam)

        self._proc = wndproc(proc)  # Keep a reference: Windows calls it.
        window_class = WndClass(
            lpfnWndProc=self._proc, hInstance=instance, lpszClassName="PaddockTray"
        )
        user32.RegisterClassW(ctypes.byref(window_class))
        hwnd = user32.CreateWindowExW(
            0, "PaddockTray", "Paddock", 0, 0, 0, 0, 0, None, None, instance, None
        )
        data.cbSize = ctypes.sizeof(NotifyIconData)
        data.hWnd = hwnd
        data.uID = 1
        data.uFlags = nif_message | nif_icon | nif_tip
        data.uCallbackMessage = wm_tray
        data.hIcon = icon
        data.szTip = shown["tip"] = STATUS["text"]
        if not shell32.Shell_NotifyIconW(nim_add, ctypes.byref(data)):
            log.warning("Windows did not show the tray icon")
            return
        log.info("Tray icon shown")
        user32.SetTimer(hwnd, 1, 1000, None)
        message = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(message))
            user32.DispatchMessageW(ctypes.byref(message))


def start_again() -> None:
    """Start this program again, for example after a new setup."""
    env = {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", 0
    )
    subprocess.Popen(own_command(*sys.argv[1:]), env=env, creationflags=flags, close_fds=True)


# Start and stop with the race (Real Penalty, the desktop shortcut, and the stop)


# The Windows program has no console. Without this flag, each tasklist or PowerShell call opens
# a console window for a moment.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def process_running(image: str) -> bool:
    """True when a program with this file name runs on this PC (Windows only)."""
    try:
        listed = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {image}", "/NH"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return image.lower() in listed.stdout.lower()


def start_real_penalty(settings: Settings) -> bool:
    """Start Real Penalty in its own window, as the admin did by hand. True when started."""
    exe = settings.realpenalty_exe
    if exe is None or process_running(exe.name):
        return False
    if not exe.is_file():
        log.warning("Real Penalty is not at %s", exe)
        return False
    flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
    subprocess.Popen([str(exe)], cwd=exe.parent, creationflags=flags, close_fds=True)
    log.info("Started Real Penalty: %s", exe)
    return True


class Lifetime:
    """When the collector stops by itself: some time after the AC server stops, when nothing
    waits for the upload. The wait is longer than the wait for the last Real Penalty log."""

    def __init__(self, settings: Settings, now: float):
        minutes = settings.stop_after_minutes
        self.wait = max(minutes * 60, settings.log_stable_seconds + 300) if minutes else 0
        self.seen = False  # The admin starts the collector before the server.
        self.last = now

    def done(self, server_up: bool, idle: bool, now: float) -> bool:
        if not self.wait:
            return False
        if server_up:
            self.seen, self.last = True, now
            return False
        limit = self.wait if self.seen else NO_SERVER_SECONDS
        return idle and now - self.last >= limit


def ac_server_up(settings: Settings) -> bool:
    if settings.preset_dir:
        return server_running(settings.preset_dir)
    return process_running("acServer.exe")


_holder: list[socket.socket] = []


def one_instance(port: int = INSTANCE_PORT) -> bool:
    """Hold a local port that only one collector can hold. False: a collector already runs."""
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        holder.bind(("127.0.0.1", port))
    except OSError:
        holder.close()
        return False
    _holder.append(holder)
    return True


def release_instance() -> None:
    while _holder:
        _holder.pop().close()


def say(text: str) -> None:
    """A message for the admin. The Windows program has no console, so it shows a window."""
    log.info(text)
    if sys.stdout is not None:
        print(text)
    elif os.name == "nt":
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, text, "Paddock", 0x40)


def launch(config: Path) -> tuple[str, str]:
    """The program and the arguments of the shortcut."""
    if getattr(sys, "frozen", False):
        target, first = sys.executable, []
    else:
        target, first = sys.executable, [str(Path(__file__).resolve())]
    return target, subprocess.list2cmdline([*first, "--config", str(config.resolve())])


# PowerShell gets the values in environment variables, so a path cannot change the script.
MAKE_SHORTCUT = (
    "$d=[Environment]::GetFolderPath('Desktop');"
    "$s=(New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $d $env:PADDOCK_NAME));"
    "$s.TargetPath=$env:PADDOCK_TARGET;$s.Arguments=$env:PADDOCK_ARGS;"
    "$s.WorkingDirectory=$env:PADDOCK_DIR;"
    "$s.Description='Real Penalty y el colector de Paddock';$s.Save()"
)
REMOVE_SHORTCUT = (
    "$d=[Environment]::GetFolderPath('Desktop');"
    "Remove-Item -LiteralPath (Join-Path $d $env:PADDOCK_NAME) -ErrorAction SilentlyContinue"
)


def _powershell(script: str, values: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        env={**os.environ, "PADDOCK_NAME": SHORTCUT_NAME, **values},
        capture_output=True,
        text=True,
        check=False,
        creationflags=NO_WINDOW,
    )


def load_settings(config: Path) -> Settings | None:
    """The settings, or None after a message for the admin. The Windows program has no
    console, so an error with no message looks like a program that does nothing."""
    try:
        return Settings.load(config)
    except (SystemExit, configparser.Error, KeyError, ValueError) as error:
        say(f"collector.ini tiene un error: {error}")
        return None


# Setup window: the admin picks the folders. Nobody edits collector.ini by hand.

SETUP_FIELDS = ("results_dir", "realpenalty_exe", "realpenalty_logs_dir", "preset_dir")


def steam_libraries(steam_root: Path | None = None) -> list[Path]:
    """The Steam library folders of this PC, from the registry and libraryfolders.vdf."""
    roots: list[Path] = []
    if steam_root is not None:
        roots.append(steam_root)
    elif os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
                roots.append(Path(winreg.QueryValueEx(key, "SteamPath")[0]))
        except OSError:
            pass
        roots.append(Path(r"C:\Program Files (x86)\Steam"))
    found: list[Path] = []
    for root in roots:
        found.append(root)
        text, _ = read_text(root / "steamapps" / "libraryfolders.vdf")
        found += [Path(p.replace("\\\\", "\\")) for p in re.findall(r'"path"\s+"([^"]+)"', text)]
    unique: list[Path] = []
    for path in found:
        if str(path).lower() not in {str(u).lower() for u in unique}:
            unique.append(path)
    return unique


def find_ac(libraries: list[Path]) -> Path | None:
    for library in libraries:
        ac = library / "steamapps" / "common" / "assettocorsa"
        if (ac / "server").is_dir():
            return ac
    return None


def presets(ac: Path) -> list[Path]:
    """The Content Manager presets of the server. A preset with CSP options (a league preset)
    comes first, then the last changed one."""
    return presets_in(ac / "server" / "presets")


def presets_in(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    found = [p for p in folder.iterdir() if (p / "server_cfg.ini").is_file()]

    def rank(preset: Path) -> tuple[bool, float]:
        csp = (preset / "csp_extra_options.ini").is_file()
        return csp, (preset / "server_cfg.ini").stat().st_mtime

    return sorted(found, key=rank, reverse=True)


def preset_name(preset: Path) -> str:
    """The name that Content Manager shows: NAME of server_cfg.ini, without the " x:..." id that
    Content Manager adds. The folder name when there is no NAME."""
    text, _ = read_text(preset / "server_cfg.ini")
    name = re.sub(r"\s+x:\S+$", "", (ini_get(text, "SERVER", "NAME") or "").strip())
    return name or preset.name


def preset_labels(found: list[Path]) -> dict[str, Path]:
    """The names for a list. Two presets with the same name also show their folder."""
    names = [preset_name(p) for p in found]
    return {
        (name if names.count(name) == 1 else f"{name} ({preset.name})"): preset
        for name, preset in zip(names, found, strict=True)
    }


def preset_label(preset: Path) -> str:
    """The name of one preset in the list of its folder."""
    for label, path in preset_labels(presets(preset.parent.parent.parent)).items():
        if path == preset:
            return label
    return preset_name(preset)


def detect(ac: Path) -> dict[str, str]:
    """The folders and files of the collector in an Assetto Corsa folder. "" when not found."""
    server = ac / "server"
    realpenalty = server / "realpenalty"
    found_presets = presets(ac)
    return {
        "results_dir": str(server / "results") if (server / "results").is_dir() else "",
        "realpenalty_exe": (
            str(realpenalty / "ac_penalty.exe")
            if (realpenalty / "ac_penalty.exe").is_file()
            else ""
        ),
        "realpenalty_logs_dir": (
            str(realpenalty / "logs") if (realpenalty / "logs").is_dir() else ""
        ),
        "preset_dir": str(found_presets[0]) if found_presets else "",
    }


def initial_values(current: dict[str, str], found: dict[str, str]) -> dict[str, str]:
    """A saved path that exists stays. An empty path, or an example path that does not exist on
    this PC, takes the path that the collector found."""
    return {
        key: value if value and Path(value).exists() else found.get(key, "")
        for key, value in {k: current.get(k, "") for k in SETUP_FIELDS}.items()
    }


def setup_problems(values: dict[str, str]) -> list[str]:
    """What is wrong with the chosen folders. The results folder is necessary."""
    problems = []
    if not values.get("results_dir") or not Path(values["results_dir"]).is_dir():
        problems.append("Falta la carpeta de resultados del servidor.")
    exe = values.get("realpenalty_exe", "")
    if exe and not Path(exe).is_file():
        problems.append("El archivo de Real Penalty no existe.")
    logs = values.get("realpenalty_logs_dir", "")
    if logs and not Path(logs).is_dir():
        problems.append("La carpeta de logs de Real Penalty no existe.")
    preset = values.get("preset_dir", "")
    if preset and not (Path(preset) / "server_cfg.ini").is_file():
        problems.append("La carpeta del preset no tiene server_cfg.ini.")
    return problems


# The UDP ports between Real Penalty and the collector. Real Penalty gets the server events on
# the UDP plugin port of the server, and it sends a copy to the collector (RELAY_EVENTS). The
# collector sends its request for car positions to Real Penalty (RELAY_COMMANDS), which sends it
# to the server.
RELAY_EVENTS = 12000
RELAY_COMMANDS = 12001


def _list_add(text: str, item: str) -> str:
    items = [part.strip() for part in text.split(";") if part.strip()]
    return ";".join(items if item in items else [*items, item])


def relay_through_real_penalty(realpenalty_exe: Path) -> Path | None:
    """Add the collector to [Plugins_Relay] of the Real Penalty settings.ini. Gives the file,
    or None without one. The first change keeps a copy as settings.ini.paddock-backup."""
    path = realpenalty_exe.parent / "settings.ini"
    if not path.is_file():
        return None
    raw, text, encoding, newline = read_rp_settings(path)
    address = f"127.0.0.1:{RELAY_EVENTS}"
    plugins = ini_get(text, "Plugins_Relay", "OTHER_UDP_PLUGIN") or ""
    if address in plugins:
        return path  # Already there. The two lists stay in the same order.
    ports = ini_get(text, "Plugins_Relay", "UDP_PORT") or ""
    text = ini_set(text, "Plugins_Relay", "OTHER_UDP_PLUGIN", _list_add(plugins, address))
    text = ini_set(text, "Plugins_Relay", "UDP_PORT", _list_add(ports, str(RELAY_COMMANDS)))
    backup = path.with_name("settings.ini.paddock-backup")
    if not backup.exists():
        backup.write_bytes(raw)
    path.write_bytes(text.replace("\n", newline).encode(encoding))
    return path


def read_rp_settings(path: Path) -> tuple[bytes, str, str, str]:
    """The Real Penalty settings.ini: the bytes, the text with "\\n" line ends, the encoding,
    and the line end of the file."""
    raw = path.read_bytes()
    try:
        text, encoding = raw.decode("utf-8-sig"), "utf-8"
    except UnicodeDecodeError:
        text, encoding = raw.decode("latin-1"), "latin-1"
    newline = "\r\n" if "\r\n" in text else "\n"
    return raw, text.replace("\r\n", "\n"), encoding, newline


# The Real Penalty web filter
#
# Real Penalty 4.09.02 reads the web page /ENTRY of the AC server every few seconds. The page
# shows "DC" (disconnected) in the Ping column of each empty slot. Sometimes the AC server also
# shows "DC" for a driver who still drives. After 10 seconds, Real Penalty then closes that
# driver and the link to the app of the driver. The plugin messages of the server still show the
# car, so Real Penalty adds the driver again with no app link, and it kicks the driver at once:
# "Client app not active". This repeats at each rejoin until a new session starts.
#
# The filter sits between Real Penalty and the web port of the AC server. Real Penalty reads the
# port from the server_cfg.ini of its AC_CFG_FILE setting, so the collector points that setting
# at a copy of the file with the port of the filter. The filter sends each page on with no
# change, with one exception: "DC" becomes a ping while the server still sends the positions of
# that car. A driver who really leaves sends no positions, so the "DC" stays.
WEB_FILTER_PORT = 47616
ALIVE_SECONDS = 5.0  # The positions come every 200 ms. 5 seconds with none: the car is gone.
FILTER_COPY = "server_cfg.paddock.ini"
FILTER_SOURCE_MARK = "; Paddock source = "
FILTER_PAGES = "realpenalty-filter"  # The pages with a changed "DC", to find the cause later.
MAX_FILTER_PAGES = 200
FILTER_PAGE_SECONDS = 30
FILTER_WARNING_SECONDS = 60
DEFAULT_PING = "50"
ROW = re.compile(r"<tr>(.*?)</tr>", re.S | re.I)
CELL = re.compile(r"<td>(.*?)</td>", re.S | re.I)


class LiveCars:
    """The time of the last position of each car, from the server events. Two threads use it:
    the UDP listener writes, the web filter reads."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seen: dict[int, float] = {}
        self._guid: dict[int, str] = {}
        self._ping: dict[int, str] = {}

    def position(self, car_id: int, now: float) -> None:
        with self._lock:
            self._seen[car_id] = now

    def connected(self, car_id: int, guid: str) -> None:
        with self._lock:
            self._guid[car_id] = guid
            self._seen.pop(car_id, None)  # The positions of the old driver do not count.

    def closed(self, car_id: int) -> None:
        with self._lock:
            self._seen.pop(car_id, None)
            self._guid.pop(car_id, None)

    def alive(self, car_id: int, guid: str, now: float) -> bool:
        """True when the server sent a position of the car in the last ALIVE_SECONDS, and the
        page shows the same driver as the last connection of the car."""
        with self._lock:
            seen, known = self._seen.get(car_id), self._guid.get(car_id)
        if seen is None or now - seen > ALIVE_SECONDS:
            return False
        return not (known and guid and known != guid)

    def remember_ping(self, car_id: int, ping: str) -> None:
        if ping.isdigit():
            with self._lock:
                self._ping[car_id] = ping

    def last_ping(self, car_id: int) -> str:
        with self._lock:
            return self._ping.get(car_id, DEFAULT_PING)


LIVE_CARS = LiveCars()


def filter_entry_page(page: str, live: LiveCars, now: float) -> tuple[str, list[str]]:
    """The /ENTRY page with "DC" changed to a ping for each car that still sends positions.
    Gives the page and the names of the changed drivers. The ID of a row is the car number + 1."""
    rows = list(ROW.finditer(page))
    if not rows:
        return page, []
    header = [cell.strip().lower() for cell in CELL.findall(rows[0].group(1))]
    if "id" not in header or "ping" not in header:
        return page, []
    id_col, ping_col = header.index("id"), header.index("ping")
    guid_col = header.index("guid") if "guid" in header else None
    name_col = header.index("driver") if "driver" in header else None
    changes: list[tuple[int, int, str]] = []
    names: list[str] = []
    for row in rows[1:]:
        cells = list(CELL.finditer(row.group(1)))
        if len(cells) <= max(id_col, ping_col):
            continue
        try:
            car_id = int(cells[id_col].group(1).strip()) - 1
        except ValueError:
            continue

        def text(col: int | None, cells=cells) -> str:
            return cells[col].group(1).strip() if col is not None and col < len(cells) else ""

        ping = text(ping_col)
        if ping != "DC":
            live.remember_ping(car_id, ping)
            continue
        if not live.alive(car_id, text(guid_col), now):
            continue
        start = row.start(1) + cells[ping_col].start(1)
        end = row.start(1) + cells[ping_col].end(1)
        changes.append((start, end, live.last_ping(car_id)))
        names.append(f"{text(name_col) or '?'} (car {car_id})")
    for start, end, value in reversed(changes):
        page = page[:start] + value + page[end:]
    return page, names


def copy_source(copy: Path) -> Path | None:
    """The server_cfg.ini that a filter copy came from, from its first lines."""
    text, _ = read_text(copy)
    for line in text.split("\n")[:5]:
        if line.startswith(FILTER_SOURCE_MARK):
            return Path(line[len(FILTER_SOURCE_MARK) :].strip())
    return None


def write_filter_copy(source: Path, copy: Path) -> int:
    """Copy server_cfg.ini with the port of the filter. Gives the web port of the AC server."""
    text, newline = read_text(source)
    port = int(ini_get(text, "SERVER", "HTTP_PORT") or "0")
    if not 0 < port < 65536 or port == WEB_FILTER_PORT:
        raise ValueError(f"No usable HTTP_PORT in {source}")
    head = (
        "; A copy for Real Penalty, made by the Paddock collector. Do not change it.\n"
        f"{FILTER_SOURCE_MARK}{source}\n"
    )
    write_text(copy, head + ini_set(text, "SERVER", "HTTP_PORT", WEB_FILTER_PORT), newline)
    return port


@dataclass
class FilterSetup:
    settings_ini: Path  # The Real Penalty settings.ini.
    source: Path  # The server_cfg.ini of the AC server.
    copy: Path  # The copy that Real Penalty reads.
    upstream_port: int  # The web port of the AC server.


def point_real_penalty_at_filter(realpenalty_exe: Path) -> FilterSetup | None:
    """Make the copy of server_cfg.ini and point AC_CFG_FILE of Real Penalty at it. None when
    the Real Penalty settings do not give a server_cfg.ini."""
    path = realpenalty_exe.parent / "settings.ini"
    if not path.is_file():
        return None
    _raw, text, encoding, newline = read_rp_settings(path)
    copy = realpenalty_exe.parent / FILTER_COPY
    value = (ini_get(text, "General", "AC_CFG_FILE") or "").strip()
    source: Path | None = Path(value) if value else None
    if source is not None and source.name.lower() == FILTER_COPY:
        # A collector that did not stop well (for example, an update) left the copy in place.
        source = copy_source(source)
    if source is None or not source.is_file():
        log.warning("Real Penalty web filter: no server_cfg.ini in AC_CFG_FILE of %s", path)
        return None
    upstream = write_filter_copy(source, copy)
    text = ini_set(text, "General", "AC_CFG_FILE", copy)
    path.write_bytes(text.replace("\n", newline).encode(encoding))
    return FilterSetup(path, source, copy, upstream)


def restore_real_penalty(setup: FilterSetup) -> None:
    """Point AC_CFG_FILE of Real Penalty at the server_cfg.ini of the server again."""
    _raw, text, encoding, newline = read_rp_settings(setup.settings_ini)
    if (ini_get(text, "General", "AC_CFG_FILE") or "").strip() != str(setup.copy):
        return  # Someone changed the setting. It stays.
    text = ini_set(text, "General", "AC_CFG_FILE", setup.source)
    setup.settings_ini.write_bytes(text.replace("\n", newline).encode(encoding))


class WebFilter:
    """The local web server between Real Penalty and the AC server. Each request goes to the AC
    server. A connection error gets one more try: Real Penalty then sees an error status in
    place of a broken connection."""

    def __init__(
        self, setup: FilterSetup, live: LiveCars, pages: Path, port: int = WEB_FILTER_PORT
    ):
        self.setup = setup
        self.live = live
        self.pages = pages
        self.port = port
        self.server = None
        self.copied = setup.source.stat().st_mtime
        self.last_page = 0.0
        self.warned: dict[str, float] = {}
        self.lock = threading.Lock()

    def fetch(self, path: str) -> tuple[int, str, bytes]:
        import http.client

        error: Exception | None = None
        for _ in range(2):
            connection = http.client.HTTPConnection(
                "127.0.0.1", self.setup.upstream_port, timeout=5
            )
            try:
                connection.request("GET", path)
                response = connection.getresponse()
                body = response.read()
                return response.status, response.getheader("Content-Type") or "text/html", body
            except (OSError, http.client.HTTPException) as failed:
                error = failed
            finally:
                connection.close()
        log.info("Real Penalty web filter: no answer from the AC server for %s: %s", path, error)
        return 502, "text/plain", b"No answer from the AC server"

    def answer(self, path: str, now: float | None = None) -> tuple[int, str, bytes]:
        self.follow_source()
        status, kind, body = self.fetch(path)
        if status != 200 or not path.upper().startswith("/ENTRY"):
            return status, kind, body
        now = time.time() if now is None else now
        page, names = filter_entry_page(body.decode("latin-1"), self.live, now)
        if names:
            self.report(names, body, now)
        return status, kind, page.encode("latin-1")

    def report(self, names: list[str], original: bytes, now: float) -> None:
        with self.lock:
            for name in names:
                if now - self.warned.get(name, 0.0) >= FILTER_WARNING_SECONDS:
                    self.warned[name] = now
                    log.warning(
                        "Real Penalty web filter: the AC server showed DC for %s, but the car "
                        "still drives. Real Penalty got a ping.",
                        name,
                    )
            if now - self.last_page < FILTER_PAGE_SECONDS:
                return
            self.last_page = now
        try:
            self.pages.mkdir(parents=True, exist_ok=True)
            if len(list(self.pages.glob("entry-*.html"))) < MAX_FILTER_PAGES:
                stamp = datetime.fromtimestamp(now).strftime("%Y%m%d-%H%M%S")
                (self.pages / f"entry-{stamp}.html").write_bytes(original)
        except OSError:
            log.exception("Real Penalty web filter: cannot save the page")

    def follow_source(self) -> None:
        """Content Manager can write server_cfg.ini again. The copy follows it."""
        try:
            changed = self.setup.source.stat().st_mtime
            if changed != self.copied:
                self.setup.upstream_port = write_filter_copy(self.setup.source, self.setup.copy)
                self.copied = changed
        except (OSError, ValueError):
            log.exception("Real Penalty web filter: cannot copy %s", self.setup.source)

    def start(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        web_filter = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"  # Real Penalty can send two requests on one link.

            def do_GET(self) -> None:  # noqa: N802 (the name comes from http.server)
                if self.client_address[0] not in LOCAL_ADDRESSES:
                    self.send_error(403)
                    return
                status, kind, body = web_filter.answer(self.path)
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args) -> None:  # noqa: A002
                pass  # Real Penalty asks every few seconds. The log stays short.

        class Server(ThreadingHTTPServer):
            def handle_error(self, request, client_address) -> None:
                # Real Penalty can close its link at any time, for example when it stops. The
                # Windows program has no console for the default message.
                log.debug("Real Penalty web filter: a link closed", exc_info=True)

        self.server = Server(("127.0.0.1", self.port), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True, name="web-filter").start()
        log.info(
            "Real Penalty web filter on 127.0.0.1:%s for the AC server port %s",
            self.port,
            self.setup.upstream_port,
        )

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        try:
            restore_real_penalty(self.setup)
        except OSError:
            log.exception("Real Penalty web filter: cannot restore %s", self.setup.settings_ini)


def start_web_filter(settings: Settings, pages: Path) -> WebFilter | None:
    """Start the filter before Real Penalty. It needs the positions of the cars."""
    exe = settings.realpenalty_exe
    if not (
        settings.realpenalty_filter and exe and settings.udp_port and settings.request_positions
    ):
        return None
    try:
        setup = point_real_penalty_at_filter(exe)
        if setup is None:
            return None
        web_filter = WebFilter(setup, LIVE_CARS, pages)
    except (OSError, ValueError):
        log.exception("Real Penalty web filter: cannot set it up")
        return None
    try:
        web_filter.start()
    except OSError:
        log.exception("Real Penalty web filter: the port %s is in use", WEB_FILTER_PORT)
        restore_real_penalty(setup)
        return None
    if process_running(exe.name):
        log.info("Real Penalty already runs. It uses the filter after its next start.")
    return web_filter


def app_problems(app: dict[str, str]) -> list[str]:
    problems = []
    if not re.match(r"^https?://[^\s]+$", app.get("url", "")):
        problems.append("La dirección de la app tiene que empezar con http:// o https://.")
    if not re.match(r"^pcc_[A-Za-z0-9_\-]{20,}$", app.get("key", "")):
        problems.append("La clave del colector empieza con pcc_. Copiala de la app.")
    return problems


def save_setup(
    config: Path,
    values: dict[str, str],
    write_server: bool,
    udp_relay: bool = False,
    app: dict[str, str] | None = None,
) -> None:
    """Write the chosen folders into collector.ini and keep every other line. udp_relay: get the
    server events through Real Penalty. app: a new app address and key."""
    text, newline = read_text(config)
    for key, value in (app or {}).items():
        text = ini_set(text, "app", key, value)
    for key in SETUP_FIELDS:
        text = ini_set(text, "server", key, values.get(key, ""))
    if values.get("preset_dir"):
        text = ini_set(text, "server", "server_cfg", "")  # The preset has its server_cfg.ini.
    text = ini_set(text, "collector", "write_server_config", "true" if write_server else "false")
    exe = values.get("realpenalty_exe", "")
    if udp_relay and exe and relay_through_real_penalty(Path(exe)):
        text = ini_set(text, "collector", "udp_port", RELAY_EVENTS)
        text = ini_set(text, "collector", "server_udp_port", RELAY_COMMANDS)
        text = ini_set(text, "collector", "request_positions", "true")
    write_text(config, text, newline)


def needs_setup(config: Path) -> bool:
    try:
        settings = Settings.load(config)
    except (SystemExit, configparser.Error, KeyError, ValueError):
        return True
    return settings.results_dir is None or not settings.results_dir.is_dir()


def setup_window(config: Path) -> bool:
    """The setup window. True when the admin saved."""
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    text, _ = read_text(config)
    current = {key: ini_get(text, "server", key) or "" for key in SETUP_FIELDS}
    ac = find_ac(steam_libraries())
    if ac:
        current = initial_values(current, detect(ac))
    write_now = (ini_get(text, "collector", "write_server_config") or "").lower() == "true"

    root = tk.Tk()
    root.title("Paddock: configurar el colector")
    root.resizable(True, False)
    # The app and the key. A new key from the app goes here: no new download.
    top = ttk.Frame(root, padding=(16, 16, 16, 0))
    top.grid(row=0, column=0, sticky="nsew")
    top.columnconfigure(1, weight=1)
    url_var = tk.StringVar(value=ini_get(text, "app", "url") or "")
    key_var = tk.StringVar(value=ini_get(text, "app", "key") or "")
    ttk.Label(top, text="Dirección de la app").grid(row=0, column=0, sticky="w", pady=4)
    ttk.Entry(top, textvariable=url_var, width=84).grid(row=0, column=1, sticky="ew", padx=8)
    ttk.Label(top, text="Clave del colector").grid(row=1, column=0, sticky="w", pady=4)
    ttk.Entry(top, textvariable=key_var, width=84, show="•").grid(
        row=1, column=1, sticky="ew", padx=8
    )
    ttk.Label(
        top,
        text=(
            "Para cambiar la clave: en la app, Colectores > Crear clave > Copiar clave. Pegala acá."
        ),
        foreground="#666",
    ).grid(row=2, column=1, sticky="w", padx=8)
    frame = ttk.Frame(root, padding=16)
    frame.grid(row=1, column=0, sticky="nsew")
    root.columnconfigure(0, weight=1)
    frame.columnconfigure(1, weight=1)

    ttk.Label(
        frame,
        text=(
            "Elegí las carpetas del servidor de Assetto Corsa. "
            "Con la carpeta de Assetto Corsa, el colector busca el resto."
        ),
        wraplength=760,
    ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 12))

    ac_var = tk.StringVar(value=str(ac) if ac else "")
    variables = {key: tk.StringVar(value=current.get(key, "")) for key in SETUP_FIELDS}
    labels = {
        "results_dir": "Resultados del servidor",
        "realpenalty_exe": "Real Penalty (ac_penalty.exe)",
        "realpenalty_logs_dir": "Logs de Real Penalty",
        "preset_dir": "Preset de Content Manager",
    }

    def fill_from_ac() -> None:
        folder = Path(ac_var.get())
        if (folder / "server").is_dir():
            for key, value in detect(folder).items():
                variables[key].set(value)
            show_presets(folder)

    def pick_ac() -> None:
        chosen = filedialog.askdirectory(title="Carpeta de Assetto Corsa", parent=root)
        if chosen:
            ac_var.set(str(Path(chosen)))
            fill_from_ac()

    def picker(key: str):
        def pick() -> None:
            if key == "realpenalty_exe":
                chosen = filedialog.askopenfilename(
                    title=labels[key], parent=root, filetypes=[("ac_penalty.exe", "*.exe")]
                )
            else:
                chosen = filedialog.askdirectory(title=labels[key], parent=root)
            if chosen:
                variables[key].set(str(Path(chosen)))
                if key == "preset_dir":
                    preset_text.set(preset_label(Path(chosen)))

        return pick

    ttk.Label(frame, text="Carpeta de Assetto Corsa").grid(row=1, column=0, sticky="w", pady=4)
    ttk.Entry(frame, textvariable=ac_var, width=84).grid(row=1, column=1, sticky="ew", padx=8)
    ttk.Button(frame, text="Buscar…", command=pick_ac).grid(row=1, column=2)
    ttk.Separator(frame).grid(row=2, column=0, columnspan=3, sticky="ew", pady=10)

    # The list shows the names of Content Manager. The saved value is the folder.
    by_label: dict[str, Path] = {}
    preset_text = tk.StringVar()
    preset_box = ttk.Combobox(frame, textvariable=preset_text, width=82, state="readonly")

    def show_presets(folder: Path) -> None:
        by_label.clear()
        by_label.update(preset_labels(presets(folder)))
        preset_box["values"] = list(by_label)
        chosen = variables["preset_dir"].get()
        preset_text.set(preset_label(Path(chosen)) if chosen else "")

    def preset_chosen(_event=None) -> None:
        variables["preset_dir"].set(str(by_label[preset_text.get()]))

    preset_box.bind("<<ComboboxSelected>>", preset_chosen)
    if ac:
        show_presets(ac)
    for row, key in enumerate(SETUP_FIELDS, start=3):
        ttk.Label(frame, text=labels[key]).grid(row=row, column=0, sticky="w", pady=4)
        if key == "preset_dir":
            preset_box.grid(row=row, column=1, sticky="ew", padx=8)
        else:
            ttk.Entry(frame, textvariable=variables[key], width=84).grid(
                row=row, column=1, sticky="ew", padx=8
            )
        ttk.Button(frame, text="Buscar…", command=picker(key)).grid(row=row, column=2)

    # On by default: without the server events, the laps of the Paddock script cannot match.
    relay_var = tk.BooleanVar(value=True)
    ttk.Checkbutton(
        frame,
        text=(
            "Recibir los datos en vivo del servidor a través de Real Penalty "
            "(vueltas, salidas de pista, posiciones)"
        ),
        variable=relay_var,
    ).grid(row=8, column=0, columnspan=3, sticky="w", pady=(6, 0))
    write_var = tk.BooleanVar(value=write_now)
    ttk.Checkbutton(
        frame,
        text='Permitir "Enviar al servidor": escribe el preset, solo con el servidor apagado',
        variable=write_var,
    ).grid(row=7, column=0, columnspan=3, sticky="w", pady=(12, 0))

    saved = {"done": False}

    def save() -> None:
        values = {key: variables[key].get().strip() for key in SETUP_FIELDS}
        app = {"url": url_var.get().strip(), "key": key_var.get().strip()}
        problems = app_problems(app) + setup_problems(values)
        if problems:
            messagebox.showerror("Paddock", "\n".join(problems), parent=root)
            return
        save_setup(config, values, write_var.get(), relay_var.get(), app)
        saved["done"] = True
        root.destroy()

    buttons = ttk.Frame(frame)
    buttons.grid(row=9, column=0, columnspan=3, sticky="e", pady=(16, 0))
    ttk.Button(buttons, text="Cancelar", command=root.destroy).grid(row=0, column=0, padx=8)
    ttk.Button(buttons, text="Guardar", command=save).grid(row=0, column=1)
    root.mainloop()
    return saved["done"]


def install(config: Path) -> int:
    if not setup_window(config):
        say("No se guardó nada. Abrí instalar.bat otra vez para configurar el colector.")
        return 1
    settings = load_settings(config)
    if settings is None:
        return 1
    target, arguments = launch(config)
    result = _powershell(
        MAKE_SHORTCUT,
        {"PADDOCK_TARGET": target, "PADDOCK_ARGS": arguments, "PADDOCK_DIR": str(config.parent)},
    )
    if result.returncode:
        say(f"No se pudo crear el acceso directo: {(result.stderr or result.stdout).strip()}")
        return 1
    text = (
        'Listo. En el escritorio está "Iniciar Paddock". Usalo antes de cada carrera, en lugar de '
        "abrir Real Penalty: abre Real Penalty y el colector. El colector se cierra solo cuando "
        "el servidor se apaga."
    )
    if settings.realpenalty_exe is None:
        text += " collector.ini no tiene realpenalty_exe, así que solo abre el colector."
    say(text)
    return 0


def uninstall() -> int:
    _powershell(REMOVE_SHORTCUT, {})
    say('Listo. El acceso directo "Iniciar Paddock" ya no está en el escritorio.')
    return 0


# Race setup ("Enviar al servidor")

PADDOCK_SCRIPT = "/api/script/paddock.lua"
# A car, track, layout, or weather name: a folder name of AC.
SAFE_NAME = re.compile(r"^[A-Za-z0-9_.\-]*$")
STEAM_ID = re.compile(r"^\d{17}$")


def ini_value(value) -> str:
    """A value for one ini line. A line break or a control character could add a new line,
    for example a new admin password, so they become spaces."""
    return re.sub(r"[\x00-\x1f\x7f]", " ", str(value)).strip()


def safe_name(value) -> str:
    text = str(value or "")
    if not SAFE_NAME.match(text):
        raise ValueError(f"unsafe_name:{text[:40]!r}")
    return text


def read_text(path: Path) -> tuple[str, str]:
    """The text of an ini file and its line end. Content Manager can write CRLF."""
    if not path.exists():
        return "", "\r\n"
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    newline = "\r\n" if "\r\n" in text else "\n"
    return text.replace("\r\n", "\n"), newline


def write_text(path: Path, text: str, newline: str) -> None:
    path.write_bytes(text.replace("\n", newline).encode("utf-8"))


def ini_split(text: str) -> list[tuple[str | None, list[str]]]:
    """The sections of an ini text, in order, with their lines. The first part has no name."""
    parts: list[tuple[str | None, list[str]]] = [(None, [])]
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped.startswith("[") and "]" in stripped:
            parts.append((stripped[1 : stripped.index("]")], [line]))
        else:
            parts[-1][1].append(line)
    return parts


def ini_join(parts: list[tuple[str | None, list[str]]]) -> str:
    return "\n".join(line for _, lines in parts for line in lines)


def ini_get(text: str, section: str, key: str) -> str | None:
    for name, lines in ini_split(text):
        if name is not None and name.upper() == section.upper():
            for line in lines[1:]:
                left, _, right = line.partition("=")
                if right and left.strip().upper() == key.upper():
                    # A comment starts with a space and ";". CARS uses ";" with no space.
                    return re.split(r"\s+;", right)[0].strip()
    return None


def ini_set(text: str, section: str, key: str, value) -> str:
    """Set one key and keep every other line. Adds the key or the section when it is missing."""
    parts = ini_split(text)
    for name, lines in parts:
        if name is not None and name.upper() == section.upper():
            for index, line in enumerate(lines[1:], start=1):
                left, sep, _ = line.partition("=")
                if sep and left.strip().upper() == key.upper():
                    lines[index] = f"{left.rstrip()}={ini_value(value)}"
                    return ini_join(parts)
            # Before the empty lines at the end of the section.
            end = len(lines)
            while end > 1 and not lines[end - 1].strip():
                end -= 1
            lines.insert(end, f"{key}={ini_value(value)}")
            return ini_join(parts)
    body = ini_join(parts).rstrip("\n")
    return f"{body}\n\n[{section}]\n{key}={ini_value(value)}\n"


def car_blocks(text: str) -> list[dict[str, str]]:
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str  # Keep the case of the keys.
    parser.read_string(text or "")
    return [
        dict(parser[name])
        for name in sorted(
            (n for n in parser.sections() if n.upper().startswith("CAR_")),
            key=lambda n: int(n.split("_")[1]) if n.split("_")[1].isdigit() else 999,
        )
    ]


def car_skins(content_dir: Path, model: str) -> list[str]:
    skins = content_dir / "cars" / model / "skins"
    if not skins.is_dir():
        return []
    return sorted(child.name for child in skins.iterdir() if child.is_dir())


def first_skin(content_dir: Path, model: str) -> str:
    names = car_skins(content_dir, model)
    return names[0] if names else ""


def chosen_skin(content_dir: Path, model: str, wanted: str) -> str:
    """The skin that the driver chose, as the folder name of this server (the case can differ).
    Empty when the server has the car's skins and none is this one. When the server has no skin
    list for the car, the choice is used as it is."""
    wanted = wanted.strip()
    if not wanted:
        return ""
    names = car_skins(content_dir, model)
    if not names:
        return wanted
    return next((name for name in names if name.lower() == wanted.lower()), "")


def entry_list(
    old_text: str, entries: list[dict], content_dir: Path, open_slots: int = 10
) -> tuple[str, list[str]]:
    """The new entry list: one car for each league driver, then the open slots (the league
    cars in turn, so a driver can change car), then the spectator slots of the preset (for
    example Race Control). Gives the text and the car models."""
    old = car_blocks(old_text)
    skins: dict[str, str] = {}
    for block in old:
        model = block.get("MODEL", "").lower()
        if model and block.get("SKIN") and model not in skins:
            skins[model] = block["SKIN"]
    cars = []
    for entry in entries:
        model = safe_name(entry["model"])
        guid = str(entry.get("guid") or "")
        cars.append(
            {
                "DRIVERNAME": ini_value(entry["name"]),
                "TEAM": ini_value(entry.get("team", "")),
                "GUID": guid if STEAM_ID.match(guid) else "",
                "MODEL": model,
                "SKIN": chosen_skin(content_dir, model, str(entry.get("skin") or "")),
                "BALLAST": str(int(entry.get("ballast_kg", 0))),
                "SPECTATOR_MODE": "0",
                "RESTRICTOR": str(int(entry.get("restrictor_pct", 0))),
            }
        )
    # The chosen skins first. A driver with no choice gets a skin that no other driver uses, so
    # two drivers do not look the same.
    used = {(car["MODEL"].lower(), car["SKIN"].lower()) for car in cars if car["SKIN"]}
    for car in cars:
        if car["SKIN"]:
            continue
        model = car["MODEL"]
        choices = car_skins(content_dir, model) or [skins.get(model.lower(), "")]
        free = [skin for skin in choices if (model.lower(), skin.lower()) not in used]
        car["SKIN"] = (free or choices)[0] or skins.get(model.lower()) or ""
        used.add((model.lower(), car["SKIN"].lower()))
    league_models = list(dict.fromkeys(car["MODEL"] for car in cars))
    for index in range(open_slots if league_models else 0):
        model = league_models[index % len(league_models)]
        # A skin that no other car uses yet, when the server has one.
        choices = car_skins(content_dir, model) or [skins.get(model.lower(), "")]
        free = [skin for skin in choices if (model.lower(), skin.lower()) not in used]
        skin = (free or choices)[0]
        used.add((model.lower(), skin.lower()))
        cars.append(
            {
                "DRIVERNAME": "",
                "TEAM": "",
                "GUID": "",
                "MODEL": model,
                "SKIN": skin,
                "BALLAST": "0",
                "SPECTATOR_MODE": "0",
                "RESTRICTOR": "0",
            }
        )
    cars += [block for block in old if block.get("SPECTATOR_MODE", "0").strip() == "1"]
    lines = []
    for index, car in enumerate(cars):
        lines.append(f"[CAR_{index}]")
        lines += [f"{key}={ini_value(value)}" for key, value in car.items()]
        lines.append("")
    models = list(dict.fromkeys(car["MODEL"] for car in cars if car.get("MODEL")))
    return "\n".join(lines), models


def server_settings(text: str, content: dict, models: list[str], cars: int) -> str:
    """The new server_cfg.ini: the track, the cars, and the conditions. Other lines stay."""
    track = content["track"]
    old_track = ini_get(text, "SERVER", "TRACK") or ""
    # Keep a prefix such as "csp/3460/../": it tells AC that the server needs CSP.
    prefix = old_track[: old_track.rfind("/") + 1] if old_track.startswith("csp/") else ""
    text = ini_set(text, "SERVER", "TRACK", prefix + safe_name(track["key"]))
    text = ini_set(text, "SERVER", "CONFIG_TRACK", safe_name(track.get("layout", "")))
    text = ini_set(text, "SERVER", "CARS", ";".join(models))
    try:
        clients = int(ini_get(text, "SERVER", "MAX_CLIENTS") or 0)
    except ValueError:
        clients = 0
    text = ini_set(text, "SERVER", "MAX_CLIENTS", max(clients, cars))
    wanted = content.get("conditions") or {}
    if "sun_angle" in wanted:
        text = ini_set(text, "SERVER", "SUN_ANGLE", int(wanted["sun_angle"]))
    if "grip_pct" in wanted:
        text = ini_set(text, "DYNAMIC_TRACK", "SESSION_START", int(wanted["grip_pct"]))
    parts = ini_split(text)
    if "weather" in wanted:
        # One weather only: the announced one.
        parts = [
            part
            for part in parts
            if part[0] is None
            or not part[0].upper().startswith("WEATHER_")
            or part[0].upper() == "WEATHER_0"
        ]
        text = ini_set(ini_join(parts), "WEATHER_0", "GRAPHICS", safe_name(wanted["weather"]))
        parts = ini_split(text)
    weathers = [name for name, _ in parts if name and name.upper().startswith("WEATHER_")] or [
        "WEATHER_0"
    ]
    for name in weathers:
        if "air_temp_c" in wanted:
            text = ini_set(text, name, "BASE_TEMPERATURE_AMBIENT", int(wanted["air_temp_c"]))
        if "road_offset_c" in wanted:
            text = ini_set(text, name, "BASE_TEMPERATURE_ROAD", int(wanted["road_offset_c"]))
    return text


def _quoted(value) -> str:
    """A CSP option value in quotes. A quote in the value cannot close it early."""
    return "'" + ini_value(value).replace("'", "") + "'"


def csp_options(text: str, script: dict) -> str:
    """The CSP options with the Paddock script section. The other sections stay."""
    parts = ini_split(text)
    used = []
    for name, lines in parts:
        if name and name.upper().startswith("SCRIPT_"):
            used.append(name)
            if any(PADDOCK_SCRIPT in line for line in lines):
                text = ini_set(text, name, "SCRIPT", _quoted(script["url"]))
                return ini_set(text, name, "raceCode", _quoted(script["race_code"]))
    numbers = {int(n.split("_")[1]) for n in used if n.split("_")[1].isdigit()}
    section = f"SCRIPT_{max(numbers, default=0) + 1}"
    text = ini_set(text, section, "SCRIPT", _quoted(script["url"]))
    return ini_set(text, section, "raceCode", _quoted(script["race_code"]))


def server_running(preset_dir: Path) -> bool:
    """True when an AC server runs on this PC, or the TCP port of the preset is in use."""
    if process_running("acServer.exe"):
        return True  # Not Windows: the port check below still works.
    text, _ = read_text(preset_dir / "server_cfg.ini")
    try:
        port = int(ini_get(text, "SERVER", "TCP_PORT") or 0)
    except ValueError:
        port = 0
    if port:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            probe.bind(("0.0.0.0", port))
        except OSError:
            return True
        finally:
            probe.close()
    return False


def write_setup(
    preset_dir: Path, content: dict, now: datetime | None = None, open_slots: int = 10
) -> Path:
    """Write the race setup into the preset. Gives the folder with the copy of the old files."""
    now = now or datetime.now()
    backup = preset_dir / "paddock-backups" / now.strftime("%Y%m%d-%H%M%S")
    backup.mkdir(parents=True, exist_ok=True)
    names = ("server_cfg.ini", "entry_list.ini", "csp_extra_options.ini", "cm_welcome.txt")
    for name in names:
        if (preset_dir / name).exists():
            shutil.copy2(preset_dir / name, backup / name)
    content_dir = preset_dir.parent.parent / "content"
    entries_old, entries_newline = read_text(preset_dir / "entry_list.ini")
    entries_text, models = entry_list(entries_old, content["entries"], content_dir, open_slots)
    cfg_old, cfg_newline = read_text(preset_dir / "server_cfg.ini")
    cfg_text = server_settings(cfg_old, content, models, len(car_blocks(entries_text)))
    csp_old, csp_newline = read_text(preset_dir / "csp_extra_options.ini")
    csp_text = csp_options(csp_old, content["script"])
    write_text(preset_dir / "entry_list.ini", entries_text, entries_newline)
    write_text(preset_dir / "server_cfg.ini", cfg_text, cfg_newline)
    write_text(preset_dir / "csp_extra_options.ini", csp_text, csp_newline)
    welcome_old, welcome_newline = read_text(preset_dir / "cm_welcome.txt")
    # The copy has the bytes of the file, with its line ends.
    welcome_text = welcome_with_csp(welcome_old, csp_text.replace("\n", csp_newline))
    write_text(preset_dir / "cm_welcome.txt", welcome_text, welcome_newline)
    return backup


CSP_BLOCK = re.compile(r"\t*\$CSP0:[A-Za-z0-9+/=]*")


def welcome_with_csp(welcome: str, csp_text: str) -> str:
    """The welcome text of the preset with a new copy of the CSP options. Content Manager does
    not read csp_extra_options.ini when it starts a server: it sends the copy that it keeps at
    the end of cm_welcome.txt, made when an admin saved the preset. The copy is 32 tabs, then
    $CSP0: and the options file, compressed with zlib, in base64 without "=". The tabs hide it
    in the chat of the players."""
    visible = CSP_BLOCK.sub("", welcome).rstrip()
    packed = base64.b64encode(zlib.compress(csp_text.rstrip("\r\n").encode("utf-8"), 9))
    return visible + "\t" * 32 + "$CSP0:" + packed.decode("ascii").rstrip("=")


CONTENT_MANAGER = ("Content Manager.exe", "Content Manager Safe.exe")


def content_manager_open() -> bool:
    return any(process_running(name) for name in CONTENT_MANAGER)


def push_error(error: Exception) -> str:
    """A reason for the app, as "code:detail". The app shows a text and a fix for each code."""

    def name(path) -> str:
        return Path(str(path)).name if path else ""

    if isinstance(error, PermissionError):
        return f"permission_denied:{name(error.filename)}"
    if isinstance(error, FileNotFoundError):
        return f"file_missing:{name(error.filename)}"
    if isinstance(error, configparser.Error):
        return f"bad_file:{type(error).__name__}"
    if isinstance(error, (KeyError, ValueError)):
        return f"bad_setup:{str(error)[:60]}"
    if isinstance(error, OSError):
        return f"write_failed:{(error.strerror or type(error).__name__)[:60]}"
    return f"unexpected:{type(error).__name__}"


def handle_command(app: App, settings: Settings, reported: dict[int, str]) -> None:
    """Do the push that waits, if any. A step goes to the app one time only."""
    command = app.get_command()
    push_id, content = command.get("id"), command.get("content")
    if not push_id or not content:
        return

    def tell(status: str, error: str = "") -> None:
        if reported.get(push_id) != status:
            app.report(push_id, status, error)
            reported[push_id] = status

    if not settings.write_server_config or settings.preset_dir is None:
        tell("failed", "writing_disabled")
        return
    target = chosen_preset(settings.preset_dir, content.get("preset"))
    if target is None:
        tell("failed", "unknown_preset")
        return
    if server_running(target):
        tell("waiting", "server_running")
        return
    if content_manager_open():
        # Content Manager keeps the preset in its memory, and it saves that copy over the files
        # when it starts the server. It reads the files again only when it opens.
        tell("waiting", "content_manager_open")
        return
    try:
        # The admin sets the free slots in the app. An old app sends no number.
        slots = content.get("open_slots", settings.open_slots)
        backup = write_setup(target, content, open_slots=int(slots))
    except Exception as error:  # Any failure goes to the app, with a reason the admin can act on.
        log.exception("Writing the race setup failed")
        tell("failed", push_error(error))
        return
    log.info(
        "Wrote the race setup of round %s into %s. Copy of the old files: %s",
        content["round"]["number"],
        target.name,
        backup,
    )
    if target != settings.preset_dir:
        use_preset(settings, target)
    tell("done")


def preset_list(settings: Settings) -> list[dict]:
    """The presets next to the preset of collector.ini, for the list in the app."""
    if settings.preset_dir is None:
        return []
    found = presets_in(settings.preset_dir.parent)
    return [{"folder": p.name, "name": label} for label, p in preset_labels(found).items()]


def chosen_preset(current: Path, folder: str | None) -> Path | None:
    """The preset of a push. Only a preset folder next to the preset of collector.ini: a name
    from the app cannot point to another folder."""
    if not folder:
        return current
    for preset in presets_in(current.parent):
        if preset.name == folder:
            return preset
    return None


def use_preset(settings: Settings, preset: Path) -> None:
    """The admin chose another preset in the app. It stays the preset for the next starts."""
    old_cfg = settings.preset_dir / "server_cfg.ini" if settings.preset_dir else None
    settings.preset_dir = preset
    if settings.server_cfg is None or settings.server_cfg == old_cfg:
        settings.server_cfg = preset / "server_cfg.ini"
    if settings.config_path and settings.config_path.exists():
        text, newline = read_text(settings.config_path)
        write_text(settings.config_path, ini_set(text, "server", "preset_dir", preset), newline)
    log.info("The preset is now %s", preset)


UPLOAD_LOCK = threading.Lock()  # The main loop and an automatic restart can both upload.


def upload_pending(app: App, state: State) -> bool:
    """Send what is waiting. Gives False after a failure, so the caller waits longer."""
    with UPLOAD_LOCK:
        return _upload_pending(app, state)


def _upload_pending(app: App, state: State) -> bool:
    for sha256, name, kind, spooled in state.unsent_files():
        try:
            result = app.send_file(name, kind, Path(spooled).read_bytes())
        except urllib.error.HTTPError as error:
            if 400 <= error.code < 500 and error.code not in (401, 403, 408, 429):
                # The app refuses this file. Sending it again does not help.
                log.error("App refused %s: HTTP %s", name, error.code)
                state.mark_file(sha256, f"refused_{error.code}")
                continue
            log.warning("Upload of %s failed: HTTP %s", name, error.code)
            return False
        except (urllib.error.URLError, OSError) as error:
            log.warning("Upload of %s failed: %s", name, error)
            return False
        state.mark_file(sha256, result.get("status", "sent"))
        log.info("Sent %s: %s", name, result.get("status"))
    while rows := state.unsent_events(EVENT_BATCH):
        run_id = rows[0][0]
        batch = [(seq, body) for row_run, seq, body in rows if row_run == run_id]
        events = [{**json.loads(body), "seq": seq} for seq, body in batch]
        try:
            app.send_events(run_id, events)
        except (urllib.error.URLError, OSError) as error:
            log.warning("Event upload failed: %s", error)
            return False
        state.mark_events(run_id, [seq for seq, _ in batch])
    return True


# UDP plugin events


class Reader:
    """Little-endian reader for the AC UDP plugin packets."""

    def __init__(self, data: bytes):
        self.buf = io.BytesIO(data)

    def _unpack(self, fmt: str, size: int):
        raw = self.buf.read(size)
        if len(raw) != size:
            raise struct.error("short packet")
        return struct.unpack(fmt, raw)[0]

    def byte(self) -> int:
        return self._unpack("<B", 1)

    def uint16(self) -> int:
        return self._unpack("<H", 2)

    def uint32(self) -> int:
        return self._unpack("<I", 4)

    def int32(self) -> int:
        return self._unpack("<i", 4)

    def single(self) -> float:
        return self._unpack("<f", 4)

    def vec3(self) -> tuple[float, float, float]:
        return self.single(), self.single(), self.single()

    def string(self) -> str:
        return self.buf.read(self.byte()).decode("ascii", errors="replace")

    def stringw(self) -> str:
        return self.buf.read(self.byte() * 4).decode("utf-32-le", errors="replace")


def time_of_day(sun_angle: float) -> str:
    """The clock time of an AC sun angle: 0 is 13:00, and 16 degrees is one hour."""
    minutes = round(13 * 60 + sun_angle * 60 / 16)
    minutes = max(0, min(24 * 60 - 1, minutes))
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def server_conditions(path: Path | None) -> dict:
    """The time of day and the start grip from server_cfg.ini. The collector only reads it."""
    if path is None:
        return {}
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    try:
        if not parser.read(path, encoding="utf-8"):
            return {}
    except (configparser.Error, UnicodeDecodeError):
        return {}
    found: dict = {}
    try:
        found["time_of_day"] = time_of_day(float(parser.get("SERVER", "SUN_ANGLE")))
    except (configparser.Error, ValueError):
        pass
    try:
        found["grip_pct"] = int(parser.get("DYNAMIC_TRACK", "SESSION_START"))
    except (configparser.Error, ValueError):
        pass
    return found


def parse_packet(data: bytes, drivers: dict[int, dict]) -> dict | None:
    """One UDP packet to one event, or None for a packet that the app does not use.
    drivers maps car IDs to the driver, so events can carry the GUID."""
    reader = Reader(data)
    packet = reader.byte()

    def car(car_id: int) -> dict:
        return {"car_id": car_id, **drivers.get(car_id, {})}

    if packet == NEW_SESSION:
        reader.byte()  # protocol version
        reader.byte()  # session index
        reader.byte()  # current session index
        reader.byte()  # session count
        reader.stringw()  # server name
        track = reader.string()
        layout = reader.string()
        name = reader.string()
        kind = reader.byte()
        minutes = reader.uint16()
        laps = reader.uint16()
        data = {
            "track": track,
            "layout": layout,
            "name": name,
            "type": kind,
            "minutes": minutes,
            "laps": laps,
        }
        try:
            # The conditions of the session. An old server can send a shorter packet.
            data["wait_seconds"] = reader.uint16()
            data["air_temp_c"] = reader.byte()
            data["road_temp_c"] = reader.byte()
            data["weather"] = reader.string()
            # The time since the start of the session. Below 0 before the start lights of a race.
            data["elapsed_ms"] = reader.int32()
        except struct.error:
            pass
        return {"kind": "session_started", "data": data}
    if packet in (NEW_CONNECTION, CONNECTION_CLOSED):
        name = reader.stringw()
        guid = reader.stringw()
        car_id = reader.byte()
        model = reader.string()
        if packet == NEW_CONNECTION:
            drivers[car_id] = {"guid": guid, "name": name, "car_model": model}
        else:
            drivers.pop(car_id, None)
        kind = "connected" if packet == NEW_CONNECTION else "disconnected"
        return {
            "kind": kind,
            "data": {"car_id": car_id, "guid": guid, "name": name, "car_model": model},
        }
    if packet == LAP_COMPLETED:
        car_id = reader.byte()
        lap_ms = reader.uint32()
        cuts = reader.byte()
        return {"kind": "lap_completed", "data": {**car(car_id), "lap_ms": lap_ms, "cuts": cuts}}
    if packet == CLIENT_EVENT:
        event = reader.byte()
        car_id = reader.byte()
        other = reader.byte() if event == CE_COLLISION_WITH_CAR else None
        speed = reader.single()
        x, y, z = reader.vec3()
        data = {**car(car_id), "speed_kmh": round(speed, 1), "x": x, "y": y, "z": z}
        if event == CE_COLLISION_WITH_CAR:
            data["other"] = car(other) if other is not None else None
            return {"kind": "collision_car", "data": data}
        if event == CE_COLLISION_WITH_ENV:
            return {"kind": "collision_env", "data": data}
        return None
    if packet == CAR_UPDATE:
        car_id = reader.byte()
        x, _y, z = reader.vec3()
        vx, vy, vz = reader.vec3()  # velocity, in m/s
        reader.byte()  # gear
        reader.uint16()  # rpm
        spline = reader.single()
        speed = round(math.sqrt(vx * vx + vy * vy + vz * vz) * 3.6, 1)
        return {
            "kind": "car_update",
            "data": {"car_id": car_id, "x": x, "z": z, "n": spline, "speed_kmh": speed},
        }
    if packet == CHAT:
        return {"kind": "chat", "data": {"car_id": reader.byte(), "message": reader.stringw()}}
    if packet == END_SESSION:
        return {"kind": "session_ended", "data": {"result_file": reader.stringw()}}
    if packet == CLIENT_LOADED:
        return {"kind": "client_loaded", "data": car(reader.byte())}
    return None


class EventListener(threading.Thread):
    """Listens as a Content Manager extra plugin. With request_positions on, it asks the
    server for car positions at each new session. It sends nothing else."""

    def __init__(
        self,
        settings: Settings,
        state: State,
        run_id: str,
        live: LiveCars | None = None,
        restarter: AutoRestarter | None = None,
    ):
        super().__init__(daemon=True, name="udp")
        self.settings = settings
        self.state = state
        self.run_id = run_id
        self.live = LIVE_CARS if live is None else live  # For the Real Penalty web filter.
        self.restarter = restarter
        self.real_penalty: RealPenaltyLink | None = None
        self.seq = 0
        self.store_lock = threading.Lock()  # The restart countdown also stores events.
        self.drivers: dict[int, dict] = {}
        self.sock: socket.socket | None = None
        # Positions come many times a second. They go to the app in chunks of 5 seconds.
        self.chunk_start: float | None = None
        self.chunk: dict[str, list[list[float]]] = {}

    def _store(self, event: dict) -> None:
        with self.store_lock:
            self.state.add_event(self.run_id, self.seq, event)
            self.seq += 1

    def store(self, kind: str, data: dict, now: float) -> None:
        """Store an event of the collector itself, for example an automatic restart."""
        self._store(
            {"kind": kind, "at": datetime.fromtimestamp(now, UTC).isoformat(), "data": data}
        )

    def on_real_penalty_event(self, event: dict, now: float) -> None:
        """Store each event of the Real Penalty interface for the app, then look for a restart."""
        if event.get("type") != "startConfirm":  # The answer to a subscribe request.
            self.store("rp_event", event, now)
        if self.restarter is not None:
            self.restarter.on_real_penalty_event(event, now)

    def send_to_server(self, packet: bytes) -> bool:
        """Send one packet to the UDP plugin port of the AC server."""
        port = self.settings.server_udp_port
        if not (port and self.sock):
            return False
        try:
            self.sock.sendto(packet, ("127.0.0.1", port))
        except OSError as error:
            log.warning("Cannot send to the AC server: %s", error)
            return False
        return True

    def flush_positions(self) -> dict | None:
        if self.chunk_start is None or not self.chunk:
            return None
        event = {
            "kind": "positions",
            "at": datetime.fromtimestamp(self.chunk_start, UTC).isoformat(),
            "data": {"cars": self.chunk},
        }
        self._store(event)
        self.chunk_start, self.chunk = None, {}
        return event

    def add_position(self, data: dict, now: float) -> None:
        if self.chunk_start is not None and now - self.chunk_start >= POSITION_CHUNK_SECONDS:
            self.flush_positions()
        if self.chunk_start is None:
            self.chunk_start = now
        driver = self.drivers.get(data["car_id"], {})
        key = driver.get("guid") or f"car:{data['car_id']}"
        offset_ms = round((now - self.chunk_start) * 1000)
        self.chunk.setdefault(key, []).append(
            [offset_ms, round(data["x"], 1), round(data["z"], 1), round(data["n"], 4)]
        )

    def request_positions(self) -> None:
        settings = self.settings
        if not (settings.request_positions and settings.server_udp_port and self.sock):
            return
        packet = struct.pack("<BH", REALTIMEPOS_INTERVAL, settings.position_interval_ms)
        self.sock.sendto(packet, ("127.0.0.1", settings.server_udp_port))
        log.info("Asked the server for positions every %s ms", settings.position_interval_ms)

    def handle(self, data: bytes, source: str, now: float | None = None) -> dict | None:
        if source not in LOCAL_ADDRESSES:
            log.warning("Ignored a UDP packet from %s", source)
            return None
        try:
            event = parse_packet(data, self.drivers)
        except (struct.error, IndexError, UnicodeDecodeError):
            return None  # A short or broken packet must not stop the listener.
        if event is None:
            return None
        now = time.time() if now is None else now
        if event["kind"] == "chat":
            # The damage reports of the drivers come as chat messages. A chat message is private:
            # the collector never stores it and never sends it to the app.
            if self.restarter is not None:
                self.restarter.on_chat(event["data"]["car_id"], event["data"]["message"], now)
            return None
        if event["kind"] == "car_update":
            self.live.position(event["data"]["car_id"], now)
            self.add_position(event["data"], now)
            if self.restarter is not None:
                data = event["data"]
                self.restarter.on_position(data["car_id"], data["n"], now, data["speed_kmh"])
            return event
        if event["kind"] == "connected":
            self.live.connected(event["data"]["car_id"], event["data"]["guid"])
        elif event["kind"] == "disconnected":
            self.live.closed(event["data"]["car_id"])
        if event["kind"] in ("session_started", "session_ended"):
            self.flush_positions()
        if event["kind"] == "session_started":
            event["data"].update(server_conditions(self.settings.server_cfg))
        event["at"] = datetime.fromtimestamp(now, UTC).isoformat()
        self._store(event)
        if event["kind"] == "session_started":
            self.request_positions()
            if self.real_penalty is not None:
                self.real_penalty.subscribe()  # Real Penalty can have started again.
        if self.restarter is not None:
            # After the store: the event of the incident goes to the app before the restart.
            self.restarter.on_event(event, now)
        return event

    def run(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", self.settings.udp_port))
        self.sock.settimeout(1.0)
        log.info("Listening for UDP plugin events on 127.0.0.1:%s", self.settings.udp_port)
        self.request_positions()  # A session can already run when the collector starts.
        while True:
            try:
                data, (source, _port) = self.sock.recvfrom(4096)
            except TimeoutError:
                if self.chunk_start and time.time() - self.chunk_start >= POSITION_CHUNK_SECONDS:
                    self.flush_positions()
                continue
            except OSError:
                continue  # Windows can report a closed remote port here. It is harmless.
            self.handle_safely(data, source)

    def handle_safely(self, data: bytes, source: str) -> None:
        """One packet that raises must not stop the listener for the rest of the race."""
        try:
            self.handle(data, source)
        except Exception:
            log.exception("UDP event error")


# The Real Penalty server interface
#
# Real Penalty sends its events (penalties, pit lane, flags) to each program that subscribes on
# external_interface_udp_port, with ADMIN_PSW as the password. The interface takes no commands.
# For a command, the collector sends Real Penalty a chat event of the AC server on its plugin
# port, as if the car of an admin typed "/RPADMIN <command>". So an admin of Real Penalty
# ([Admin] GUIDs in ac_settings.ini) must be on the server.
#
# Real Penalty ignores some commands with no message, for example fcyoff just after the yellow
# starts. So the collector waits for the event of the command, and sends the command again.
# The safety car, the full course yellow, and the VSC work only in a race. The VSC also needs a
# reference lap.

# Each command and the event that confirms it.
RP_COMMANDS = {
    "redflag": "redFlag",
    "scon": "scDeployed",
    "scoff": "scThisLap",
    "fcyon": "fcyDeployed",
    "fcyoff": "fcyEnding",
    "vscon": "vscDeployed",
    "vscoff": "vscEnding",
}
RP_SUBSCRIBE_SECONDS = 5.0  # Between two requests, until Real Penalty answers.
# Between two requests after the answer. A Real Penalty that started again sends no events until
# the next request. A second request to the same Real Penalty does not double the events.
RP_RESUBSCRIBE_SECONDS = 15.0


def admin_command(car_id: int, command: str) -> bytes:
    """The chat event of the AC server for an admin command that the car typed."""
    text = f"/RPADMIN {command}"
    return struct.pack("<BBB", CHAT, car_id, len(text)) + text.encode("utf-32-le")


class RealPenaltyLink(threading.Thread):
    """Gets the events of Real Penalty and gives it commands. drivers maps car IDs to the
    driver, from the server events. on_event(event, now) gets each event of Real Penalty."""

    def __init__(
        self,
        port: int,
        password: str,
        plugin_port: int,
        admins: set[str],
        drivers: dict[int, dict],
        on_event=None,
    ):
        super().__init__(daemon=True, name="rp-interface")
        self.port = port
        self.password = password
        self.plugin_port = plugin_port
        self.admins = admins
        self.drivers = drivers
        self.on_event = on_event
        self.confirmed = False
        self.admin_cars: dict[str, int] = {}  # GUID -> car ID, from the Real Penalty events.
        self.counts: Counter[str] = Counter()  # The events of each type so far.
        self.changed = threading.Condition()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(1.0)

    @classmethod
    def from_exe(cls, exe: Path, drivers: dict[int, dict], on_event=None) -> RealPenaltyLink | None:
        """The link for the settings of this Real Penalty, or None when the interface is off."""

        def ini(name: str) -> configparser.ConfigParser:
            parser = configparser.ConfigParser(strict=False, interpolation=None)
            parser.read_string(read_rp_settings(exe.parent / name)[1])
            return parser

        try:
            settings = ini("settings.ini")
            port = settings.getint("General", "external_interface_udp_port")
            plugin_port = settings.getint("General", "UDP_PORT")
            password = settings.get("General", "ADMIN_PSW", fallback="").strip()
            guids = ini("ac_settings.ini").get("Admin", "GUIDs", fallback="")
        except (OSError, configparser.Error, ValueError):
            return None
        admins = {guid.strip() for guid in guids.split(";") if guid.strip()}
        return cls(port, password, plugin_port, admins, drivers, on_event)

    def _send(self, packet: bytes, port: int) -> None:
        try:
            self.sock.sendto(packet, ("127.0.0.1", port))
        except OSError as error:
            log.warning("Cannot send to Real Penalty: %s", error)

    def subscribe(self) -> None:
        request = {"request": "start", "password": self.password}
        self._send(json.dumps(request).encode("utf-8"), self.port)

    def handle(self, data: bytes, now: float | None = None) -> None:
        try:
            event = json.loads(data.decode("utf-8", errors="replace"))
            kind = str(event["type"])
        except (ValueError, KeyError, TypeError):
            return
        driver = event.get("driver")
        if isinstance(driver, dict) and driver.get("guid") in self.admins:
            self.admin_cars[driver["guid"]] = driver.get("carId")
        if kind == "startConfirm" and not self.confirmed:
            log.info("Real Penalty sends its events to the collector")
        with self.changed:
            self.confirmed = self.confirmed or kind == "startConfirm"
            self.counts[kind] += 1
            self.changed.notify_all()
        if self.on_event is not None:
            self.on_event(event, time.time() if now is None else now)

    def admin_car(self) -> int | None:
        """The car of an admin on the server, or None."""
        for car_id, driver in list(self.drivers.items()):
            if driver.get("guid") in self.admins:
                return car_id
        # The collector started after the admin joined: the car from a Real Penalty event.
        for car_id in list(self.admin_cars.values()):
            if car_id is not None and car_id not in self.drivers:
                return car_id
        return None

    def command(self, name: str, attempts: int = 6, wait: float = 5.0) -> bool:
        """Give an admin command (a key of RP_COMMANDS). True when Real Penalty confirms it.
        It blocks for up to attempts * wait seconds, and gives up at a new session."""
        expected = RP_COMMANDS[name]
        for attempt in range(attempts):
            car_id = self.admin_car()
            if car_id is None:
                log.warning("Real Penalty %s not sent: no admin is on the server", name)
                return False
            if attempt:
                self.subscribe()  # Real Penalty can have started again.
            with self.changed:
                before, session = self.counts[expected], self.counts["newSession"]
            self._send(admin_command(car_id, name), self.plugin_port)
            with self.changed:

                def answered(before: int = before, session: int = session) -> bool:
                    return self.counts[expected] > before or self.counts["newSession"] != session

                self.changed.wait_for(answered, wait)
                if self.counts[expected] > before:
                    log.info("Real Penalty did %s", name)
                    return True
                if self.counts["newSession"] != session:
                    return False
        log.warning("Real Penalty did not confirm %s", name)
        return False

    def run(self) -> None:
        next_request = 0.0
        while not STOP.is_set():
            if time.time() >= next_request:
                wait = RP_RESUBSCRIBE_SECONDS if self.confirmed else RP_SUBSCRIBE_SECONDS
                next_request = time.time() + wait
                self.subscribe()
            try:
                data, (source, _port) = self.sock.recvfrom(65535)
            except OSError:
                continue  # A timeout, or Real Penalty does not run yet.
            if source in LOCAL_ADDRESSES:
                try:
                    self.handle(data)
                except Exception:  # The link must keep running. The log has the details.
                    log.exception("Real Penalty interface error")


# Automatic restarts
#
# The league rule: a crash in the first lap of a race restarts the race. The collector does the
# restart by itself, so the admin does not have to see the crash and type the command:
#
# - A trigger is a collision with a car or with the track, a Real Penalty cut penalty, or a Real
#   Penalty false start (a jump start penalty or DSQ). There are only about 6 drivers, so a drive
#   through for a false start is worth nothing: the race restarts instead.
# - A collision is not enough. The impact speed of the UDP event says little (132 km/h for a car
#   that moved at 5 km/h). So after a collision the collector waits restart_crash_delay_seconds
#   (5) for the evidence, and then it judges the hit, for each car in it:
#   - The damage report that paddock.lua of each driver sends as a chat message (DAMAGE_PREFIX):
#     the new damage since before the hit. A heavy hit: a wheel with any damage (yellow or
#     worse), a red engine or gearbox, or 3 or more orange parts (a body side counts here, but
#     never alone).
#   - The most speed lost in one second (positions, restart_min_speed_loss_kmh).
#   - A car on its side or upside down (the report of the script says it): always heavy. Such a
#     report also starts a red flag by itself, for a roll with no collision (a bump, a cliff).
#   The collision event comes 0 to 4 seconds after the impact, so the evidence is searched in
#   the LOOKBACK_SECONDS before the event, and in the wait after it.
#   - A car with OFF_TRACK_WHEELS wheels or more outside the track is in the way.
#   Only a heavy hit or a car outside the track gets a red flag. A light hit does nothing. A car
#   with no damage report and no speed (no script, no positions) falls back to the impact speed
#   of the event (restart_min_impact_kmh).
# - Only in a race session, from the start lights until the first car has done
#   restart_window_percent (90) of lap 1. That needs the car positions (request_positions).
#   Without positions: until the first car completes lap 1, and at most restart_window_seconds
#   after the start. The window is checked when the incident happens, not at the red flag.
#   A false start can come just before the lights, and it counts.
# - After a crash or a cut penalty, the collector waits restart_crash_delay_seconds (5) before
#   the red flag. Only a false start gets the red flag at once. The restart comes
#   restart_countdown_seconds (10) after the red flag.
# - The collector stores the restart and its cause first, and sends it to the app during the
#   countdown. Without the app, the restart still happens: the event stays in the spool and
#   goes to the app later.
# - The countdown shows a red flag: chat messages that start with RED_FLAG. The Paddock script
#   (paddock.lua) shows them as a red flag with the countdown on the screen of each driver. With
#   the Real Penalty interface on, Real Penalty also shows its red flag and plays its sound.
# - The cut penalties and the false starts come from the Real Penalty interface, and also from
#   its race log, for a server with the interface off.
# - Then the collector sends RESTART_SESSION to the AC server. The new start can restart again.
# - "Reinicio automático" in the tray menu turns it on and off. Off also stops a countdown.

RED_FLAG = "BANDERA ROJA"  # paddock.lua looks for chat messages that start with this text.
RESTART_UPLOAD_WAIT = 5.0  # Extra seconds for the upload of the restart, after the countdown.
CHAT_AT = {10, 5, 3, 2, 1}  # The countdown seconds with a chat message. The script counts down.
# A Steam name can hold any text, also " - Cause: jump". So each pattern starts at the time stamp of
# the line, and the name is greedy: the last " - GUID: " of the line is the real one, and the
# fields after it come from Real Penalty. The name and the GUID then come from the server events.
LOG_START = r"^\d{4}-\d\d-\d\d [\d:.]+: "
NEW_PENALTY = re.compile(
    LOG_START + r"New penalty - Car ID: (\d+) - Name: (.*) - GUID: (\d*) - Penalty: "
    r"[A-Za-z0-9 &]+ - Cause: (\w+) - Other: "
)
JUMP_DSQ = re.compile(
    LOG_START + r"(?:DSQ|Set disqualified) - (?:Rolling )?Jump Start - "
    r"Car ID: (\d+) - Name: (.*) - GUID: (\d*) ---- speed: [\d.]+(?: - distance: [\d.]+)?\s*$"
)
PENALTY_CAUSES = {"cutting": "cut", "jump": "false_start"}
WAIT_CAUSES = ("collision_car", "collision_env", "cut", "flip")  # These wait for the red flag.
LOG_MAX_AGE_SECONDS = 10.0  # A log line older than this never starts a restart.
RESTART_LATE_SECONDS = 10.0  # A restart this much later than planned is cancelled.
LAP_START_SIDE = 0.5  # A spline position above this is before the start line, below it after.
# The damage report of paddock.lua: "PDK1;<4 body zones>;<4 wheels>;<engine>;<gearbox>;<wheels
# outside the track>;<raw values>". Each part has a level: 0 none, 1 yellow, 2 orange, 3 red.
DAMAGE_PREFIX = "PDK1;"
OFF_TRACK_WHEELS = 3  # A car with this many wheels outside the track is in the way.
HEAVY_ORANGE_PARTS = 3  # This many new orange parts (or worse) are a heavy hit.
HIT_SPAN_SECONDS = 1.0  # A speed loss is the most speed lost in this time.
# The collision event of the AC server comes 0 to 4 seconds after the impact: the speed drop and
# the damage report of the driver come first. So the evidence is searched in this time before the
# event. A damage report older than this is the state before the hit.
LOOKBACK_SECONDS = 6.0
SPEED_KEEP_SECONDS = 15.0
REPORT_KEEP = 20
CAUSE_TEXT = {
    "collision_car": "choque entre autos",
    "collision_env": "choque contra la pista",
    "cut": "penalización por corte",
    "false_start": "largada en falso",
    "flip": "auto volcado",
}


def chat_packet(text: str) -> bytes:
    """BROADCAST_CHAT: a chat message from the server to every driver."""
    text = text[:255]
    return struct.pack("<BB", BROADCAST_CHAT, len(text)) + text.encode("utf-32-le")


def cause_text(trigger: dict) -> str:
    """The cause for the drivers, for example "choque entre autos: Driver 05 y Driver 03"."""
    name = trigger.get("name") or f"auto {trigger.get('car_id')}"
    text = f"{CAUSE_TEXT[trigger['cause']]}: {name}"
    other = trigger.get("other") or {}
    if trigger["cause"] == "collision_car" and other:
        text += f" y {other.get('name') or 'auto ' + str(other.get('car_id'))}"
    return text


def penalty_trigger(line: str) -> dict | None:
    """A restart trigger from one line of a Real Penalty race log, or None."""
    if match := JUMP_DSQ.search(line):
        car_id, name, guid = match.groups()
        return {"cause": "false_start", "car_id": int(car_id), "name": name, "guid": guid}
    if (match := NEW_PENALTY.search(line)) and match.group(4).lower() in PENALTY_CAUSES:
        car_id, name, guid, cause = match.groups()
        return {
            "cause": PENALTY_CAUSES[cause.lower()],
            "car_id": int(car_id),
            "name": name,
            "guid": guid,
        }
    return None


def event_trigger(event: dict) -> dict | None:
    """A restart trigger from one event of the Real Penalty interface, or None."""
    kind, penalty, driver = event.get("type"), event.get("penalty"), event.get("driver")
    cause = None
    if kind == "dsq" and event.get("cause") == "jumpStart":
        cause = "false_start"
    elif kind in ("newPenalty", "newSecondsPenalty") and isinstance(penalty, dict):
        cause = PENALTY_CAUSES.get(str(penalty.get("cause", "")).lower())
    if cause is None or not isinstance(driver, dict) or not isinstance(driver.get("carId"), int):
        return None
    return {
        "cause": cause,
        "car_id": driver["carId"],
        "name": driver.get("name", ""),
        "guid": driver.get("guid", ""),
    }


def parse_damage(message: str) -> dict | None:
    """The damage report of paddock.lua in a chat message, or None for any other message."""
    if not message.startswith(DAMAGE_PREFIX):
        return None
    parts = message[len(DAMAGE_PREFIX) :].split(";")
    try:
        levels = [int(char) for char in "".join(parts[:4])]
        out = int(parts[4])
    except (ValueError, IndexError):
        return None
    if len(levels) != 10 or any(not 0 <= level <= 3 for level in levels):
        return None
    return {
        "levels": levels,
        "out": out,
        "raw": parts[5] if len(parts) > 5 else "",
        "flipped": len(parts) > 6 and parts[6] == "1",  # On its side or upside down.
    }


def new_damage(before: list[int], after: list[int]) -> list[int]:
    """The parts that got worse: their new level. The others are 0. A car can have old damage."""
    return [now if now > was else 0 for was, now in zip(before, after, strict=True)]


def heavy_damage(levels: list[int]) -> bool:
    """New damage of a heavy hit. levels: 4 body sides, 4 wheels, the engine, the gearbox.
    A body side alone is never enough, not even a red one. It counts only with other parts."""
    wheels, engine_and_gearbox = levels[4:8], levels[8:10]
    return (
        any(wheels)  # A wheel with any damage: the suspension can be bent.
        or any(level == 3 for level in engine_and_gearbox)  # A red critical part.
        or sum(level >= 2 for level in levels) >= HEAVY_ORANGE_PARTS  # Orange or worse.
    )


def biggest_speed_loss(samples: list[tuple[float, float]]) -> float | None:
    """The most speed that a car lost within HIT_SPAN_SECONDS, from (time, km/h) samples.
    None when there are no two samples that close."""
    best = None
    for index, (at, speed) in enumerate(samples):
        later = [v for t, v in samples[index + 1 :] if t - at <= HIT_SPAN_SECONDS]
        if later:
            best = max(best or 0.0, speed - min(later))
    return best


def judge_car(
    impact_at: float, reports: list, speeds: list, min_speed_loss: float
) -> tuple[str | None, bool]:
    """Why the hit was heavy for one car, or None. And whether there was any data at all.
    reports: (time, damage report) of the car. speeds: (time, km/h) from the positions."""
    known = False
    older = [report for at, report in reports if at <= impact_at - LOOKBACK_SECONDS]
    newer = [report for at, report in reports if at > impact_at - LOOKBACK_SECONDS]
    if newer:
        known = True
        if newer[-1]["flipped"]:  # On its side or upside down: a heavy crash, always.
            return "flipped", True
        before = older[-1]["levels"] if older else [0] * 10
        if heavy_damage(new_damage(before, newer[-1]["levels"])):
            return "damage", True
        if newer[-1]["out"] >= OFF_TRACK_WHEELS:
            return "off_track", True
    window = [(at, v) for at, v in speeds if impact_at - LOOKBACK_SECONDS <= at <= impact_at + 1]
    loss = biggest_speed_loss(window)
    if loss is not None:
        known = True
        if loss >= min_speed_loss:
            return "speed_loss", True
    return None, known


class AutoRestarter:
    """Watches the first lap of each race start. A trigger starts the countdown and the
    restart. store, send, and upload come from the event listener and the main loop."""

    def __init__(self, settings: Settings, store, send, upload, sleep=None, drivers=None):
        self.settings = settings
        self.drivers = {} if drivers is None else drivers  # car ID -> the driver, from the events
        self.store = store  # store(kind, data, now)
        self.send = send  # send(packet) -> bool
        self.upload = upload  # upload() -> bool
        self.sleep = sleep or (lambda seconds: STOP.wait(seconds))
        self.red_flag = None  # Shows the Real Penalty red flag, with its interface on.
        self.clock = time.time  # The tests change it.
        self.lock = threading.Lock()
        self.race_start: float | None = None
        self.first_lap_done = False
        self.busy = False  # A countdown runs, or this start already restarted.
        self.session = 0  # Goes up at each new session. An old countdown then stops.
        self.thread: threading.Thread | None = None
        # The car positions of this session. The cars wait before the start line, with a spline
        # position near 1. A car has crossed the line when its position falls to near 0.
        self.last_spline: dict[int, float] = {}
        self.crossed: set[int] = set()
        self.positions_seen = False
        self.lap_far_enough = False  # A car did restart_window_percent of lap 1: no more restarts.
        # The evidence for a hit, for each car: its speed (from the positions) and its damage
        # reports (from the script of the driver). Both with the time of arrival.
        self.speeds: dict[int, list[tuple[float, float]]] = {}
        self.reports: dict[int, list[tuple[float, dict]]] = {}
        self.pending: dict | None = None  # The collision that waits for its evidence.

    def window_open(self, now: float, before_lights: bool = False) -> bool:
        start = self.race_start
        if start is None or self.first_lap_done or self.busy or self.lap_far_enough:
            return False
        if now < start and not before_lights:
            return False
        # With positions, the lap decides. Without them, the time does.
        return self.positions_seen or now <= start + self.settings.restart_window_seconds

    def on_chat(self, car_id: int, message: str, now: float) -> None:
        """A damage report of the script of a driver. Any other chat message is ignored."""
        report = parse_damage(message)
        if report is None:
            return
        log.info(
            "Damage report of car %s: %s, %s wheels outside, raw %s",
            car_id,
            "".join(str(level) for level in report["levels"]),
            report["out"],
            report["raw"],
        )
        with self.lock:
            reports = self.reports.setdefault(car_id, [])
            reports.append((now, report))
            del reports[:-REPORT_KEEP]
        if report["flipped"]:
            # A car on its side or upside down is a heavy crash, also with no collision event: a
            # roll after a bump or a cliff. A collision that is judged already counts it.
            driver = self.drivers.get(car_id) or {}
            flip = {"cause": "flip", "car_id": car_id}
            self.trigger(
                {**flip, "guid": driver.get("guid", ""), "name": driver.get("name", "")}, now
            )

    def on_position(
        self, car_id: int, spline: float, now: float, speed_kmh: float | None = None
    ) -> None:
        with self.lock:
            if speed_kmh is not None:
                samples = self.speeds.setdefault(car_id, [])
                samples.append((now, speed_kmh))
                while samples and samples[0][0] < now - SPEED_KEEP_SECONDS:
                    samples.pop(0)
            last = self.last_spline.get(car_id)
            self.last_spline[car_id] = spline
            if self.race_start is None:
                return
            self.positions_seen = True
            if car_id not in self.crossed:
                if last is not None and last > LAP_START_SIDE > spline:
                    self.crossed.add(car_id)
                return
            if now >= self.race_start and spline >= self.settings.restart_window_percent / 100:
                self.lap_far_enough = True

    def on_event(self, event: dict, now: float) -> None:
        kind, data = event["kind"], event.get("data", {})
        if kind == "session_started":
            with self.lock:
                self.session += 1
                self.busy = False
                self.first_lap_done = False
                self.last_spline.clear()
                self.crossed.clear()
                self.positions_seen = False
                self.lap_far_enough = False
                self.pending = None
                self.race_start = None
                if data.get("type") == RACE:
                    if data.get("elapsed_ms") is not None:
                        self.race_start = now - data["elapsed_ms"] / 1000
                    else:
                        self.race_start = now + data.get("wait_seconds", 0)
            return
        if kind == "session_ended":
            with self.lock:
                self.session += 1  # A countdown of the session that ended stops here.
                self.race_start = None
            return
        if kind == "lap_completed":
            with self.lock:
                if self.race_start is not None and now >= self.race_start:
                    self.first_lap_done = True  # The first car completed lap 1.
            return
        if kind in ("connected", "disconnected"):
            with self.lock:  # A new driver in this car has no history.
                self.reports.pop(data.get("car_id"), None)
                self.speeds.pop(data.get("car_id"), None)
            return
        if kind in ("collision_car", "collision_env"):
            trigger = {
                "cause": kind,
                "car_id": data.get("car_id"),
                "guid": data.get("guid", ""),
                "name": data.get("name", ""),
                "speed_kmh": data.get("speed_kmh"),
            }
            if kind == "collision_car" and data.get("other"):
                other = data["other"]
                trigger["other"] = {
                    "car_id": other.get("car_id"),
                    "guid": other.get("guid", ""),
                    "name": other.get("name", ""),
                }
            self.trigger(trigger, now, assess=True)

    def on_penalty_line(self, line: str, now: float) -> bool:
        return self._on_penalty(penalty_trigger(line), now)

    def on_real_penalty_event(self, event: dict, now: float) -> bool:
        return self._on_penalty(event_trigger(event), now)

    def _on_penalty(self, trigger: dict | None, now: float) -> bool:
        if trigger is None:
            return False
        driver = self.drivers.get(trigger["car_id"])
        if driver:  # The server knows the driver of the car. The log text is only a name.
            trigger.update(guid=driver.get("guid", ""), name=driver.get("name", ""))
        return self.trigger(trigger, now)

    @staticmethod
    def _join(target: dict, source: dict, now: float) -> None:
        """Add the cars of a collision to an incident. The first hit of a car is its time."""
        other = source.get("other") or {}
        for car_id in (source.get("car_id"), other.get("car_id")):
            if car_id is not None:
                target["cars"].setdefault(car_id, {"at": now})
        target["reported_kmh"] = max(target.get("reported_kmh", 0), source.get("speed_kmh") or 0)

    def trigger(self, trigger: dict, now: float, assess: bool = False) -> bool:
        """Start the wait and the countdown, when automatic restarts are on and the first lap
        runs. assess: a collision. After the wait, the hit is judged, and a light hit stops here."""
        with self.lock:
            if not AUTO_RESTART.is_set():
                return False
            if assess and self.pending is not None:
                self._join(self.pending, trigger, now)  # One incident: the same wait.
                return True
            before_lights = trigger["cause"] == "false_start"
            if not self.window_open(now, before_lights):
                return False
            self.busy = True
            session = self.session
            wait = (
                self.settings.restart_crash_delay_seconds if trigger["cause"] in WAIT_CAUSES else 0
            )
            trigger = {
                **trigger,
                "at": now,
                "seconds_after_start": max(0.0, round(now - self.race_start, 1)),
                "wait_seconds": wait,
                "countdown_seconds": self.settings.restart_countdown_seconds,
                "assess": assess,
            }
            if assess:
                trigger["cars"] = {}
                self._join(trigger, trigger, now)
                self.pending = trigger
        self.thread = threading.Thread(
            target=self.countdown, args=(trigger, session), daemon=True, name="restart"
        )
        self.thread.start()
        return True

    @staticmethod
    def _public(trigger: dict) -> dict:
        """The trigger as an event for the app: without the working fields."""
        data = {k: v for k, v in trigger.items() if k not in ("assess", "cars", "at")}
        if "cars" in trigger:
            data["cars"] = sorted(trigger["cars"])
        return data

    def assess(self, trigger: dict) -> dict | None:
        """Judge the hit, for each car in it. The reasons, or None for a light hit."""
        with self.lock:
            cars = {car_id: dict(info) for car_id, info in trigger["cars"].items()}
            reports = {car_id: list(self.reports.get(car_id, ())) for car_id in cars}
            speeds = {car_id: list(self.speeds.get(car_id, ())) for car_id in cars}
            reported = trigger.get("reported_kmh", 0)
        reasons: dict[str, str] = {}
        known = False
        for car_id, info in cars.items():
            reason, has_data = judge_car(
                info["at"],
                reports[car_id],
                speeds[car_id],
                self.settings.restart_min_speed_loss_kmh,
            )
            known = known or has_data
            if reason:
                reasons[str(car_id)] = reason
        if reasons:
            return {"reason": next(iter(reasons.values())), "cars": reasons}
        if not known and reported >= self.settings.restart_min_impact_kmh:
            return {"reason": "impact_speed", "cars": {}}  # No script and no positions.
        return None

    def _dismiss(self, trigger: dict, session: int) -> None:
        with self.lock:
            if self.session == session:
                self.busy = False  # A light hit: the window stays open for the next incident.
        log.info("The hit was light, no red flag: %s", cause_text(trigger))
        self.store("auto_restart_dismissed", self._public(trigger), self.clock())

    def cancelled(self, session: int, deadline: float) -> bool:
        """Off, stopped, another session, or later than planned (for example the PC slept)."""
        return (
            not AUTO_RESTART.is_set()
            or STOP.is_set()
            or self.session != session
            or self.clock() > deadline
        )

    def countdown(self, trigger: dict, session: int) -> None:
        # The restart comes at the end of the wait and the countdown, and never much later.
        deadline = (
            self.clock()
            + trigger["wait_seconds"]
            + trigger["countdown_seconds"]
            + RESTART_UPLOAD_WAIT
            + RESTART_LATE_SECONDS
        )
        for _ in range(trigger["wait_seconds"]):  # After a crash: no red flag yet.
            if self.cancelled(session, deadline):
                return self._cancel(trigger, session, flagged=False)
            self.sleep(1)
        if self.cancelled(session, deadline):
            return self._cancel(trigger, session, flagged=False)
        if trigger["assess"]:
            verdict = self.assess(trigger)
            with self.lock:
                if self.pending is trigger:
                    self.pending = None
            if verdict is None:
                return self._dismiss(trigger, session)
            trigger["assessment"] = verdict
        # On disk first: the restart is never lost. The event has the time of the incident.
        self.store("auto_restart", self._public(trigger), trigger["at"])
        log.warning(
            "Automatic restart: red flag now, restart %s s later: %s (%s)",
            trigger["countdown_seconds"],
            cause_text(trigger),
            trigger.get("assessment", {}).get("reason", trigger["cause"]),
        )
        uploader = threading.Thread(target=self._upload, daemon=True, name="restart-upload")
        uploader.start()
        if self.red_flag is not None:  # In its own thread: the countdown does not wait for it.
            threading.Thread(target=self.red_flag, daemon=True, name="red-flag").start()
        text = cause_text(trigger)
        for left in range(trigger["countdown_seconds"], 0, -1):
            if self.cancelled(session, deadline):
                return self._cancel(trigger, session)
            if left in CHAT_AT or left == trigger["countdown_seconds"]:
                self.send(chat_packet(f"{RED_FLAG}: reinicio en {left} s. {text}"))
            self.sleep(1)
        if self.cancelled(session, deadline):
            return self._cancel(trigger, session)
        uploader.join(RESTART_UPLOAD_WAIT)  # The app gets the cause first, when it answers.
        if self.cancelled(session, deadline):  # The upload wait counts too.
            return self._cancel(trigger, session)
        sent = self.send(struct.pack("<B", RESTART_SESSION))
        kind = "auto_restart_sent" if sent else "auto_restart_failed"
        self.store(kind, self._public(trigger), time.time())
        if sent:
            log.warning("Sent the restart to the AC server")
        else:
            log.error("The automatic restart failed: no server_udp_port, or no UDP link")

    def _cancel(self, trigger: dict, session: int, flagged: bool = True) -> None:
        if self.session == session:  # A new session already ends the red flag by itself.
            if flagged:  # Before the red flag, the drivers saw nothing to cancel.
                self.send(chat_packet(f"{RED_FLAG}: reinicio cancelado"))
            with self.lock:
                self.busy = False  # The window can still give a restart for this start.
                if self.pending is trigger:
                    self.pending = None
        self.store("auto_restart_cancelled", self._public(trigger), time.time())
        log.warning("Automatic restart cancelled")

    def _upload(self) -> None:
        try:
            if not self.upload():
                log.warning("The app did not get the restart. It goes later from the spool.")
        except Exception:  # The restart does not wait for an upload error.
            log.exception("Upload of the restart failed")


def log_line_age(line: str, now: float) -> float | None:
    """Seconds from the time stamp of a Real Penalty log line to now, or None without a stamp.
    Real Penalty writes the local time of the server, and the collector runs on the same PC."""
    try:
        stamp = datetime.fromisoformat(line.partition(": ")[0])
    except ValueError:
        return None
    return (datetime.fromtimestamp(now) - stamp).total_seconds()


class PenaltyLogWatcher(threading.Thread):
    """Reads the new lines of the newest Real Penalty race log, every second, for the cut
    penalties and the false starts of the first lap.

    An old line must never restart a race. So each log is read one time, from its first line,
    and never again. Real Penalty can write the end of the old log after it made the new one,
    and then the old log is the newest again. And a line counts only when its time stamp is
    close to now."""

    def __init__(self, folder: Path, restarter: AutoRestarter):
        super().__init__(daemon=True, name="rp-log")
        self.folder = folder
        self.restarter = restarter
        self.offsets: dict[Path, int] = {}  # The part of each log that was read already.
        self.rests: dict[Path, bytes] = {}

    def logs(self) -> list[Path]:
        try:
            return [p for p in self.folder.glob("race*.log") if p.is_file()]
        except OSError:
            return []

    def newest(self) -> Path | None:
        try:
            return max(self.logs(), key=lambda p: p.stat().st_mtime, default=None)
        except OSError:
            return None

    def poll(self, now: float, first: bool = False) -> None:
        if first:  # At the first look, every log is old: only new lines count.
            for old in self.logs():
                try:
                    self.offsets.setdefault(old, old.stat().st_size)
                except OSError:
                    continue
        path = self.newest()
        if path is None:
            return
        offset = self.offsets.setdefault(path, 0)  # A log that is new: from its first line.
        try:
            with path.open("rb") as handle:
                handle.seek(offset)
                chunk = handle.read()
        except OSError:
            return
        self.offsets[path] = offset + len(chunk)
        lines = (self.rests.get(path, b"") + chunk).split(b"\n")
        self.rests[path] = lines.pop()  # A line without its end comes again at the next poll.
        for raw in lines:
            text = raw.decode("utf-8", errors="replace")
            age = log_line_age(text, now)
            if age is None or abs(age) > LOG_MAX_AGE_SECONDS:
                if penalty_trigger(text) is not None:
                    log.warning("Ignored an old line of the Real Penalty log (%s s old)", age)
                continue
            self.restarter.on_penalty_line(text, now)

    def run(self) -> None:
        self.poll(time.time(), first=True)
        while not STOP.wait(1.0):
            try:
                self.poll(time.time())
            except Exception:
                log.exception("Real Penalty log error")


# Main loop


def run(settings: Settings) -> None:
    settings.spool_dir.mkdir(parents=True, exist_ok=True)
    state = State(settings.spool_dir / "state.sqlite3")
    if not settings.since:
        # The first start only sends files from today on. Old races stay out.
        settings.since = state.meta("since") or datetime.now().strftime("%Y-%m-%d")
        state.set_meta("since", settings.since)
    app = App(settings)
    if settings.auto_restart:
        AUTO_RESTART.set()
    else:
        AUTO_RESTART.clear()
    if settings.udp_port:
        listener = EventListener(settings, state, uuid.uuid4().hex)
        listener.restarter = AutoRestarter(
            settings,
            store=listener.store,
            send=listener.send_to_server,
            upload=lambda: upload_pending(app, state),
            drivers=listener.drivers,
        )
        link = None
        if settings.realpenalty_exe:
            link = RealPenaltyLink.from_exe(
                settings.realpenalty_exe,
                listener.drivers,
                listener.on_real_penalty_event,
            )
        if link is not None:
            listener.real_penalty = link
            listener.restarter.red_flag = lambda: link.command("redflag", attempts=2, wait=2.0)
            link.start()
        listener.start()
        if settings.penalty_dir:
            PenaltyLogWatcher(settings.penalty_dir, listener.restarter).start()
        if settings.auto_restart and not settings.server_udp_port:
            log.warning("Automatic restarts need server_udp_port in collector.ini")
    wait = settings.poll_seconds
    next_ping = next_update = 0.0
    reported: dict[int, str] = {}
    exe = program_path()
    remove_old_program(exe)
    lifetime = Lifetime(settings, time.time())
    while True:
        try:
            spool_files(settings, state, time.time())
            ok = upload_pending(app, state)
            handle_command(app, settings, reported)
            if time.time() >= next_ping:
                app.ping()
                send_status(app, settings, state)
                next_ping = time.time() + PING_SECONDS
        except Exception:  # The loop must keep running. The log has the details.
            log.exception("Collector loop error")
            ok = False
        if exe and time.time() >= next_update:
            next_update = time.time() + UPDATE_SECONDS
            try:
                if check_update(app, exe):
                    restart(exe)
            except Exception:  # A failed update keeps the old program. It tries the next day.
                log.exception("Update error")
        idle = ok and not state.unsent_files() and not state.unsent_events(1)
        server_up = ac_server_up(settings)
        if lifetime.done(server_up, idle, time.time()):
            log.info("The AC server stopped and everything is sent. The collector stops.")
            return
        if not ok:
            set_status("sin conexión con la app, reintenta solo")
        elif server_up:
            set_status("servidor en marcha, mandando datos")
        else:
            set_status("esperando el servidor")
        # After a failure, wait longer each time, up to 10 minutes. "Salir" ends the wait.
        wait = settings.poll_seconds if ok else min(wait * 2, 600)
        if STOP.wait(wait):
            return


class LastError(logging.Handler):
    """Keeps the last warning or error, for the health page of the app."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.text = ""
        self.at: datetime | None = None

    def emit(self, record: logging.LogRecord) -> None:
        self.text = record.getMessage().splitlines()[0][:200]
        self.at = datetime.fromtimestamp(record.created, UTC)


LAST_ERROR = LastError()


def status_body(settings: Settings, state: State) -> dict:
    body: dict = {
        "queued_files": len(state.unsent_files()),
        "last_error": LAST_ERROR.text,
        "last_error_at": LAST_ERROR.at.isoformat() if LAST_ERROR.at else None,
    }
    if settings.preset_dir is not None:
        body["presets"] = preset_list(settings)
        body["current"] = settings.preset_dir.name
    return body


def send_status(app: App, settings: Settings, state: State) -> None:
    app.send_status(status_body(settings, state))


def setup_logging(folder: Path) -> None:
    """The log goes to collector.log next to collector.ini (1 MB, with 3 older files), and to
    the console when there is one."""
    handlers: list[logging.Handler] = [
        logging.handlers.RotatingFileHandler(
            folder / "collector.log", maxBytes=1024 * 1024, backupCount=3, encoding="utf-8"
        )
    ]
    handlers.append(LAST_ERROR)
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--config", type=Path, default=Path("collector.ini"))
    parser.add_argument("--check", action="store_true", help="Check the key and stop.")
    parser.add_argument("--install", action="store_true", help="Make the desktop shortcut.")
    parser.add_argument("--uninstall", action="store_true", help="Remove the desktop shortcut.")
    parser.add_argument("--setup", action="store_true", help="Show the setup window.")
    args = parser.parse_args()
    config = args.config.resolve()
    # A shortcut can start in another folder. Relative folders, such as the spool folder, are next
    # to collector.ini.
    os.chdir(config.parent)
    setup_logging(config.parent)
    if args.uninstall:
        raise SystemExit(uninstall())
    if args.install:
        raise SystemExit(install(config))
    if args.setup:
        # Only the window. A running collector starts again by itself after "Guardar".
        raise SystemExit(0 if setup_window(config) else 1)
    # The Windows program shows the setup window when the folders are missing.
    if getattr(sys, "frozen", False) and needs_setup(config) and not setup_window(config):
        raise SystemExit(1)
    settings = load_settings(config)
    if settings is None:
        raise SystemExit(1)
    if args.check:
        request = urllib.request.Request(
            settings.app_url + "/api/collector/ping",
            headers={"Authorization": f"Bearer {settings.key}"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            say(str(json.loads(response.read())))
        return
    # The shortcut "Iniciar Paddock" also starts Real Penalty, also when a collector already runs.
    # The collector that runs already has the web filter.
    if not one_instance():
        start_real_penalty(settings)
        say("El colector ya está corriendo. Su ícono está al lado del reloj de Windows.")
        return
    log.info("Paddock collector %s", VERSION)
    web_filter = start_web_filter(settings, config.parent / FILTER_PAGES)
    start_real_penalty(settings)  # After the filter: Real Penalty reads its settings at start.
    if os.name == "nt":
        Tray(config).start()
    try:
        run(settings)
    finally:
        STOP.set()  # The icon goes away.
        if web_filter is not None:
            web_filter.stop()
        release_instance()
    if AGAIN.is_set():
        time.sleep(1.5)  # The icon thread removes the old icon.
        start_again()


if __name__ == "__main__":
    main()
