"""
Discord Quest Completer - system tray app.

Sits in the Windows notification area, checks for new quests every hour (configurable)
and completes them automatically. Registers itself to start with Windows.

Usage:
  pythonw quest_tray.py              run the tray app (no console window)
  python  quest_tray.py --install    enable start-with-Windows and exit
  python  quest_tray.py --uninstall  disable start-with-Windows and exit

Requires: pip install -r requirements.txt   (pystray, Pillow)
"""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
import os
import queue
import sys
import threading
import time
import webbrowser
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pystray
from PIL import Image, ImageDraw

from quest_core import (APP_DIR, APIError, DiscordClient, Quest, StopRequested,
                        actionable_quests, complete_quest, format_duration,
                        load_token, looks_like_token, save_token)

APP_NAME = "DiscordQuestCompleter"
DISPLAY_NAME = "Discord Quest Completer"
SETTINGS_FILE = APP_DIR / "tray_settings.json"
LOG_FILE = APP_DIR / "quest_tray.log"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
QUESTS_URL = "https://discord.com/quest-home"

DEFAULT_SETTINGS = {
    "poll_minutes": 60,      # how often to look for new quests
    "retry_minutes": 2,      # retry delay after a failed check (e.g. no network at boot)
    "autostart": True,       # start with Windows
    "paused": False,
    "notify": True,          # Windows toast notifications
    "max_failures": 3,       # give up on a quest after this many failed runs
}

log = logging.getLogger("quests")


# --------------------------------------------------------------------------- settings

def load_settings() -> dict:
    settings = dict(DEFAULT_SETTINGS)
    try:
        settings.update(json.loads(SETTINGS_FILE.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    return settings


def save_settings(settings: dict) -> None:
    try:
        SETTINGS_FILE.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    except OSError as e:
        log.warning("Could not save settings: %s", e)


# --------------------------------------------------------------------------- autostart

def autostart_command() -> str:
    if getattr(sys, "frozen", False):  # PyInstaller build
        return f'"{sys.executable}"'
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    if pythonw.exists():
        exe = pythonw
    return f'"{exe}" "{Path(__file__).resolve()}"'


def set_autostart(enabled: bool) -> None:
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, autostart_command())
        else:
            try:
                winreg.DeleteValue(key, APP_NAME)
            except FileNotFoundError:
                pass


def autostart_enabled() -> bool:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, APP_NAME)
            return bool(value)
    except FileNotFoundError:
        return False


# --------------------------------------------------------------------------- misc helpers

def single_instance_lock():
    """Return a mutex handle, or None if another instance is already running."""
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, f"Local\\{APP_NAME}")
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        return None
    return handle


