"""
Discord Quest Completer (CLI)
Completes video and game-play quests directly via the Discord API.

Usage:
  python quest_completer.py            interactive menu
  python quest_completer.py --auto     complete every available quest, then exit
  python quest_completer.py --list     list quests and exit

For the background tray app that polls hourly, run quest_tray.py.
"""

import argparse
import logging
import sys

from quest_core import (APIError, DiscordClient, Quest, StopRequested, TOKEN_FILE,
                        actionable_quests, complete_quest, format_duration,
                        load_token, save_token)

_bar_active = False


class _ConsoleHandler(logging.Handler):
    def emit(self, record):
        global _bar_active
        prefix = "\n" if _bar_active else ""
        _bar_active = False
        print(f"{prefix}  {record.getMessage()}", flush=True)


def _progress(quest: Quest, current: float, target: int, message: str) -> None:
    global _bar_active
    pct = min(100.0, current / target * 100) if target else 100.0
    filled = int(40 * pct / 100)
    bar = "█" * filled + "░" * (40 - filled)
    print(f"\r  [{bar}] {pct:5.1f}% - {format_duration(target - current)} left ({message})   ",
          end="", flush=True)
    _bar_active = True


def get_token() -> str:
    token = load_token()
    if token:
        return token
    print("To get your Discord token:")
    print("  - Use the Chrome extension in extension/ (Copy Token), or")
    print("  - Open Discord, Ctrl+Shift+I > Network, copy any request's 'authorization' header")
    print()
    token = input("Paste your Discord token: ").strip()
    if not token:
        print("No token provided.")
        sys.exit(1)
    save_token(token)
    print(f"Token saved to {TOKEN_FILE.name}.")
    return token


def run_one(client: DiscordClient, quest: Quest) -> bool:
    global _bar_active
    print(f"\n  Quest:    {quest.name}")
    print(f"  Task:     {quest.task_type}")
    print(f"  Progress: {format_duration(quest.progress)} / {format_duration(quest.target)}")
    try:
        ok = complete_quest(client, quest, _progress)
    except KeyboardInterrupt:
        print("\n\n  Stopped. Progress is saved; run again to continue.")
        raise
    except StopRequested:
        return False
    except APIError as e:
        print(f"\n  Failed: {e}")
        return False
    _bar_active = False
    print("\n  Done! Claim your reward in Discord (Quests page).")
    return ok


def print_list(quests: list[Quest]) -> None:
    for q in quests:
        print(f"  - {q.describe()}")


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass

    parser = argparse.ArgumentParser(description="Discord Quest Completer")
    parser.add_argument("--auto", action="store_true", help="complete all available quests and exit")
    parser.add_argument("--list", action="store_true", help="list quests and exit")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        handlers=[_ConsoleHandler()])

    client = DiscordClient(get_token())
    client.profile.refresh()

    while True:
        print("\nFetching quests...")
        try:
            quests = client.get_quests()
        except APIError as e:
            if e.is_auth:
                print(f"Token rejected (401). Delete {TOKEN_FILE.name} and run again.")
            else:
                print(f"API error: {e}")
            sys.exit(1)

        todo = actionable_quests(quests)
        if args.list:
            print(f"{len(quests)} quest(s), {len(todo)} can be completed:")
            print_list(todo or quests)
            return

        if not todo:
            print(f"Found {len(quests)} quest(s), none left to complete.")
            unsupported = [q for q in quests if not q.completed and not q.expired and q.task_type is None]
            if unsupported:
                print("Unsupported (need the real game/console):")
                print_list(unsupported)
            break

        if args.auto:
            for q in todo:
                run_one(client, q)
            break

        print(f"\nFound {len(todo)} quest(s) to complete:\n")
        for i, q in enumerate(todo, 1):
            print(f"  [{i}] {q.name}  ({q.task_type}, "
                  f"{format_duration(q.progress)}/{format_duration(q.target)})")
        print("  [a] All")
        print("  [q] Quit")
        choice = input("\nSelect: ").strip().lower()
        if choice == "q":
            break
        if choice == "a":
            selected = todo
        else:
            try:
                selected = [todo[int(choice) - 1]]
            except (ValueError, IndexError):
                print("Invalid selection.")
                continue
        for q in selected:
            run_one(client, q)

    print("\nDone.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print()
