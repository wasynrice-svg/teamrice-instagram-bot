#!/usr/bin/env python3
"""
Holds a GitHub Actions job open until the next scheduled post is due.

GitHub's own timer can run hours late. So whenever it does run, this looks ahead
at posts.csv and waits for the right minute. It never talks to Instagram.

Tells the workflow two things:
  due=true    a post is due now, so run the bot
  more=true   there's still something coming up, so keep waiting in the next job
"""

import os
import subprocess
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import instagram_bot as bot

LOOK_AHEAD = timedelta(hours=24)
MAX_WAIT = timedelta(hours=5, minutes=30)  # GitHub stops any job at 6 hours
RECHECK_SECONDS = 300                      # pick up edits to posts.csv while waiting


def next_due(now):
    """(when, id) of the earliest post that still has to go out, or None."""
    config = bot.load_json(bot.CONFIG_FILE, {})
    tz = ZoneInfo(config.get("timezone", "America/Edmonton"))
    grace = timedelta(hours=float(config.get("late_post_grace_hours", 12)))
    state = bot.load_json(bot.POSTED_STATE, {})
    upcoming = []
    for post in bot.read_posts():
        if post.get("status", "").lower() in ("draft", "paused", "skip"):
            continue
        record = state.get(post["id"], {})
        if record.get("status") in ("published", "too_late") or record.get("attempts", 0) >= 3:
            continue
        try:
            when = datetime.strptime(post["publish_at"], "%Y-%m-%d %H:%M").replace(tzinfo=tz)
        except (KeyError, ValueError):
            continue
        if now - when <= grace:
            upcoming.append((when, post["id"]))
    return min(upcoming, default=None)


def get_latest():
    for cmd in (["git", "fetch", "-q", "--depth=1", "origin", "main"],
                ["git", "reset", "-q", "--hard", "FETCH_HEAD"]):
        if subprocess.run(cmd, cwd=bot.ROOT).returncode:
            bot.log("! Couldn't get the latest schedule, using the last copy.")
            return


def wait():
    start = bot.now_utc()
    last = None
    while True:
        if os.environ.get("GITHUB_ACTIONS"):
            get_latest()
        now = bot.now_utc()
        found = next_due(now)
        if not found or found[0] - now > LOOK_AHEAD:
            bot.log("Nothing due in the next 24 hours.")
            return False, False
        when, pid = found
        if when <= now:
            bot.log(f"{pid} is due now.")
            return True, True
        if found != last:
            bot.log(f"Waiting for {pid}, due {when:%a %b %d %H:%M} Mountain.")
            last = found
        if now - start >= MAX_WAIT:
            bot.log("Handing over to the next job to keep waiting.")
            return False, True
        time.sleep(max(1, min(RECHECK_SECONDS, (when - now).total_seconds() + 1)))


if __name__ == "__main__":
    due, more = (False, False) if bot.is_dry_run() else wait()
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"due={str(due).lower()}\nmore={str(more).lower()}\n")
