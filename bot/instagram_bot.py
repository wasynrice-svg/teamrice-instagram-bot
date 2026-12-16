#!/usr/bin/env python3
"""
Team Rice Instagram bot.

What it does
  post           Publishes any post in posts.csv whose time has arrived.
  reply          Replies to new comments that match a rule in reply_rules.json.
  refresh-token  Renews the Instagram access token so it doesn't expire.
  all            post + reply (this is what the 15-minute schedule runs).
  lint           Checks every "Comment WORD" caption has a reply rule (no token needed).
  audio [words]  Lists Instagram music you can put on a Reel (trending if no words given).

It only uses Python's built-in libraries, so there is nothing to install.

Settings come from environment variables (GitHub Actions sets these for you):
  IG_ACCESS_TOKEN   required - your long-lived Instagram token (a GitHub secret)
  DRY_RUN           "true" = show what would happen without touching Instagram
  GH_PAT            optional - lets refresh-token save the renewed token itself

Music on Reels (optional) uses a second connection through Facebook Login,
because Instagram only offers its music library that way:
  FB_ACCESS_TOKEN   long-lived Facebook user token with instagram_basic +
                    instagram_content_publish (+ pages_show_list)
  FB_IG_USER_ID     optional - the Instagram account's id as Facebook sees it
                    (found automatically if left out)
  FB_APP_ID, FB_APP_SECRET  optional - let refresh-token renew FB_ACCESS_TOKEN
"""

import csv
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = ROOT / "config.json"
POSTS_FILE = ROOT / "posts.csv"
RULES_FILE = ROOT / "reply_rules.json"
STATE_DIR = ROOT / "state"
POSTED_STATE = STATE_DIR / "posted.json"
COMMENT_STATE = STATE_DIR / "comments.json"

VIDEO_EXTENSIONS = (".mp4", ".mov")


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def log(msg):
    print(msg, flush=True)


def load_json(path, default):
    if path.exists():
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")


def is_dry_run():
    return os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")


def now_utc():
    override = os.environ.get("BOT_NOW")  # only used for testing
    if override:
        return datetime.fromisoformat(override).astimezone(timezone.utc)
    return datetime.now(timezone.utc)


def parse_ig_time(value):
    # Instagram returns times like 2026-10-14T15:04:05+0000
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z")


CONFIG = load_json(CONFIG_FILE, {})
API_VERSION = CONFIG.get("api_version", "v23.0")
API_BASE = os.environ.get("IG_API_BASE", "https://graph.instagram.com").rstrip("/")
FB_API_BASE = "https://graph.facebook.com"


class InstagramError(Exception):
    pass


