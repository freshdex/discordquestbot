"""
Core logic shared by the CLI (quest_completer.py) and the tray app (quest_tray.py).

- DiscordClient: HTTP client with desktop/browser header profiles, auto-refreshed
  build number, 429 handling.
- Quest: thin wrapper around the raw quest JSON from GET /quests/@me.
- complete_quest(): runs a quest to completion (video or play), reporting progress
  through a callback and honouring a stop event.

Standard library only.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import platform
import random
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

log = logging.getLogger("quests")

APP_DIR = Path(__file__).resolve().parent
TOKEN_FILE = APP_DIR / ".token"
CACHE_FILE = APP_DIR / ".client_cache.json"

API_BASE = "https://discord.com/api/v9"

# Fallbacks used when the live values can't be fetched. Refreshed automatically.
DEFAULT_BUILD_NUMBER = 679544
DEFAULT_CLIENT_VERSION = "1.0.9270"
ELECTRON_VERSION = "37.6.0"
ELECTRON_CHROME_VERSION = "138.0.7204.251"
BROWSER_CHROME_VERSION = "148.0.0.0"
CACHE_TTL = 12 * 3600

VIDEO_TASKS = ("WATCH_VIDEO", "WATCH_VIDEO_ON_MOBILE")
PLAY_TASKS = ("PLAY_ON_DESKTOP", "STREAM_ON_DESKTOP", "PLAY_ACTIVITY")
SUPPORTED_TASKS = VIDEO_TASKS + PLAY_TASKS  # order = preference

HEARTBEAT_INTERVAL = 20       # seconds between play heartbeats
STALL_SWITCH_AFTER = 120      # no progress for this long -> try the other heartbeat body
STALL_ABORT_AFTER = 360       # no progress for this long -> give up
VIDEO_SPEED = 7               # seconds of video credited per request
VIDEO_MAX_FUTURE = 10         # how far ahead of wall-clock (since enrol) we may report


# --------------------------------------------------------------------------- errors

class APIError(Exception):
    def __init__(self, status: int, body: str = "", endpoint: str = ""):
        self.status = status
        self.body = body
        self.endpoint = endpoint
        super().__init__(f"HTTP {status} on {endpoint}: {body[:200]}")

    @property
    def is_auth(self) -> bool:
        """401 outside the heartbeat endpoint means the token is invalid."""
        return self.status == 401 and "/heartbeat" not in self.endpoint


class StopRequested(Exception):
    pass


# --------------------------------------------------------------------------- token

def load_token() -> Optional[str]:
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    if token:
        return token
    if TOKEN_FILE.exists():
        token = TOKEN_FILE.read_text(encoding="utf-8").strip().strip('"')
        return token or None
    return None


def save_token(token: str) -> None:
    TOKEN_FILE.write_text(token.strip().strip('"'), encoding="utf-8")


def looks_like_token(text: str) -> bool:
    text = (text or "").strip().strip('"')
    return bool(re.fullmatch(r"[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{4,}\.[A-Za-z0-9_\-]{20,}", text)) \
        or bool(re.fullmatch(r"mfa\.[A-Za-z0-9_\-]{40,}", text))


# --------------------------------------------------------------------------- client profile

def _read_cache() -> dict:
    try:
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_cache(data: dict) -> None:
    try:
        CACHE_FILE.write_text(json.dumps(data, indent=1), encoding="utf-8")
    except OSError:
        pass


def _http_get_text(url: str, ua: str, timeout: int = 15) -> str:
    req = Request(url, headers={"User-Agent": ua, "Accept": "*/*"})
    with urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


class ClientProfile:
    """Builds request headers; keeps build number / desktop version current."""

    def __init__(self):
        self._lock = threading.Lock()
        self.build_number = DEFAULT_BUILD_NUMBER
        self.client_version = DEFAULT_CLIENT_VERSION
        self._loaded_at = 0.0
        cache = _read_cache()
        if cache.get("build_number"):
            self.build_number = int(cache["build_number"])
            self.client_version = cache.get("client_version") or self.client_version
            self._loaded_at = float(cache.get("fetched_at", 0))
        self._rebuild()

    @property
    def browser_ua(self) -> str:
        return ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                f"(KHTML, like Gecko) Chrome/{BROWSER_CHROME_VERSION} Safari/537.36")

    @property
    def electron_ua(self) -> str:
        return ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                f"(KHTML, like Gecko) discord/{self.client_version} Chrome/{ELECTRON_CHROME_VERSION} "
                f"Electron/{ELECTRON_VERSION} Safari/537.36")

    def _rebuild(self) -> None:
        os_version = platform.version() if platform.system() == "Windows" else "10.0.19045"

        def enc(d: dict) -> str:
            return base64.b64encode(json.dumps(d, separators=(",", ":")).encode()).decode()

        self.electron_props = enc({
            "os": "Windows",
            "browser": "Discord Client",
            "release_channel": "stable",
            "client_version": self.client_version,
            "os_version": os_version,
            "os_arch": "x64",
            "app_arch": "x64",
            "system_locale": "en-US",
            "has_client_mods": False,
            "browser_user_agent": self.electron_ua,
            "browser_version": ELECTRON_VERSION,
            "client_build_number": self.build_number,
            "client_event_source": None,
        })
        self.browser_props = enc({
            "os": "Windows",
            "browser": "Chrome",
            "device": "",
            "system_locale": "en-US",
            "has_client_mods": False,
            "browser_user_agent": self.browser_ua,
            "browser_version": BROWSER_CHROME_VERSION,
            "os_version": "10",
            "referrer": "",
            "referring_domain": "",
            "release_channel": "stable",
            "client_build_number": self.build_number,
            "client_event_source": None,
        })

    def refresh(self, force: bool = False) -> None:
        """Fetch the live web build number and desktop host version (cached)."""
        with self._lock:
            if not force and time.time() - self._loaded_at < CACHE_TTL:
                return
            build, version = self.build_number, self.client_version
            try:
                html = _http_get_text("https://discord.com/login", self.browser_ua)
                m = re.search(r'"BUILD_NUMBER"\s*:\s*"(\d+)"', html) or \
                    re.search(r'build_number["\']?\s*[:=]\s*["\']?(\d{5,})', html)
                if m:
                    build = int(m.group(1))
            except (URLError, OSError, ValueError) as e:
                log.debug("build number fetch failed: %s", e)
            try:
                manifest = json.loads(_http_get_text(
                    "https://updates.discord.com/distributions/app/manifests/latest"
                    "?channel=stable&platform=win&arch=x64", self.browser_ua))
                hv = manifest.get("full", {}).get("host_version")
                if isinstance(hv, list) and len(hv) == 3:
                    version = ".".join(str(x) for x in hv)
            except (URLError, OSError, ValueError) as e:
                log.debug("desktop version fetch failed: %s", e)

            changed = (build, version) != (self.build_number, self.client_version)
            self.build_number, self.client_version = build, version
            self._loaded_at = time.time()
            self._rebuild()
            _write_cache({"build_number": build, "client_version": version,
                          "fetched_at": self._loaded_at})
            if changed:
                log.info("Client profile updated: build %s, desktop %s", build, version)

    def headers(self, token: str, desktop: bool) -> dict:
        return {
            "Authorization": token,
            "Content-Type": "application/json",
            "Accept": "*/*",
            "User-Agent": self.electron_ua if desktop else self.browser_ua,
            "X-Super-Properties": self.electron_props if desktop else self.browser_props,
            "X-Discord-Locale": "en-US",
            "X-Discord-Timezone": os.environ.get("DISCORD_TIMEZONE", "Europe/London"),
            "Origin": "https://discord.com",
            "Referer": "https://discord.com/quest-home",
        }


# --------------------------------------------------------------------------- API client

class DiscordClient:
    def __init__(self, token: str, profile: Optional[ClientProfile] = None):
        self.token = token
        self.profile = profile or ClientProfile()

    def request(self, method: str, endpoint: str, body: Optional[dict] = None,
                desktop: bool = False, retries: int = 5) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        for attempt in range(retries + 1):
            req = Request(f"{API_BASE}{endpoint}", data=data, method=method,
                          headers=self.profile.headers(self.token, desktop))
            try:
                with urlopen(req, timeout=30) as resp:
                    raw = resp.read()
                    return json.loads(raw) if raw else {}
            except HTTPError as e:
                text = e.read().decode("utf-8", "replace")
                if e.code == 429 and attempt < retries:
                    try:
                        wait = float(json.loads(text).get("retry_after", 5))
                    except ValueError:
                        wait = float(e.headers.get("Retry-After", 5) or 5)
                    log.warning("Rate limited on %s, waiting %.1fs", endpoint, wait)
                    time.sleep(min(wait, 120) + 0.5)
                    continue
                if e.code >= 500 and attempt < 2:
                    time.sleep(3 * (attempt + 1))
                    continue
                raise APIError(e.code, text, endpoint) from None
            except (URLError, TimeoutError, ConnectionError, OSError) as e:
                if attempt < 2:
                    time.sleep(3 * (attempt + 1))
                    continue
                raise APIError(0, f"network error: {e}", endpoint) from None
        raise APIError(0, "retries exhausted", endpoint)

    # -- endpoints

    def get_quests_payload(self) -> dict:
        data = self.request("GET", "/quests/@me")
        if isinstance(data, list):
            return {"quests": data}
        return data if isinstance(data, dict) else {"quests": []}

    def get_quests(self) -> list["Quest"]:
        return [Quest(q) for q in self.get_quests_payload().get("quests", [])]

    def get_quest(self, quest_id: str) -> Optional["Quest"]:
        for q in self.get_quests():
            if q.id == quest_id:
                return q
        return None

    def enroll(self, quest_id: str) -> Optional[dict]:
        """Enroll; returns the user_status dict if the API gave one."""
        for body in ({"location": 11, "is_targeted": False, "metadata_raw": None}, {}):
            try:
                resp = self.request("POST", f"/quests/{quest_id}/enroll", body)
                return resp if isinstance(resp, dict) else None
            except APIError as e:
                if e.status == 400 and body:
                    continue  # retry with the minimal body
                if e.status in (400, 409):
                    return None  # already enrolled
                raise
        return None

    def video_progress(self, quest_id: str, timestamp: float) -> dict:
        return self.request("POST", f"/quests/{quest_id}/video-progress",
                            {"timestamp": round(timestamp, 3)})

    def heartbeat(self, quest_id: str, body: dict) -> dict:
        return self.request("POST", f"/quests/{quest_id}/heartbeat", body, desktop=True)


# --------------------------------------------------------------------------- quest model

def _parse_ts(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Quest:
    raw: dict

    @property
    def id(self) -> str:
        return str(self.raw.get("id"))

    @property
    def config(self) -> dict:
        return self.raw.get("config") or {}

    @property
    def status(self) -> dict:
        return self.raw.get("user_status") or self.raw.get("userStatus") or {}

    def _status_field(self, snake: str, camel: str):
        return self.status.get(snake) or self.status.get(camel)

    @property
    def name(self) -> str:
        msgs = self.config.get("messages") or {}
        return msgs.get("quest_name") or msgs.get("questName") or self.id

    @property
    def application(self) -> dict:
        return self.config.get("application") or {}

    @property
    def tasks(self) -> dict:
        tc = self.config.get("task_config_v2") or self.config.get("taskConfigV2") \
            or self.config.get("task_config") or self.config.get("taskConfig") or {}
        tasks = tc.get("tasks") or {}
        return tasks if isinstance(tasks, dict) else {}

    @property
    def task_type(self) -> Optional[str]:
        for t in SUPPORTED_TASKS:
            if t in self.tasks:
                return t
        return None

    @property
    def is_video(self) -> bool:
        return self.task_type in VIDEO_TASKS

    @property
    def target(self) -> int:
        t = self.tasks.get(self.task_type or "", {})
        return int(t.get("target") or 900)

    @property
    def app_id(self) -> str:
        task = self.tasks.get(self.task_type or "", {})
        apps = task.get("applications") or []
        if apps and isinstance(apps[0], dict) and apps[0].get("id"):
            return str(apps[0]["id"])
        return str(self.application.get("id") or self.id)

    @property
    def progress(self) -> float:
        return progress_value(self.status.get("progress"), self.task_type) or 0

    @property
    def enrolled_at(self) -> Optional[datetime]:
        return _parse_ts(self._status_field("enrolled_at", "enrolledAt"))

    @property
    def completed(self) -> bool:
        return bool(self._status_field("completed_at", "completedAt"))

    @property
    def claimed(self) -> bool:
        return bool(self._status_field("claimed_at", "claimedAt"))

    @property
    def expires_at(self) -> Optional[datetime]:
        return _parse_ts(self.config.get("expires_at") or self.config.get("expiresAt"))

    @property
    def starts_at(self) -> Optional[datetime]:
        return _parse_ts(self.config.get("starts_at") or self.config.get("startsAt"))

    @property
    def expired(self) -> bool:
        exp = self.expires_at
        return bool(exp and exp <= _now())

    @property
    def started(self) -> bool:
        st = self.starts_at
        return not st or st <= _now()

    @property
    def actionable(self) -> bool:
        return (self.task_type is not None and not self.completed
                and not self.expired and self.started)

    def describe(self) -> str:
        kinds = ",".join(self.tasks.keys()) or "?"
        state = ("claimed" if self.claimed else "completed" if self.completed
                 else "expired" if self.expired else "active")
        return f"{self.name} [{kinds}] {state}"


def progress_value(progress, task_type: Optional[str]) -> Optional[float]:
    if not isinstance(progress, dict) or not task_type:
        return None
    val = progress.get(task_type)
    if isinstance(val, dict):
        val = val.get("value")
    try:
        return float(val) if val is not None else None
    except (TypeError, ValueError):
        return None


def actionable_quests(quests: list[Quest]) -> list[Quest]:
    return [q for q in quests if q.actionable]


# --------------------------------------------------------------------------- runner

# callback(quest, current_seconds, target_seconds, message)
ProgressCallback = Callable[[Quest, float, int, str], None]


def _noop(*_a) -> None:
    pass


def _sleep(stop: Optional[threading.Event], seconds: float) -> None:
    if stop is None:
        time.sleep(seconds)
    elif stop.wait(seconds):
        raise StopRequested()


def format_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m"
    return f"{m}m {s}s" if m else f"{s}s"


def ensure_enrolled(client: DiscordClient, quest: Quest) -> Quest:
    """Enroll if needed and return a quest object with fresh user_status."""
    if quest.enrolled_at:
        return quest
    log.info("Enrolling in %s", quest.name)
    status = client.enroll(quest.id)
    if isinstance(status, dict) and (status.get("enrolled_at") or status.get("enrolledAt")):
        raw = dict(quest.raw)
        raw["user_status"] = status
        return Quest(raw)
    fresh = client.get_quest(quest.id)
    return fresh or quest


def complete_quest(client: DiscordClient, quest: Quest,
                   on_progress: ProgressCallback = _noop,
                   stop: Optional[threading.Event] = None) -> bool:
    """Run a quest to completion. Returns True when the server reports it complete.

    Raises StopRequested if `stop` is set, APIError on unrecoverable API errors.
    """
    if quest.task_type is None:
        raise ValueError(f"{quest.name}: no supported task ({', '.join(quest.tasks)})")
    if quest.completed:
        on_progress(quest, quest.target, quest.target, "already complete")
        return True

    quest = ensure_enrolled(client, quest)
    if quest.is_video:
        return _run_video(client, quest, on_progress, stop)
    return _run_play(client, quest, on_progress, stop)


def _run_video(client: DiscordClient, quest: Quest, on_progress: ProgressCallback,
               stop: Optional[threading.Event]) -> bool:
    target = quest.target
    done = quest.progress
    enrolled = quest.enrolled_at or _now()
    log.info("Video quest %s: %s / %s", quest.name, format_duration(done), format_duration(target))
    on_progress(quest, done, target, "watching video")

    completed = False
    while done < target:
        max_allowed = (_now() - enrolled).total_seconds() + VIDEO_MAX_FUTURE
        if max_allowed - done >= VIDEO_SPEED:
            ts = min(target, done + VIDEO_SPEED + random.random())
            resp = client.video_progress(quest.id, ts)
            done = min(target, ts)
            server_val = progress_value(resp.get("progress"), quest.task_type)
            if server_val is not None:
                done = max(done, server_val)
            completed = bool(resp.get("completed_at") or resp.get("completedAt"))
            on_progress(quest, done, target, "watching video")
            if completed:
                break
        _sleep(stop, 1)

    if not completed:
        client.video_progress(quest.id, target)
    on_progress(quest, target, target, "complete")
    log.info("Video quest complete: %s", quest.name)
    return True


def _run_play(client: DiscordClient, quest: Quest, on_progress: ProgressCallback,
              stop: Optional[threading.Event]) -> bool:
    target = quest.target
    task = quest.task_type
    current = quest.progress
    app_id = quest.app_id
    bodies = [
        {"stream_key": f"call:{app_id}:1", "terminal": False},
        {"application_id": app_id, "terminal": False},
    ]
    strategy = 0
    log.info("Play quest %s (%s): %s / %s, app %s", quest.name, task,
             format_duration(current), format_duration(target), app_id)
    on_progress(quest, current, target, "starting")

    last_change = time.monotonic()
    strategy_since = last_change
    reenrolled = False
    errors = 0

    while True:
        body = bodies[strategy]
        try:
            resp = client.heartbeat(quest.id, body)
            errors = 0
        except APIError as e:
            if e.status == 404 and not reenrolled:
                log.warning("Heartbeat 404 for %s, re-enrolling", quest.name)
                client.enroll(quest.id)
                reenrolled = True
                _sleep(stop, 5)
                continue
            if e.status in (400, 404, 410):
                if strategy == 0:
                    log.warning("Heartbeat %s with stream_key body, trying application_id", e.status)
                    strategy, strategy_since = 1, time.monotonic()
                    continue
                raise
            if e.status == 401:
                raise
            errors += 1
            if errors > 10:
                raise
            log.warning("Heartbeat error (%s), retrying: %s", e.status, e.body[:120])
            _sleep(stop, HEARTBEAT_INTERVAL)
            continue

        val = progress_value(resp.get("progress"), task)
        if val is None:
            val = progress_value((resp.get("user_status") or {}).get("progress"), task)
        if val is not None and val > current:
            current = val
            last_change = time.monotonic()
        completed = bool(resp.get("completed_at") or resp.get("completedAt"))
        on_progress(quest, current, target, "playing")

        if completed or current >= target:
            try:
                client.heartbeat(quest.id, {**body, "terminal": True})
            except APIError:
                pass
            on_progress(quest, target, target, "complete")
            log.info("Play quest complete: %s", quest.name)
            return True

        now = time.monotonic()
        if now - last_change > STALL_ABORT_AFTER:
            raise APIError(0, "no progress from heartbeats; quest may need the real game/client",
                           f"/quests/{quest.id}/heartbeat")
        if now - last_change > STALL_SWITCH_AFTER and now - strategy_since > STALL_SWITCH_AFTER:
            strategy = 1 - strategy
            strategy_since = now
            log.warning("No progress for %ds on %s, switching heartbeat body",
                        int(now - last_change), quest.name)

        _sleep(stop, HEARTBEAT_INTERVAL)