def setup_logging() -> None:
    handler = RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    if sys.stdout is not None:
        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
        root.addHandler(console)

    def excepthook(args):
        log.error("Unhandled error in %s", args.thread.name if args.thread else "thread",
                  exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
    threading.excepthook = excepthook


COLORS = {
    "idle": (88, 101, 242),     # blurple
    "active": (59, 165, 93),    # green
    "paused": (128, 132, 142),  # grey
    "error": (237, 66, 69),     # red
}


def make_icon(state: str) -> Image.Image:
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((2, 2, size - 3, size - 3), radius=14, fill=COLORS[state] + (255,))
    # Stylised "Q": ring plus tail
    d.ellipse((15, 13, 49, 47), outline="white", width=7)
    d.line((36, 36, 50, 52), fill="white", width=8)
    return img


def ask_token_dialog(initial: str = "") -> str | None:
    """Small Tk prompt for the token; prefilled from the clipboard if it holds one."""
    import tkinter as tk
    from tkinter import simpledialog
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        clip = root.clipboard_get()
    except tk.TclError:
        clip = ""
    if not initial and looks_like_token(clip):
        initial = clip.strip()
    try:
        value = simpledialog.askstring(
            DISPLAY_NAME,
            "Paste your Discord token\n(use the Chrome extension's Copy Token button):",
            initialvalue=initial, show="•", parent=root)
    finally:
        root.destroy()
    return value.strip().strip('"') if value else None


# --------------------------------------------------------------------------- tray app

class TrayApp:
    def __init__(self, settings: dict):
        self.settings = settings
        self.lock = threading.RLock()
        self.quit_event = threading.Event()   # app shutting down
        self.halt = threading.Event()         # stop running quests (pause / quit / token change)
        self.wake = threading.Event()         # trigger an immediate check

        self.client: DiscordClient | None = None
        token = load_token()
        if token:
            self.client = DiscordClient(token)

        self.queues = {"video": queue.Queue(), "play": queue.Queue()}
        self.inflight: set[str] = set()
        self.failures: dict[str, int] = {}
        self.active: dict[str, dict] = {}
        self.completed: list[tuple[str, str]] = []   # (time, name)
        self.unsupported = 0
        self.last_check: datetime | None = None
        self.next_check: float | None = None
        self.error: str | None = None if token else "No Discord token set"
        self._last_ui = 0.0
        self._token_dialog_lock = threading.Lock()

        if settings["paused"]:
            self.halt.set()

        self.icon = pystray.Icon(APP_NAME, make_icon(self._state()), DISPLAY_NAME,
                                 menu=pystray.Menu(self._menu_items))

    # ---------------------------------------------------------------- state / UI

    def _state(self) -> str:
        if self.error:
            return "error"
        if self.settings["paused"]:
            return "paused"
        return "active" if self.active else "idle"

    def _status_line(self) -> str:
        if self.error:
            return f"⚠ {self.error}"
        if self.settings["paused"]:
            return "Paused"
        if self.active:
            return f"Running {len(self.active)} quest(s)"
        if self.next_check:
            when = datetime.fromtimestamp(self.next_check).strftime("%H:%M")
            return f"Idle · next check {when}"
        return "Starting…"

    def _active_lines(self) -> list[str]:
        lines = []
        for info in list(self.active.values()):
            pct = min(100, info["current"] / info["target"] * 100) if info["target"] else 100
            left = format_duration(info["target"] - info["current"])
            lines.append(f"{info['name'][:40]} · {pct:.0f}% ({left} left)")
        return lines

    def _tooltip(self) -> str:
        parts = [DISPLAY_NAME, self._status_line()] + self._active_lines()
        return "\n".join(parts)[:127]

    def refresh_ui(self, force: bool = True) -> None:
        now = time.monotonic()
        if not force and now - self._last_ui < 3:
            return
        self._last_ui = now
        try:
            self.icon.icon = make_icon(self._state())
            self.icon.title = self._tooltip()
            self.icon.update_menu()
        except Exception as e:  # icon not ready yet / shutting down
            log.debug("UI refresh failed: %s", e)

    def notify(self, message: str, title: str = DISPLAY_NAME) -> None:
        log.info("%s: %s", title, message)
        if not self.settings.get("notify", True):
            return
        try:
            self.icon.notify(message[:255], title[:63])
        except Exception as e:
            log.debug("notify failed: %s", e)

    def _menu_items(self):
        item = pystray.MenuItem
        yield item(self._status_line(), None, enabled=False)
        for line in self._active_lines():
            yield item(f"▶ {line}", None, enabled=False)
        pending = sum(q.qsize() for q in self.queues.values())
        if pending:
            yield item(f"{pending} quest(s) queued", None, enabled=False)
        if self.last_check:
            yield item(f"Last check {self.last_check.astimezone().strftime('%H:%M')}"
                       + (f" · {self.unsupported} unsupported" if self.unsupported else ""),
                       None, enabled=False)
        if self.completed:
            yield item(f"Completed ({len(self.completed)})", pystray.Menu(
                *[item(f"{t}  {n[:45]}", None, enabled=False) for t, n in self.completed[-10:]]))
        yield pystray.Menu.SEPARATOR
        yield item("Check for quests now", self.on_check_now, default=True)
        yield item("Open Discord Quests (claim rewards)", lambda: webbrowser.open(QUESTS_URL))
        yield item("Pause", self.on_toggle_pause, checked=lambda _: self.settings["paused"])
        yield item("Start with Windows", self.on_toggle_autostart,
                   checked=lambda _: self.settings["autostart"])
        yield item("Notifications", self.on_toggle_notify,
                   checked=lambda _: self.settings.get("notify", True))
        yield item("Set Discord token…", self.on_set_token)
        yield item("Open log", lambda: os.startfile(LOG_FILE))
        yield pystray.Menu.SEPARATOR
        yield item("Quit", self.on_quit)

    # ---------------------------------------------------------------- menu actions

    def on_check_now(self, *_):
        self.wake.set()

    def on_toggle_pause(self, *_):
        paused = not self.settings["paused"]
        self.settings["paused"] = paused
        save_settings(self.settings)
        if paused:
            self.halt.set()
            log.info("Paused")
        else:
            self.halt.clear()
            log.info("Resumed")
            self.wake.set()
        self.refresh_ui()

    def on_toggle_autostart(self, *_):
        enabled = not self.settings["autostart"]
        try:
            set_autostart(enabled)
        except OSError as e:
            self.notify(f"Couldn't change startup setting: {e}")
            return
        self.settings["autostart"] = enabled
        save_settings(self.settings)
        self.refresh_ui()

    def on_toggle_notify(self, *_):
        self.settings["notify"] = not self.settings.get("notify", True)
        save_settings(self.settings)
        self.refresh_ui()

    def on_set_token(self, *_):
        threading.Thread(target=self.prompt_token, name="token-dialog", daemon=True).start()

    def on_quit(self, *_):
        log.info("Quitting")
        self.quit_event.set()
        self.halt.set()
        self.wake.set()
        self.icon.stop()

    def prompt_token(self) -> None:
        if not self._token_dialog_lock.acquire(blocking=False):
            return
        try:
            token = ask_token_dialog()
        except Exception as e:
            log.error("Token dialog failed: %s", e)
            token = None
        finally:
            self._token_dialog_lock.release()
        if not token:
            return
        save_token(token)
        with self.lock:
            self.client = DiscordClient(token, self.client.profile if self.client else None)
            self.error = None
            self.failures.clear()
        log.info("Token updated")
        self.wake.set()
        self.refresh_ui()

    # ---------------------------------------------------------------- polling

    def scheduler_loop(self) -> None:
        if self.client is None:
            self.prompt_token()
        while not self.quit_event.is_set():
            ok = True
            if not self.settings["paused"] and self.client and not self.error:
                ok = self.check()
            minutes = self.settings["poll_minutes"] if ok else self.settings["retry_minutes"]
            self.next_check = time.time() + minutes * 60
            self.refresh_ui()
            self.wake.wait(minutes * 60)
            self.wake.clear()

    def check(self) -> bool:
        client = self.client
        log.info("Checking for quests…")
        try:
            client.profile.refresh()
            payload = client.get_quests_payload()
        except APIError as e:
            if e.is_auth:
                self.token_rejected()
            else:
                log.warning("Quest check failed: %s", e)
            return False

        quests = [Quest(q) for q in payload.get("quests", [])]
        self.last_check = datetime.now(timezone.utc)
        self.unsupported = sum(1 for q in quests if q.task_type is None
                               and not q.completed and not q.expired)

        blocked_until = payload.get("quest_enrollment_blocked_until")
        suspended = payload.get("quest_access_suspended_until")
        if suspended:
            self.notify(f"Quest access suspended until {suspended}")
            return True

        new = []
        for q in actionable_quests(quests):
            with self.lock:
                if q.id in self.inflight:
                    continue
                if self.failures.get(q.id, 0) >= self.settings["max_failures"]:
                    continue
                if blocked_until and not q.enrolled_at:
                    continue
                self.inflight.add(q.id)
            self.queues["video" if q.is_video else "play"].put(q)
            new.append(q)

        log.info("%d quest(s) total, %d newly queued, %d in progress",
                 len(quests), len(new), len(self.inflight) - len(new))
        if new:
            names = ", ".join(q.name for q in new[:4]) + ("…" if len(new) > 4 else "")
            self.notify(f"Starting {len(new)} quest(s): {names}")
        return True

    def token_rejected(self) -> None:
        with self.lock:
            if self.error:
                return
            self.error = "Discord token rejected - set a new one"
        self.halt.set()
        self.notify("Your Discord token was rejected. Right-click the tray icon → Set Discord token.")
        self.refresh_ui()
        self.prompt_token()
        if not self.settings["paused"]:
            self.halt.clear()

    # ---------------------------------------------------------------- workers

    def worker_loop(self, kind: str) -> None:
        q = self.queues[kind]
        while not self.quit_event.is_set():
            try:
                quest: Quest = q.get(timeout=1)
            except queue.Empty:
                continue
            try:
                if self.halt.is_set() or self.error:
                    continue  # dropped; the next check re-queues it
                self.run_quest(quest)
            finally:
                with self.lock:
                    self.inflight.discard(quest.id)
                    self.active.pop(quest.id, None)
                self.refresh_ui()

    def _on_progress(self, quest: Quest, current: float, target: int, message: str) -> None:
        self.active[quest.id] = {"name": quest.name, "current": current,
                                 "target": target, "message": message}
        self.refresh_ui(force=False)

    def run_quest(self, quest: Quest) -> None:
        log.info("Starting %s (%s)", quest.name, quest.task_type)
        self._on_progress(quest, quest.progress, quest.target, "starting")
        try:
            complete_quest(self.client, quest, self._on_progress, stop=self.halt)
        except StopRequested:
            log.info("Stopped %s", quest.name)
            return
        except APIError as e:
            if e.is_auth:
                self.token_rejected()
                return
            self._failed(quest, str(e))
            return
        except Exception as e:
            log.exception("Unexpected error on %s", quest.name)
            self._failed(quest, repr(e))
            return
        self.completed.append((datetime.now().strftime("%H:%M"), quest.name))
        self.notify(f"{quest.name} complete - claim your reward in Discord.", "Quest complete")

    def _failed(self, quest: Quest, reason: str) -> None:
        with self.lock:
            count = self.failures.get(quest.id, 0) + 1
            self.failures[quest.id] = count
        log.warning("Quest %s failed (%d/%d): %s", quest.name, count,
                    self.settings["max_failures"], reason)
        if count >= self.settings["max_failures"]:
            self.notify(f"Giving up on {quest.name}: {reason[:120]}")

    # ---------------------------------------------------------------- run

    def run(self) -> None:
        def setup(icon):
            icon.visible = True
            threading.Thread(target=self.scheduler_loop, name="scheduler", daemon=True).start()
            for kind in self.queues:
                threading.Thread(target=self.worker_loop, args=(kind,),
                                 name=f"worker-{kind}", daemon=True).start()
            self.refresh_ui()
        self.icon.run(setup)


def main() -> None:
    parser = argparse.ArgumentParser(description=DISPLAY_NAME + " (tray)")
    parser.add_argument("--install", action="store_true", help="enable start with Windows and exit")
    parser.add_argument("--uninstall", action="store_true", help="disable start with Windows and exit")
    args = parser.parse_args()

    settings = load_settings()
    if args.install or args.uninstall:
        set_autostart(args.install)
        settings["autostart"] = bool(args.install)
        save_settings(settings)
        print("Start with Windows:", "enabled" if args.install else "disabled")
        print("Command:", autostart_command())
        return

    setup_logging()
    mutex = single_instance_lock()
    if mutex is None:
        log.info("Another instance is already running; exiting.")
        return

    # Keep the registry entry in sync (also fixes the path if the folder moved).
    try:
        if settings["autostart"]:
            set_autostart(True)
        elif autostart_enabled():
            set_autostart(False)
    except OSError as e:
        log.warning("Could not update startup entry: %s", e)
    save_settings(settings)

    log.info("%s started (poll every %s min)", DISPLAY_NAME, settings["poll_minutes"])
    TrayApp(settings).run()
    log.info("Exited")


if __name__ == "__main__":
    main()