class Instagram:
    def __init__(self, token, base=None, ig_user_id=None):
        if not token:
            raise SystemExit(
                "IG_ACCESS_TOKEN is missing. Add it under Settings > Secrets and "
                "variables > Actions in your GitHub repo (see README step 4)."
            )
        self.token = token
        self.base = (base or API_BASE).rstrip("/")
        self.ig_user_id = ig_user_id
        self._user = None

    def _request(self, method, path, params=None, json_body=None, versioned=True):
        params = dict(params or {})
        params["access_token"] = self.token
        prefix = f"{self.base}/{API_VERSION}" if versioned else self.base
        url = f"{prefix}/{path.lstrip('/')}"
        data = None
        headers = {}
        if method == "GET":
            url += "?" + urllib.parse.urlencode(params)
        elif json_body is not None:
            url += "?" + urllib.parse.urlencode({"access_token": self.token})
            data = json.dumps(json_body).encode()
            headers["Content-Type"] = "application/json"
        else:
            data = urllib.parse.urlencode(params).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"

        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            try:
                err = json.loads(body).get("error", {})
                message = err.get("message", body)
            except ValueError:
                message = body
            raise InstagramError(f"{method} {path} failed ({e.code}): {message}") from None

    def get(self, path, **params):
        return self._request("GET", path, params)

    def post(self, path, **params):
        return self._request("POST", path, params)

    @property
    def user(self):
        if self._user is None:
            if self.ig_user_id:
                self._user = self.get(self.ig_user_id, fields="id,username")
            else:
                self._user = self.get("me", fields="user_id,username")
        return self._user

    @property
    def user_id(self):
        if self.ig_user_id:
            return self.ig_user_id
        return self.user.get("user_id") or self.user.get("id")

    # ---- publishing -----------------------------------------------------

    def wait_until_ready(self, container_id, max_wait_seconds=300):
        waited = 0
        while True:
            status = self.get(container_id, fields="status_code,status").get("status_code")
            if status in ("FINISHED", "PUBLISHED"):
                return
            if status in ("ERROR", "EXPIRED"):
                raise InstagramError(f"Instagram could not process media {container_id} ({status}).")
            if waited >= max_wait_seconds:
                raise InstagramError(f"Media {container_id} still processing after {max_wait_seconds}s.")
            time.sleep(10)
            waited += 10

    def create_container(self, url, caption=None, carousel_item=False, story=False, audio=None):
        params = {}
        is_video = url.lower().split("?")[0].endswith(VIDEO_EXTENSIONS)
        if story:
            # Stories don't take captions; put any text on the image/video itself.
            params["media_type"] = "STORIES"
            params["video_url" if is_video else "image_url"] = url
            return self.post(f"{self.user_id}/media", **params)["id"]
        if is_video:
            params["media_type"] = "VIDEO" if carousel_item else "REELS"
            params["video_url"] = url
            if audio and not carousel_item:
                params["audio_configuration"] = json.dumps(audio)
        else:
            params["image_url"] = url
        if carousel_item:
            params["is_carousel_item"] = "true"
        elif caption:
            params["caption"] = caption
        return self.post(f"{self.user_id}/media", **params)["id"]

    def publish(self, media_urls, caption, story=False, audio=None):
        if story:
            container = self.create_container(media_urls[0], story=True)
        elif len(media_urls) == 1:
            container = self.create_container(media_urls[0], caption, audio=audio)
        else:
            children = [self.create_container(u, carousel_item=True) for u in media_urls]
            for child in children:
                self.wait_until_ready(child)
            container = self.post(
                f"{self.user_id}/media",
                media_type="CAROUSEL",
                children=",".join(children),
                caption=caption,
            )["id"]
        self.wait_until_ready(container)
        return self.post(f"{self.user_id}/media_publish", creation_id=container)["id"]

    # ---- comments --------------------------------------------------------

    def recent_media(self, limit):
        return self.get(f"{self.user_id}/media", fields="id,caption,timestamp,permalink", limit=limit).get("data", [])

    def comments(self, media_id):
        return self.get(f"{media_id}/comments", fields="id,text,username,timestamp,from").get("data", [])

    def reply_publicly(self, comment_id, message):
        return self.post(f"{comment_id}/replies", message=message)

    def reply_privately(self, comment_id, message):
        return self._request(
            "POST",
            f"{self.user_id}/messages",
            json_body={"recipient": {"comment_id": comment_id}, "message": {"text": message}},
        )

    # ---- music (Facebook Login connection only) ---------------------------

    def search_audio(self, query=None, audio_type="music"):
        params = {"audio_type": audio_type, "user_id": self.user_id}
        if query:
            params["search_query"] = query
        return self.get("ig_audio", **params).get("audio", [])

    # ---- token -----------------------------------------------------------

    def refresh_token(self):
        return self._request(
            "GET", "refresh_access_token", {"grant_type": "ig_refresh_token"}, versioned=False
        )


# --------------------------------------------------------------------------
# Posting
# --------------------------------------------------------------------------

def media_url(item):
    item = item.strip()
    if item.startswith("http://") or item.startswith("https://"):
        return item
    repo = os.environ.get("GITHUB_REPOSITORY")
    branch = os.environ.get("GITHUB_REF_NAME", "main")
    if not repo:
        raise ValueError(
            f"'{item}' is a file name, but GITHUB_REPOSITORY isn't set. "
            "Use a full https:// link or run this inside GitHub Actions."
        )
    path = urllib.parse.quote(f"images/{item}")
    return f"https://raw.githubusercontent.com/{repo}/{branch}/{path}"


