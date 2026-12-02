# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Discord Quest Completer — auto-completes Discord video and game-play quests via the Discord API. Three Python files:

- `quest_core.py` — all API/quest logic (stdlib only). Used by both front-ends.
- `quest_completer.py` — interactive CLI (stdlib only).
- `quest_tray.py` — Windows system tray app that starts with Windows, polls for new quests every hour and completes them automatically. Needs `pystray` + `Pillow` (`requirements.txt`).

`extension/` is a Chrome extension that captures the user token from discord.com requests (Copy Token / Save .token).

## Running

```bash
python quest_completer.py            # interactive menu
python quest_completer.py --auto     # complete everything, exit
python quest_completer.py --list     # list quests
pythonw quest_tray.py                # tray app (registers start-with-Windows on launch)
python quest_tray.py --install|--uninstall   # toggle start-with-Windows only
```

Token comes from `DISCORD_TOKEN` env var or `.token`; CLI prompts on stdin, tray shows a Tk dialog (prefilled from clipboard).

## Architecture (quest_core.py)

1. **ClientProfile** — builds headers. Electron desktop UA + `X-Super-Properties` for heartbeats; Chrome UA for everything else. `refresh()` scrapes the live `BUILD_NUMBER` from `https://discord.com/login` and the desktop host version from the updates manifest, cached 12h in `.client_cache.json`. Defaults in constants are the fallback.
2. **DiscordClient** — `GET /quests/@me`, `POST /quests/{id}/enroll`, `/video-progress`, `/heartbeat`. Retries on 429 (uses `retry_after`), 5xx and network errors; raises `APIError` otherwise. `APIError.is_auth` = 401 on a non-heartbeat endpoint (bad token).
3. **Quest** — wrapper over raw JSON. `task_type` picks the first supported task in `SUPPORTED_TASKS` order (video before play). `actionable` = supported task, not completed, not expired, started.
4. **complete_quest()** — enrolls if needed, then:
   - Video (`WATCH_VIDEO[_ON_MOBILE]`): posts `{"timestamp": t}` advancing 7s/request, never more than 10s ahead of wall-clock time since `enrolled_at`.
   - Play (`PLAY_ON_DESKTOP`, `STREAM_ON_DESKTOP`, `PLAY_ACTIVITY`): heartbeat every 20s with `{"stream_key": "call:{app_id}:1"}` (known working); switches to `{"application_id": ...}` on 400/404 or after 2 min without progress, aborts after 6 min stalled. Sends a `terminal: true` heartbeat at the end.
   - Progress goes to a callback; a `threading.Event` stops it (`StopRequested`).

## Tray app (quest_tray.py)

- Scheduler thread polls (`poll_minutes`, retries after `retry_minutes` on failure, e.g. no network at boot); "Check now" sets the wake event.
- Two worker threads: video queue and play queue (play quests run one at a time).
- Autostart = `HKCU\...\Run\DiscordQuestCompleter` → `pythonw.exe quest_tray.py`; re-synced each launch.
- Single instance via named mutex `Local\DiscordQuestCompleter`.
- Settings in `tray_settings.json`, log in `quest_tray.log` (rotating). Both gitignored, as is `.token`.
- A quest is skipped after `max_failures` failed runs (until restart).

## Key Details

- Heartbeat endpoint requires the Electron UA + matching super properties; browser UA gets 401.
- Quest config may be under `task_config_v2`/`task_config`, user status under `user_status`/`userStatus`; both handled.
- `ACHIEVEMENT_IN_ACTIVITY` and console tasks (`PLAY_ON_XBOX`, `PLAY_ON_PLAYSTATION`) are unsupported.
- Rewards still have to be claimed manually in Discord.
