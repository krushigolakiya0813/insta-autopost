#!/usr/bin/env python3
"""
Instagram auto-poster for GitHub Actions. Uses only the Python standard library.

Commands:
  check            validate every project's captions and media
  upcoming         list the next posts and their status
  post             publish whatever is due right now (GitHub Actions runs this)
  refresh-tokens   refresh the Instagram access tokens (weekly workflow)

Layout:
  projects/<name>/project.json      account settings for one project
  projects/<name>/<captions>.txt    the "DAY 01 / date / time / type" calendar
  projects/<name>/Posts/...         media files
  state/posted.json                 what has already been posted (written by the workflow)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib import error, parse, request
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
PROJECTS_DIR = ROOT / "projects"
STATE_FILE = ROOT / "state" / "posted.json"

API_VERSION = os.environ.get("IG_API_VERSION", "v23.0")
GRAPH = f"https://graph.instagram.com/{API_VERSION}"
FB_GRAPH = f"https://graph.facebook.com/{API_VERSION}"
# A post that is more than this late is reported as missed instead of being posted.
GRACE = timedelta(hours=float(os.environ.get("GRACE_HOURS", "12")))
MAX_ATTEMPTS = 3
IN_ACTIONS = os.environ.get("GITHUB_ACTIONS") == "true"

VIDEO_EXT = {".mp4", ".mov"}
IMAGE_EXT = {".jpg", ".jpeg"}
KINDS = {
    "reel": "reel", "reels": "reel", "video": "reel",
    "image": "image", "photo": "image", "post": "image",
    "carousel": "carousel", "album": "carousel",
    "story": "story", "stories": "story",
}
TZ_ABBR = {"IST": "Asia/Kolkata", "UTC": "UTC", "GMT": "UTC"}

HEADER_RE = re.compile(
    r"^[ \t]*(DAY|POST|REEL)\s+(\d+)\s+/\s+(.+?)\s+/\s+(.+?)\s+/\s+([A-Za-z]+)[ \t]*$", re.M | re.I
)
SEPARATOR_RE = re.compile(r"^\s*[─━—–=_\-]{5,}\s*$")
FILE_RE = re.compile(r"^\s*Files?\s*:\s*(.+?)\s*$", re.I)
COVER_RE = re.compile(r"^\s*Cover\s*:\s*(.+?)\s*$", re.I)
PLACEHOLDER_RE = re.compile(r"\[[^\]\n]*\b(your|here|todo|tbd)\b[^\]\n]*\]", re.I)
WEEKDAY_RE = re.compile(r"^(mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?,?\s+", re.I)
DATE_FORMATS = ["%d %b %Y", "%d %B %Y", "%b %d %Y", "%B %d %Y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"]
TIME_FORMATS = ["%I:%M %p", "%I %p", "%H:%M"]


# ---------------------------------------------------------------- output

def log(msg: str) -> None:
    print(msg, flush=True)


def warn(msg: str) -> None:
    print(f"::warning::{msg}" if IN_ACTIONS else f"WARNING: {msg}", flush=True)


def notice(msg: str) -> None:
    print(f"::notice::{msg}" if IN_ACTIONS else f"NOTE: {msg}", flush=True)


def fail(msg: str) -> None:
    print(f"::error::{msg}" if IN_ACTIONS else f"ERROR: {msg}", flush=True)


def summary(line: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")


# ---------------------------------------------------------------- model

@dataclass
class Post:
    project: str
    day: int
    when: datetime
    kind: str
    title: str
    files: list[Path]
    caption: str
    cover: Path | None = None
    word: str = "day"

    @property
    def key(self) -> str:
        return f"{self.project}/{self.when:%Y-%m-%d}/{self.word}-{self.day:02d}"

    def label(self) -> str:
        return f"{self.key} [{self.kind}] {self.title}".strip()


@dataclass
class Project:
    name: str
    path: Path
    cfg: dict
    posts: list[Post] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- parsing

def parse_when(date_s: str, time_s: str, default_tz: str) -> datetime:
    d = WEEKDAY_RE.sub("", date_s.strip()).replace(",", "")
    day = None
    for fmt in DATE_FORMATS:
        try:
            day = datetime.strptime(d, fmt).date()
            break
        except ValueError:
            pass
    if day is None:
        raise ValueError(f"could not read the date '{date_s}'")

    t, tz = time_s.strip(), default_tz
    m = re.match(r"^(.*?)\s+([A-Z]{2,5})$", t)
    if m and m.group(2) not in ("AM", "PM"):
        t, abbr = m.group(1), m.group(2)
        if abbr not in TZ_ABBR:
            raise ValueError(f"unknown time zone '{abbr}': drop it from the time and set timezone in project.json")
        tz = TZ_ABBR[abbr]
    clock = None
    for fmt in TIME_FORMATS:
        try:
            clock = datetime.strptime(t.upper().replace(".", ""), fmt).time()
            break
        except ValueError:
            pass
    if clock is None:
        raise ValueError(f"could not read the time '{time_s}'")
    return datetime.combine(day, clock, tzinfo=ZoneInfo(tz))


def parse_captions(proj: Project, text: str) -> None:
    text = text.replace("\r\n", "\n")
    default_tz = proj.cfg.get("timezone", "Asia/Kolkata")
    media_dir = proj.path / proj.cfg.get("media_dir", "Posts")
    heads = list(HEADER_RE.finditer(text))
    if not heads:
        proj.problems.append("no 'DAY NN / date / time / type' header found in the captions file")
    for i, m in enumerate(heads):
        word, day = m.group(1).lower(), int(m.group(2))
        where = f"{word.upper()} {day:02d}"
        block = text[m.end(): heads[i + 1].start() if i + 1 < len(heads) else len(text)]
        lines = [ln.rstrip() for ln in block.split("\n") if not SEPARATOR_RE.match(ln)]
        file_idx = next((j for j, ln in enumerate(lines) if FILE_RE.match(ln)), None)
        if file_idx is None:
            proj.problems.append(f"{where}: no 'File:' line")
            continue
        title = next((ln.strip() for ln in lines[:file_idx] if ln.strip()), "")
        names = FILE_RE.match(lines[file_idx]).group(1).split(",")
        files = [media_dir / n.strip() for n in names if n.strip()]
        rest = lines[file_idx + 1:]
        cover = None
        if rest and COVER_RE.match(rest[0]):
            cover = media_dir / COVER_RE.match(rest[0]).group(1)
            rest = rest[1:]
        caption = re.sub(r"\n{3,}", "\n\n", "\n".join(rest).strip())
        if proj.cfg.get("caption_includes_title") and title:
            caption = f"{title}\n\n{caption}"
        try:
            when = parse_when(m.group(3), m.group(4), default_tz)
        except ValueError as e:
            proj.problems.append(f"{where}: {e}")
            continue
        kind = KINDS.get(m.group(5).lower())
        if not kind:
            proj.problems.append(f"{where}: unknown type '{m.group(5)}' (use Reel, Image, Carousel or Story)")
            continue
        if kind == "image" and len(files) > 1:
            kind = "carousel"
        proj.posts.append(Post(proj.name, day, when, kind, title, files, caption, cover, word))


def load_projects(only: str | None = None) -> list[Project]:
    projects = []
    if not PROJECTS_DIR.is_dir():
        return projects
    for d in sorted(p for p in PROJECTS_DIR.iterdir() if p.is_dir()):
        if only and d.name != only:
            continue
        cfg_path = d / "project.json"
        if not cfg_path.exists():
            warn(f"{d.name}: no project.json, skipping this folder")
            continue
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not cfg.get("enabled", True):
            continue
        proj = Project(d.name, d, cfg)
        cap_name = cfg.get("captions_file")
        if not cap_name:
            txts = sorted(d.glob("*.txt"))
            cap_name = txts[0].name if len(txts) == 1 else ""
        cap = d / cap_name if cap_name else None
        if not cap or not cap.is_file():
            proj.problems.append("captions file not found: set captions_file in project.json")
        else:
            parse_captions(proj, cap.read_text(encoding="utf-8"))
        projects.append(proj)
    return projects


# ---------------------------------------------------------------- validation

def jpeg_size(path: Path) -> tuple[int, int] | None:
    data = path.read_bytes()
    if data[:2] != b"\xff\xd8":
        return None
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker == 0xFF:
            i += 1
            continue
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        seg_len = int.from_bytes(data[i + 2:i + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            h = int.from_bytes(data[i + 5:i + 7], "big")
            w = int.from_bytes(data[i + 7:i + 9], "big")
            return w, h
        i += 2 + seg_len
    return None


def is_video(path: Path) -> bool:
    return path.suffix.lower() in VIDEO_EXT


def validate(post: Post) -> list[str]:
    probs = []
    if not post.files:
        probs.append("no media file")
    for f in post.files:
        if not f.is_file():
            probs.append(f"missing file {f.relative_to(ROOT)}")
            continue
        ext, size = f.suffix.lower(), f.stat().st_size
        if ext in IMAGE_EXT:
            if size > 8 * 1024 * 1024:
                probs.append(f"{f.name}: images must be under 8 MB")
            wh = jpeg_size(f)
            if wh and post.kind in ("image", "carousel") and not (0.79 <= wh[0] / wh[1] <= 1.92):
                probs.append(f"{f.name}: {wh[0]}x{wh[1]} is not allowed in the feed (4:5 to 1.91:1)")
        elif ext in VIDEO_EXT:
            if size > 300 * 1024 * 1024:
                probs.append(f"{f.name}: videos must be under 300 MB")
        else:
            probs.append(f"{f.name}: only JPG images and MP4/MOV videos can be posted (convert PNG to JPG)")
    if post.files:
        first = post.files[0]
        if post.kind == "reel" and (len(post.files) != 1 or not is_video(first)):
            probs.append("a Reel needs exactly one MP4/MOV file")
        if post.kind == "image" and is_video(first):
            probs.append("this is a video: set the type to Reel")
        if post.kind == "story" and len(post.files) != 1:
            probs.append("a Story needs exactly one file")
    if post.cover is not None:
        if post.kind != "reel":
            probs.append("Cover: only works for Reels")
        elif not post.cover.is_file():
            probs.append(f"missing cover {post.cover.relative_to(ROOT)}")
        elif post.cover.suffix.lower() not in IMAGE_EXT:
            probs.append(f"{post.cover.name}: the cover must be a JPG")
    if PLACEHOLDER_RE.search(post.caption):
        probs.append(f"caption still has a placeholder: {PLACEHOLDER_RE.search(post.caption).group(0)}")
    if post.kind == "carousel" and not 2 <= len(post.files) <= 10:
        probs.append("a carousel needs 2 to 10 files")
    if post.kind != "story":
        if len(post.caption) > 2200:
            probs.append(f"caption is {len(post.caption)} characters (max 2200)")
        if len(re.findall(r"(?<!\w)#\w+", post.caption)) > 30:
            probs.append("more than 30 hashtags")
        if len(re.findall(r"(?<!\w)@[\w.]+", post.caption)) > 20:
            probs.append("more than 20 @mentions")
    return probs


# ---------------------------------------------------------------- state & secrets

def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8") or "{}")
    return {}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")


def load_secrets() -> dict:
    try:
        return json.loads(os.environ.get("ALL_SECRETS") or "{}")
    except ValueError:
        return {}


def token_for(secrets: dict, name: str) -> str:
    return (secrets.get(name) or os.environ.get(name) or "").strip()


# ---------------------------------------------------------------- Instagram API

class ApiError(Exception):
    pass


def describe_error(status: int, payload: str) -> tuple[str, bool]:
    try:
        body = json.loads(payload)
    except ValueError:
        return (payload.strip()[:300] or "no details"), status >= 500
    err = body.get("error") if isinstance(body, dict) else None
    if not isinstance(err, dict):
        return json.dumps(body)[:300], status >= 500
    msg = err.get("error_user_msg") or err.get("message") or "unknown error"
    code, sub = err.get("code"), err.get("error_subcode")
    msg += f" (code {code}{'/' + str(sub) if sub else ''})"
    if code == 190:
        msg += ": the token has expired or is invalid. Generate a new one and update the GitHub secret."
    return msg, bool(err.get("is_transient")) or status >= 500 or code in (1, 2)


def http(method: str, url: str, params: dict | None = None, data=None,
         headers: dict | None = None, timeout: int = 120) -> dict:
    if params:
        url = f"{url}?{parse.urlencode(params)}"
    hdrs = dict(headers or {})
    body = None
    if isinstance(data, (bytes, bytearray)):
        body = bytes(data)
    elif data is not None:
        body = parse.urlencode(data).encode()
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"
    for attempt in range(3):
        req = request.Request(url, data=body, method=method, headers=hdrs)
        try:
            with request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", "replace")
            return json.loads(raw) if raw.strip() else {}
        except error.HTTPError as e:
            msg, transient = describe_error(e.code, e.read().decode("utf-8", "replace"))
            if transient and attempt < 2:
                time.sleep(10 * (attempt + 1))
                continue
            raise ApiError(f"HTTP {e.code}: {msg}") from None
        except (error.URLError, TimeoutError, ConnectionError) as e:
            if attempt < 2:
                time.sleep(10 * (attempt + 1))
                continue
            raise ApiError(f"network error: {e}") from None
    raise ApiError("unreachable")


class Account:
    def __init__(self, token: str, ig_user_id: str = "", expected_username: str = ""):
        self.token = token
        if is_facebook_token(token):
            # Unified login / system-user token: Facebook Graph, needs the IG professional account ID.
            self.base = FB_GRAPH
            self.user_id = (ig_user_id or "").strip() or self._find_ig_user(expected_username)
            info = self.get(self.user_id, fields="id,username")
            self.username = info.get("username", "")
        else:
            # Instagram login token (IGAA...): Instagram Graph.
            self.base = GRAPH
            me = self.get("me", fields="user_id,username")
            self.user_id = str(me.get("user_id") or me["id"])
            self.username = me.get("username", "")

    def _find_ig_user(self, expected: str) -> str:
        found = list_ig_accounts(self.token)
        if expected:
            found = [a for a in found if a[1].lower() == expected.lower()] or found
        if len(found) == 1:
            return found[0][0]
        names = ", ".join(f"@{u} ({i})" for i, u in found) or "none"
        raise ApiError(f"could not pick the Instagram account from the token (found: {names}). "
                       "Set ig_user_id in project.json; 'autopost.py whoami' shows it.")

    def get(self, path: str, **params) -> dict:
        return http("GET", f"{self.base}/{path}", params={**params, "access_token": self.token})

    def post(self, path: str, **data) -> dict:
        return http("POST", f"{self.base}/{path}", data={**data, "access_token": self.token})


def is_facebook_token(token: str) -> bool:
    return token.startswith("EAA")


def list_ig_accounts(token: str) -> list[tuple[str, str]]:
    """Instagram professional accounts a Facebook-type token can reach, as (ig_user_id, username)."""
    found: dict[str, str] = {}
    errors: list[str] = []
    # Accounts linked to a Facebook Page the token can see.
    try:
        res = http("GET", f"{FB_GRAPH}/me/accounts",
                   params={"fields": "name,instagram_business_account{id,username}", "limit": "100",
                           "access_token": token})
        for page in res.get("data", []):
            ig = page.get("instagram_business_account")
            if ig:
                found[str(ig["id"])] = ig.get("username", "")
    except ApiError as e:
        errors.append(str(e))
    # Accounts shared with a Unified login (system user) token. These need no Page.
    for base in dict.fromkeys((FB_GRAPH, "https://graph.facebook.com/v27.0")):
        try:
            res = http("GET", f"{base}/me/assigned_instagram_accounts",
                       params={"fields": "id,username", "limit": "100", "access_token": token})
        except ApiError as e:
            errors.append(str(e))
            continue
        for ig in res.get("data", []):
            if ig.get("id"):
                found[str(ig["id"])] = ig.get("username", "")
        break
    if not found and errors:
        raise ApiError("; ".join(dict.fromkeys(errors)))
    return list(found.items())


def norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", text or "")).strip()


def recent_posts(acct: Account) -> dict[str, dict]:
    res = acct.get(f"{acct.user_id}/media", fields="id,caption,permalink,timestamp", limit="30")
    return {norm(m["caption"]): m for m in res.get("data", []) if m.get("caption")}


def public_url(path: Path) -> str:
    rel = parse.quote(path.relative_to(ROOT).as_posix())
    base = os.environ.get("MEDIA_BASE_URL", "").rstrip("/")
    if base:
        url = f"{base}/{rel}"
    else:
        repo, sha = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_SHA")
        if not (repo and sha):
            raise RuntimeError("cannot build an image URL outside GitHub Actions: set MEDIA_BASE_URL")
        url = f"https://raw.githubusercontent.com/{repo}/{sha}/{rel}"
    try:
        with request.urlopen(request.Request(url, method="HEAD"), timeout=30) as r:
            ok = r.status == 200
    except (error.HTTPError, error.URLError):
        ok = False
    if not ok:
        raise RuntimeError(f"the image is not reachable at a public URL ({url}). Is the repo public?")
    return url


def upload_video(acct: Account, container: dict, path: Path) -> None:
    uri = container.get("uri") or f"https://rupload.facebook.com/ig-api-upload/{API_VERSION}/{container['id']}"
    data = path.read_bytes()
    res = http("POST", uri, data=data, timeout=600, headers={
        "Authorization": f"OAuth {acct.token}", "offset": "0", "file_size": str(len(data)),
    })
    if res.get("success") is False:
        raise ApiError(f"video upload failed: {res.get('message') or res}")


def video_container(acct: Account, path: Path, **fields) -> str:
    c = acct.post(f"{acct.user_id}/media", upload_type="resumable", **fields)
    upload_video(acct, c, path)
    return c["id"]


def image_container(acct: Account, path: Path, **fields) -> str:
    return acct.post(f"{acct.user_id}/media", image_url=public_url(path), **fields)["id"]


def wait_ready(acct: Account, container_id: str, timeout: int = 900) -> None:
    deadline = time.time() + timeout
    while True:
        st = acct.get(container_id, fields="status_code,status")
        code = st.get("status_code")
        if code in ("FINISHED", "PUBLISHED"):
            return
        if code in ("ERROR", "EXPIRED"):
            raise ApiError(f"Instagram could not process the media: {code} {st.get('status', '')}")
        if time.time() > deadline:
            raise ApiError("Instagram took too long to process the media")
        time.sleep(5)


def publish(acct: Account, post: Post) -> tuple[str, str]:
    first = post.files[0]
    if post.kind == "reel":
        extra = {"cover_url": public_url(post.cover)} if post.cover else {}
        cid = video_container(acct, first, media_type="REELS", caption=post.caption,
                              share_to_feed="true", **extra)
    elif post.kind == "image":
        cid = image_container(acct, first, caption=post.caption)
    elif post.kind == "story":
        cid = (video_container(acct, first, media_type="STORIES") if is_video(first)
               else image_container(acct, first, media_type="STORIES"))
    else:  # carousel
        children = [
            video_container(acct, f, media_type="VIDEO", is_carousel_item="true") if is_video(f)
            else image_container(acct, f, is_carousel_item="true")
            for f in post.files
        ]
        for child in children:
            wait_ready(acct, child)
        cid = acct.post(f"{acct.user_id}/media", media_type="CAROUSEL",
                        children=",".join(children), caption=post.caption)["id"]
    wait_ready(acct, cid)
    media_id = acct.post(f"{acct.user_id}/media_publish", creation_id=cid)["id"]
    try:
        link = acct.get(media_id, fields="permalink").get("permalink", "")
    except ApiError:
        link = ""
    return media_id, link


# ---------------------------------------------------------------- commands

def now_utc(args) -> datetime:
    if getattr(args, "now", None):
        t = datetime.fromisoformat(args.now)
        return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    return datetime.now(timezone.utc)


def cmd_check(args) -> int:
    projects = load_projects(args.project)
    if not projects:
        fail("no project found in projects/")
        return 1
    errors = 0
    for proj in projects:
        log(f"\n== {proj.name}: {len(proj.posts)} posts ==")
        for p in proj.problems:
            fail(f"{proj.name}: {p}")
            errors += 1
        if not proj.cfg.get("token_secret"):
            fail(f"{proj.name}: token_secret is missing from project.json")
            errors += 1
        seen: set[str] = set()
        for post in proj.posts:
            if post.key in seen:
                fail(f"{post.key}: appears twice")
                errors += 1
            seen.add(post.key)
            for prob in validate(post):
                fail(f"{post.key}: {prob}")
                errors += 1
        if proj.posts:
            first = min(proj.posts, key=lambda p: p.when)
            last = max(proj.posts, key=lambda p: p.when)
            kinds = ", ".join(f"{n} {k}" for k, n in Counter(p.kind for p in proj.posts).items())
            log(f"   {first.when:%d %b %Y} -> {last.when:%d %b %Y}  ({kinds})")
    log("\nAll good." if not errors else f"\n{errors} problem(s) found.")
    return 1 if errors else 0


def cmd_upcoming(args) -> int:
    state, now = load_state(), now_utc(args)
    rows = []
    for proj in load_projects(args.project):
        for p in proj.posts:
            status = state.get(p.key, {}).get("status", "")
            if args.all or (status != "posted" and p.when >= now - GRACE):
                rows.append((p, status or "scheduled"))
    rows.sort(key=lambda r: r[0].when)
    for p, status in rows[: args.n]:
        log(f"{p.when:%a %d %b %Y %I:%M %p %Z}  {p.kind:<8} {status:<10} {p.key}  {p.title}")
    if not rows:
        log("Nothing upcoming.")
    return 0


def record_failure(state: dict, post: Post, msg: str) -> None:
    attempts = state.get(post.key, {}).get("attempts", 0) + 1
    gave_up = attempts >= MAX_ATTEMPTS
    state[post.key] = {
        "status": "failed" if gave_up else "retrying",
        "attempts": attempts,
        "error": msg[:500],
        "scheduled": post.when.isoformat(),
    }
    tail = "giving up; run it again with post_now" if gave_up else "will retry on the next run"
    fail(f"{post.key}: attempt {attempts}/{MAX_ATTEMPTS} failed: {msg} ({tail})")


def cmd_post(args) -> int:
    dry = args.dry_run or os.environ.get("DRY_RUN", "").lower() in ("1", "true")
    post_now = (args.post_now or os.environ.get("POST_NOW") or "").strip()
    now, state, secrets = now_utc(args), load_state(), load_secrets()
    projects = load_projects(args.project)
    problems, anything_due, found_post_now = 0, False, False
    if dry:
        log("DRY RUN: nothing will be posted and no state will be saved.\n")

    for proj in projects:
        due: list[Post] = []
        for p in sorted(proj.posts, key=lambda p: p.when):
            st = state.get(p.key, {})
            status = st.get("status")
            if post_now:
                if p.key == post_now:
                    found_post_now = True
                    if status == "posted":
                        warn(f"{p.key} is already posted: {st.get('permalink', '')}")
                    else:
                        due.append(p)
                continue
            if status in ("posted", "missed", "failed") or p.when > now:
                continue
            if now - p.when > GRACE:
                fail(f"{p.key} MISSED: it was due {p.when:%d %b %I:%M %p %Z}. Post it with post_now or by hand.")
                if not dry:
                    state[p.key] = {"status": "missed", "scheduled": p.when.isoformat()}
                problems += 1
                continue
            due.append(p)
        if not due:
            continue
        anything_due = True

        def account_problem(msg: str) -> None:
            # Counts as a failed attempt for every due post, so a broken token
            # stops after MAX_ATTEMPTS runs instead of failing every 15 minutes.
            fail(f"{proj.name}: {msg}")
            if not dry:
                for p in due:
                    record_failure(state, p, msg)

        token_name = proj.cfg.get("token_secret", "")
        token = token_for(secrets, token_name)
        if not token:
            if dry:
                for p in due:
                    log(f"WOULD POST (no token here, API not checked): {p.label()}")
                if IN_ACTIONS:
                    warn(f"{proj.name}: GitHub secret '{token_name}' not found, so the token was not checked")
                continue
            account_problem(f"GitHub secret '{token_name}' not found")
            problems += 1
            continue
        try:
            expected = proj.cfg.get("instagram_username", "").lstrip("@").lower()
            acct = Account(token, str(proj.cfg.get("ig_user_id", "")), expected)
            if expected and acct.username.lower() != expected:
                account_problem(f"the token belongs to @{acct.username} but project.json says @{expected}. Not posting.")
                problems += 1
                continue
            existing = recent_posts(acct)
            if dry or (is_facebook_token(token) and not str(proj.cfg.get("ig_user_id", "")).strip()):
                notice(f"{proj.name}: the token works for @{acct.username} (ig_user_id {acct.user_id})")
        except ApiError as e:
            account_problem(f"Instagram login failed: {e}")
            problems += 1
            continue

        for p in due:
            issues = validate(p)
            if issues:
                problems += 1
                if dry:
                    fail(f"{p.key}: {'; '.join(issues)}")
                else:
                    record_failure(state, p, "; ".join(issues))
                continue
            match = existing.get(norm(p.caption)) if p.kind != "story" else None
            if match:
                log(f"SKIP {p.label()}: already on Instagram {match.get('permalink', '')}")
                if not dry:
                    state[p.key] = {"status": "posted", "media_id": match["id"],
                                    "permalink": match.get("permalink", ""),
                                    "posted_at": match.get("timestamp", ""), "note": "found on Instagram"}
                continue
            if dry:
                log(f"WOULD POST to @{acct.username}: {p.label()}")
                continue
            log(f"Posting to @{acct.username}: {p.label()} ...")
            try:
                media_id, link = publish(acct, p)
            except (ApiError, RuntimeError, OSError) as e:
                problems += 1
                record_failure(state, p, str(e))
                save_state(state)
                continue
            state[p.key] = {"status": "posted", "media_id": media_id, "permalink": link,
                            "posted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                            "scheduled": p.when.isoformat()}
            save_state(state)
            log(f"POSTED {p.label()}: {link}")
            summary(f"- Posted **{p.key}** to @{acct.username}: {link}")

    if post_now and not found_post_now:
        fail(f"post_now: no post with key '{post_now}'. Run 'upcoming --all' to see the keys.")
        problems += 1
    if not anything_due and not post_now:
        upcoming = sorted((p for proj in projects for p in proj.posts
                           if p.when > now and state.get(p.key, {}).get("status") != "posted"),
                          key=lambda p: p.when)
        nxt = f"next: {upcoming[0].label()} at {upcoming[0].when:%d %b %I:%M %p %Z}" if upcoming else "no more posts scheduled"
        log(f"Nothing due right now ({nxt}).")
    if not dry:
        save_state(state)
    return 1 if problems else 0


def cmd_refresh(args) -> int:
    secrets = load_secrets()
    pat, repo = os.environ.get("GH_PAT", ""), os.environ.get("GITHUB_REPOSITORY", "")
    names = sorted({p.cfg["token_secret"] for p in load_projects(args.project) if p.cfg.get("token_secret")})
    problems = 0
    for name in names:
        token = token_for(secrets, name)
        if not token:
            fail(f"secret {name} not found")
            problems += 1
            continue
        if is_facebook_token(token):
            log(f"{name}: system-user token, it does not expire; nothing to refresh")
            continue
        try:
            res = http("GET", "https://graph.instagram.com/refresh_access_token",
                       params={"grant_type": "ig_refresh_token", "access_token": token})
        except ApiError as e:
            fail(f"{name}: refresh failed: {e}")
            problems += 1
            continue
        new = res.get("access_token", "")
        days = int(res.get("expires_in", 0)) // 86400
        if IN_ACTIONS and new:
            print(f"::add-mask::{new}", flush=True)
        if new and new != token:
            if not (pat and repo):
                fail(f"{name}: Instagram returned a new token but there is no GH_PAT secret to save it with")
                problems += 1
                continue
            try:
                subprocess.run(["gh", "secret", "set", name, "--repo", repo], input=new, text=True,
                               check=True, capture_output=True, env={**os.environ, "GH_TOKEN": pat})
            except subprocess.CalledProcessError as e:
                fail(f"{name}: could not save the new token: {e.stderr.strip()}")
                problems += 1
                continue
            log(f"{name}: new token saved, valid for {days} days")
        else:
            log(f"{name}: refreshed, valid for {days} days")
    return 1 if problems else 0


def cmd_whoami(args) -> int:
    token = os.environ.get("IG_TOKEN", "").strip()
    if not token:
        fail("set IG_TOKEN first (see README)")
        return 1
    try:
        if is_facebook_token(token):
            log("Token type: Facebook / system user (EAA...), does not expire")
            ids = sorted({str(p.cfg["ig_user_id"]) for p in load_projects() if p.cfg.get("ig_user_id")})
            ok = 0
            for ig_id in ids:
                for host in (FB_GRAPH, GRAPH):
                    try:
                        info = http("GET", f"{host}/{ig_id}", params={"fields": "id,username",
                                                                      "access_token": token})
                        log(f"  @{info.get('username', '?')}  ig_user_id = {ig_id}  (via {host.split('/')[2]})")
                        ok += 1
                        break
                    except ApiError as e:
                        log(f"  {ig_id} via {host.split('/')[2]}: {e}")
            if not ok:
                for ig_id, username in list_ig_accounts(token):
                    log(f"  @{username}  ig_user_id = {ig_id}  (via Facebook Page)")
                    ok += 1
            if not ok:
                fail("this token cannot read the Instagram account")
                return 1
            # Can it list media? Publishing uses the same access.
            for ig_id in ids:
                try:
                    http("GET", f"{FB_GRAPH}/{ig_id}/media", params={"fields": "id", "limit": "1",
                                                                     "access_token": token})
                    log(f"  media access OK for {ig_id}")
                except ApiError as e:
                    log(f"  media access for {ig_id}: {e}")
        else:
            acct = Account(token)
            log("Token type: Instagram login (IGAA...), expires after 60 days")
            log(f"  @{acct.username}  ig_user_id = {acct.user_id}")
    except ApiError as e:
        fail(str(e))
        return 1
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Instagram auto-poster")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name: str, func, help_text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--project", help="only this project folder")
        p.set_defaults(func=func)
        return p

    add("check", cmd_check, "validate captions and media")
    up = add("upcoming", cmd_upcoming, "list the next posts")
    up.add_argument("-n", type=int, default=15, help="how many to show")
    up.add_argument("--all", action="store_true", help="include past and posted ones")
    up.add_argument("--now", help=argparse.SUPPRESS)
    po = add("post", cmd_post, "publish whatever is due")
    po.add_argument("--dry-run", action="store_true", help="show what would be posted, post nothing")
    po.add_argument("--post-now", help="post this one key right away, ignoring its time")
    po.add_argument("--now", help=argparse.SUPPRESS)
    add("refresh-tokens", cmd_refresh, "refresh the Instagram access tokens")
    who = sub.add_parser("whoami", help="show which Instagram account a token posts to (reads IG_TOKEN)")
    who.set_defaults(func=cmd_whoami)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