def connect_facebook():
    """The second connection, used only for Reels with music. None if not set up."""
    token = os.environ.get("FB_ACCESS_TOKEN", "").strip()
    if not token:
        return None
    fb = Instagram(token, base=FB_API_BASE)
    ig_id = os.environ.get("FB_IG_USER_ID", "").strip()
    if not ig_id:
        pages = fb.get("me/accounts", fields="name,instagram_business_account{id,username}").get("data", [])
        linked = [p["instagram_business_account"] for p in pages if p.get("instagram_business_account")]
        if not linked:
            raise InstagramError(
                "FB_ACCESS_TOKEN works, but none of its Facebook Pages has an Instagram account linked. "
                "Link @teamrice.realestate to the Team Rice Facebook Page (README: Music on Reels)."
            )
        ig_id = linked[0]["id"]
    fb.ig_user_id = ig_id
    return fb


def is_reel(post_urls, is_story):
    return not is_story and len(post_urls) == 1 and post_urls[0].lower().split("?")[0].endswith(VIDEO_EXTENSIONS)


def resolve_audio(fb, spec):
    """posts.csv 'audio' column -> audio_configuration. Accepts an audio id,
    'trending' (the top trending track at posting time) or search words."""
    spec = spec.strip()
    if spec.isdigit():
        audio_id = spec
    else:
        query = None if spec.lower() == "trending" else spec
        tracks = fb.search_audio(query)
        if not tracks:
            raise InstagramError(f"no Instagram music found for '{spec}'")
        audio_id = str(tracks[0]["audio_id"])
        log(f"  music: '{tracks[0].get('title')}' by {tracks[0].get('display_artist', '?')} (id {audio_id})")
    return {
        "audio_id": audio_id,
        "audio_volume": int(CONFIG.get("reel_music_volume", 100)),
        "video_volume": int(CONFIG.get("reel_original_sound_volume", 30)),
    }


def read_posts():
    if not POSTS_FILE.exists():
        return []
    with open(POSTS_FILE, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    posts = []
    for n, row in enumerate(rows, start=2):  # row 1 is the header
        row = {(k or "").strip(): (v or "").strip() for k, v in row.items()}
        if not row.get("id"):
            continue
        posts.append({**row, "_line": n})
    return posts


def run_post(ig):
    tz = ZoneInfo(CONFIG.get("timezone", "America/Edmonton"))
    grace = timedelta(hours=float(CONFIG.get("late_post_grace_hours", 12)))
    state = load_json(POSTED_STATE, {})
    now = now_utc()
    changed = False
    fb = None
    fb_tried = False

    for post in read_posts():
        pid = post["id"]
        if post.get("status", "").lower() in ("draft", "paused", "skip"):
            continue
        record = state.get(pid, {})
        if record.get("status") in ("published", "too_late") or record.get("attempts", 0) >= 3:
            continue
        try:
            when = datetime.strptime(post["publish_at"], "%Y-%m-%d %H:%M").replace(tzinfo=tz)
        except (KeyError, ValueError):
            log(f"! Row {post['_line']} ({pid}): publish_at must look like 2026-10-20 09:30 - skipping.")
            continue
        if when > now:
            continue
        if now - when > grace:
            log(f"- {pid}: was due {when:%b %d %H:%M} but that's too long ago, not posting late.")
            state[pid] = {"status": "too_late", "due": when.isoformat()}
            changed = True
            continue

        try:
            urls = [media_url(m) for m in post.get("media", "").split("|") if m.strip()]
        except ValueError as e:
            log(f"! {pid}: {e}")
            continue
        if not urls:
            log(f"! {pid}: no media listed - skipping.")
            continue
        is_story = post.get("type", "").lower() == "story"
        if is_story and len(urls) > 1:
            log(f"! {pid}: a story takes exactly one photo or video - skipping.")
            continue
        if len(urls) > 10:
            log(f"! {pid}: carousels can have at most 10 items - skipping.")
            continue
        caption = post.get("caption", "").replace("\\n", "\n")

        audio_spec = post.get("audio", "")
        if audio_spec and not is_reel(urls, is_story):
            log(f"! {pid}: music only works on a single-video Reel - posting without it.")
            audio_spec = ""

        if is_dry_run():
            kind = "story" if is_story else f"{len(urls)} item(s)"
            music = f" with music '{audio_spec}'" if audio_spec else ""
            log(f"[dry run] Would publish {pid} ({kind}){music}: {caption[:60]!r}")
            continue

        publisher, audio = ig, None
        if audio_spec:
            try:
                if not fb_tried:
                    fb_tried = True
                    fb = connect_facebook()
                if fb is None:
                    log(f"! {pid}: has music, but FB_ACCESS_TOKEN isn't set up - posting without music.")
                else:
                    audio = resolve_audio(fb, audio_spec)
                    publisher = fb
            except InstagramError as e:
                log(f"! {pid}: couldn't add music ({e}) - posting without music.")
                publisher, audio = ig, None

        try:
            media_id = publisher.publish(urls, caption, story=is_story, audio=audio)
            log(f"+ Published {pid} -> Instagram media {media_id}")
            state[pid] = {"status": "published", "media_id": media_id, "published_at": now.isoformat()}
        except InstagramError as e:
            attempts = record.get("attempts", 0) + 1
            log(f"! {pid}: {e} (attempt {attempts} of 3)")
            state[pid] = {"status": "error", "attempts": attempts, "last_error": str(e)}
        changed = True

    if changed:
        save_json(POSTED_STATE, state)


# --------------------------------------------------------------------------
# Comment replies
# --------------------------------------------------------------------------

def find_rule(text, rules, post_id=None):
    lowered = (text or "").lower()
    for rule in rules:
        scope = rule.get("posts")
        if scope and post_id not in scope:
            continue  # this keyword only belongs to specific posts
        for kw in rule.get("keywords", []):
            kw = kw.lower().strip()
            if not kw:
                continue
            # whole-word match for words, simple "contains" for symbols like "$" or "?"
            if re.fullmatch(r"[\w' ]+", kw):
                if re.search(r"(?<!\w)" + re.escape(kw) + r"(?!\w)", lowered):
                    return rule
            elif kw in lowered:
                return rule
    return None


def fill(template, comment):
    return template.replace("{username}", comment.get("username", "there"))


def run_reply(ig):
    rules_cfg = load_json(RULES_FILE, {})
    if not rules_cfg.get("enabled", False):
        log("Comment replies are turned off (set \"enabled\": true in reply_rules.json).")
        return
    rules = rules_cfg.get("rules", [])
    settings = rules_cfg.get("settings", {})
    check_posts = int(settings.get("check_last_n_posts", 10))
    max_replies = int(settings.get("max_replies_per_run", 20))

    state = load_json(COMMENT_STATE, {})
    now = now_utc()
    if "since" not in state:
        # First run: only answer comments that arrive from now on, not old ones.
        state = {"since": now.isoformat(), "handled": [], "replied_pairs": []}
        log("First run - comment replies start from now; older comments are left alone.")
        if not is_dry_run():
            save_json(COMMENT_STATE, state)
        return

    since = datetime.fromisoformat(state["since"])
    handled = set(state.get("handled", []))
    replied_pairs = set(state.get("replied_pairs", []))
    my_username = (ig.user.get("username") or "").lower()
    # media id -> posts.csv id, so a keyword can be tied to the post that promotes it
    post_ids = {r.get("media_id"): pid for pid, r in load_json(POSTED_STATE, {}).items() if r.get("media_id")}
    sent = 0

    for media in ig.recent_media(check_posts):
        for c in ig.comments(media["id"]):
            if sent >= max_replies:
                break
            cid = c["id"]
            if cid in handled:
                continue
            if parse_ig_time(c["timestamp"]) < since:
                handled.add(cid)
                continue
            handled.add(cid)
            username = (c.get("username") or "").lower()
            if username == my_username:
                continue
            pair = f"{media['id']}:{username}"
            if pair in replied_pairs:
                continue  # never reply to the same person twice on one post
            rule = find_rule(c.get("text"), rules, post_ids.get(media["id"]))
            if not rule:
                continue

            label = rule.get("name", "rule")
            if is_dry_run():
                log(f"[dry run] Would answer @{c.get('username')} on {media['id']} using '{label}': {c.get('text')!r}")
                continue
            # Send the DM first, so a public "check your DMs" is only posted when it's true.
            dm_ok = True
            if rule.get("private_reply"):
                try:
                    ig.reply_privately(cid, fill(rule["private_reply"], c))
                    log(f"+ DM sent to @{c.get('username')} ('{label}')")
                except InstagramError as e:
                    dm_ok = False
                    log(f"! DM to @{c.get('username')} failed ('{label}'): {e}")
                    log("  If this says the user can't be messaged or permission is missing, see README > Auto-replying > If DMs fail.")
            public = rule.get("public_reply") if dm_ok else rule.get("fallback_public_reply")
            if public:
                try:
                    ig.reply_publicly(cid, fill(public, c))
                    log(f"+ Public reply to @{c.get('username')} ('{label}')")
                except InstagramError as e:
                    log(f"! Public reply to comment {cid} failed: {e}")
            replied_pairs.add(pair)
            sent += 1

    if not is_dry_run():
        state["handled"] = sorted(handled)[-5000:]
        state["replied_pairs"] = sorted(replied_pairs)[-5000:]
        save_json(COMMENT_STATE, state)
    log(f"Comment check done - {sent} repl{'y' if sent == 1 else 'ies'} sent.")


# --------------------------------------------------------------------------
# Lint: every "Comment WORD" in a caption must have a matching reply rule
# --------------------------------------------------------------------------

def lint():
    rules_cfg = load_json(RULES_FILE, {})
    rules = rules_cfg.get("rules", [])
    problems = 0
    if not rules_cfg.get("enabled", False):
        log("! reply_rules.json has \"enabled\": false - no comment keyword will get a reply.")
        problems += 1
    posted = load_json(POSTED_STATE, {})
    for post in read_posts():
        if posted.get(post["id"], {}).get("status") == "published":
            continue  # already live; its caption can't change now
        caption = post.get("caption", "").replace("\\n", "\n")
        for word in re.findall(r"[Cc]omment ([A-Z0-9]{3,})", caption):
            if not find_rule(word, rules, post["id"]):
                log(f"! {post['id']}: caption says 'Comment {word}' but no rule answers it on this post.")
                problems += 1
        for word in re.findall(r"\bDM(?: us)? \"?([A-Z0-9]{3,})", caption):
            log(f"! {post['id']}: caption says 'DM {word}' - the bot can't answer DMs. Use 'Comment {word}' instead.")
            problems += 1
    known = set(p["id"] for p in read_posts())
    for rule in rules:
        for pid in rule.get("posts", []):
            if pid not in known:
                log(f"! Rule '{rule.get('name')}' lists post '{pid}', which isn't in posts.csv.")
                problems += 1
    for post in read_posts():
        if post.get("audio") and posted.get(post["id"], {}).get("status") != "published":
            media = [m for m in post.get("media", "").split("|") if m.strip()]
            if not is_reel(media, post.get("type", "").lower() == "story"):
                log(f"! {post['id']}: has music but isn't a single-video Reel - music will be skipped.")
                problems += 1
    log(f"Keyword check: {'all good' if not problems else f'{problems} problem(s) above'}.")
    return problems


# --------------------------------------------------------------------------
# Token refresh
# --------------------------------------------------------------------------

def save_secret(name, value):
    subprocess.run(
        ["gh", "secret", "set", name, "--repo", os.environ["GITHUB_REPOSITORY"]],
        input=value.encode(),
        check=True,
        env={**os.environ, "GH_TOKEN": os.environ["GH_PAT"]},
    )


def run_refresh_facebook():
    token = os.environ.get("FB_ACCESS_TOKEN", "").strip()
    app_id = os.environ.get("FB_APP_ID", "").strip()
    secret = os.environ.get("FB_APP_SECRET", "").strip()
    if not token:
        return
    if not (app_id and secret and os.environ.get("GH_PAT")):
        log("Music connection: FB_APP_ID / FB_APP_SECRET / GH_PAT not all set, so FB_ACCESS_TOKEN "
            "isn't renewed automatically. Make a new one before it expires (about 60 days).")
        return
    fb = Instagram(token, base=FB_API_BASE)
    result = fb._request("GET", "oauth/access_token", {
        "grant_type": "fb_exchange_token", "client_id": app_id,
        "client_secret": secret, "fb_exchange_token": token,
    })
    new_token = result.get("access_token")
    if not new_token:
        log(f"! Music connection token refresh failed: {result}")
        return
    if new_token != token:
        save_secret("FB_ACCESS_TOKEN", new_token)
        log("Music connection: saved a renewed FB_ACCESS_TOKEN.")
    else:
        log("Music connection: token still good.")


def run_refresh(ig):
    if is_dry_run():
        log("[dry run] Would refresh the access token.")
        return
    try:
        run_refresh_facebook()
    except (InstagramError, subprocess.CalledProcessError) as e:
        log(f"! Music connection token refresh failed: {e}")
    result = ig.refresh_token()
    new_token = result.get("access_token")
    days = int(result.get("expires_in", 0)) // 86400
    if not new_token:
        raise SystemExit(f"Refresh failed: {result}")
    log(f"Token refreshed - good for about {days} more days.")
    if new_token == ig.token:
        return
    if not os.environ.get("GH_PAT"):
        raise SystemExit(
            "Instagram issued a new token string, but GH_PAT isn't set, so it can't be saved. "
            "Paste a fresh token into the IG_ACCESS_TOKEN secret, or add GH_PAT (README step 6)."
        )
    save_secret("IG_ACCESS_TOKEN", new_token)
    log("Saved the new token to the IG_ACCESS_TOKEN secret.")


# --------------------------------------------------------------------------

def main():
    command = sys.argv[1] if len(sys.argv) > 1 else "all"
    if command not in ("post", "reply", "all", "refresh-token", "check", "lint", "audio"):
        raise SystemExit("Usage: instagram_bot.py [post|reply|all|refresh-token|check|lint|audio [words]]")
    if command == "lint":
        sys.exit(1 if lint() else 0)
    if command == "audio":
        fb = connect_facebook()
        if fb is None:
            raise SystemExit("FB_ACCESS_TOKEN isn't set, so the music library isn't available (README: Music on Reels).")
        query = " ".join(sys.argv[2:]).strip() or None
        tracks = fb.search_audio(query)
        log(f"{'Trending music' if not query else f'Music matching {query!r}'} ({len(tracks)} found).")
        log("Copy an id into the 'audio' column of posts.csv:")
        for t in tracks[:25]:
            secs = int(t.get("duration_in_ms", 0)) // 1000
            log(f"  {t.get('audio_id')}  {t.get('title')} - {t.get('display_artist', '?')} ({secs // 60}:{secs % 60:02d})")
        return

    token = os.environ.get("IG_ACCESS_TOKEN", "").strip()
    if not token and os.environ.get("GITHUB_EVENT_NAME") == "schedule":
        # Not set up yet - stay quiet instead of failing every 15 minutes.
        log("IG_ACCESS_TOKEN isn't set yet, so there's nothing to do. See README step 4.")
        return
    ig = Instagram(token)
    if is_dry_run():
        log("DRY RUN - nothing will be posted or sent.")

    if command == "check":
        lint()
        log(f"Connected to Instagram as @{ig.user.get('username')} (id {ig.user_id}).")
        try:
            fb = connect_facebook()
            if fb is None:
                log("Music on Reels: not set up (no FB_ACCESS_TOKEN).")
            else:
                log(f"Music on Reels: connected through Facebook as @{fb.user.get('username')} (id {fb.ig_user_id}).")
        except InstagramError as e:
            log(f"! Music on Reels: {e}")
        return
    if command == "refresh-token":
        run_refresh(ig)
        return

    failed = False
    if command in ("post", "all"):
        try:
            run_post(ig)
        except InstagramError as e:
            log(f"! Posting step failed: {e}")
            failed = True
    if command in ("reply", "all"):
        try:
            run_reply(ig)
        except InstagramError as e:
            log(f"! Reply step failed: {e}")
            failed = True
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
