#!/usr/bin/env python3
"""
fed_digest.py

Standalone daily digest of trending Mastodon hashtags.
NOT connected to r2g - separate script, separate schedule, only reuses
the same Gmail SMTP credentials pattern.

What it does:
  1. Polls the public /api/v1/trends/tags endpoint on a set of "at-large"
     instances and on a home instance (beige.party), separately.
  2. Filters out a denylist of recurring/generic tags.
  3. For each surviving tag, pulls that tag's public timeline and picks
     the top N posts by (favourites + reblogs). A tag is skipped
     entirely - backfilled by the next-ranked candidate - if every one
     of its sampled posts is in a non-native language.
  4. Emails an HTML digest with subject prefix [FED], styled to loosely
     resemble a Mastodon timeline (avatar, name, timestamp, body, stats).
  5. Appends a "recurring tags" section at the bottom, built from a local
     JSON log this script maintains across runs, so topics that show up
     over and over are visible for you to manually add to the denylist.

Use counts reported are for the last FULL UTC calendar day (history[1]
in Mastodon's trends response), not the still-accumulating current day
(history[0]). This makes the numbers stable regardless of what time the
script happens to run.

RUNNING IT:
  - Double-click (or run from a terminal): prints progress as it goes,
    and pauses at the end so you can read the output before the window
    closes.
  - Run via Task Scheduler ("Run whether user is logged on or not"):
    runs silently, no window, no pause - it just sends the email and exits.

Requires: requests, python-dotenv (both pip installable)
Expects a .env file with GMAIL_ADDRESS and GMAIL_APP_PASSWORD - same
keys r2g.py uses. Point DOTENV_PATH below at r2g's existing .env, or
give this script its own.
"""

import html
import json
import os
import re
import smtplib
import ssl
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo
import base64
from io import BytesIO
from PIL import Image, ImageFilter, ImageOps

import requests
from dotenv import load_dotenv

# Local timezone for displaying post timestamps. Uses the IANA database -
# on Windows this needs the `tzdata` package: pip install tzdata
LOCAL_TZ = ZoneInfo("America/New_York")

# -------------------------------
# Config - edit these
# -------------------------------

# Resolved relative to this script's own folder, not the current working
# directory - Task Scheduler doesn't set cwd to the script's folder unless
# "Start in" is explicitly configured, so a plain ".env" could go missing.
DOTENV_PATH = Path(__file__).parent / ".env"

AT_LARGE_INSTANCES = [
    "mastodon.social",
    "hachyderm.io",
    "fosstodon.org",
    "mstdn.social",
    "mas.to",
    "mastodon.online",
    "infosec.exchange",
    "universeodon.com",
    "techhub.social",
    "journa.host",
]

HOME_INSTANCE = "beige.party"

TAGS_PER_GROUP = 5
POSTS_PER_TAG = 3
STATUSES_PER_GROUP = 5
LINKS_PER_GROUP = 5
BODY_CHAR_LIMIT = 700

INCLUDE_LEGACY_TAG_SECTIONS = (
    False  # detailed tag+sample-posts sections - flip True to bring back
)

DENYLIST = {
    "caturday",
    "throwbackthursday",
    "tbt",
    "wanderlustwednesday",
    "selfiesunday",
    "fediverse",
    # musicmonday intentionally NOT included - kept on request
}

SUBJECT_PREFIX = "[FED]"

LOG_PATH = Path(__file__).parent / "fed_digest_tag_log.json"
RECURRING_WINDOW_DAYS = 365
RECURRING_TOP_N = 10

REQUEST_TIMEOUT = 15
ERROR_LOG_PATH = Path(__file__).parent / "fed_digest_error.log"
# Built at runtime in main() from GMAIL_ADDRESS in .env, so a real
# contact address never gets hardcoded into source that goes to GitHub.
USER_AGENT = "fed-digest-script/1.0"

# Language codes that should NOT get a "(lang: xx)" flag.
NATIVE_LANGUAGES = {"en", None}

# How many seconds to wait at the end of an interactive run before the
# window auto-closes (ignored during a silent/Task Scheduler run).
AUTOCLOSE_SECONDS = 5


# -------------------------------
# Console behavior: visible + logging when double-clicked,
# silent when run headless via Task Scheduler.
# -------------------------------


def is_interactive():
    try:
        return sys.stdout.isatty()
    except Exception:
        return False


def log(msg):
    """Print progress - a no-op effectively when there's no console
    attached (Task Scheduler headless run), harmless either way."""
    print(msg, flush=True)


def pause_before_exit(seconds=AUTOCLOSE_SECONDS):
    if not is_interactive():
        return
    print(
        f"\nDone. This window closes automatically in {seconds} seconds - press Enter to keep it open instead."
    )
    try:
        import msvcrt

        start = time.time()
        keep_open = False
        while time.time() - start < seconds:
            if msvcrt.kbhit():
                msvcrt.getch()
                keep_open = True
                break
            time.sleep(0.1)
        if keep_open:
            input("Window will stay open. Press Enter again to close.")
    except ImportError:
        # Not on Windows - fall back to a plain blocking prompt.
        try:
            input("Press Enter to close...")
        except EOFError:
            pass


# -------------------------------
# Trend fetching
# -------------------------------


def request_with_retry(url, params, retries=1, backoff_seconds=2):
    """GET with one retry on timeout/connection failure. Returns the
    response, or raises the last exception if all attempts fail."""
    last_exc = None
    for attempt in range(retries + 1):
        try:
            resp = requests.get(
                url,
                params=params,
                headers={"User-Agent": USER_AGENT},
                timeout=REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            return resp
        except requests.RequestException as e:
            last_exc = e
            if attempt < retries:
                time.sleep(backoff_seconds)
    raise last_exc


def fetch_trending_tags(instance, limit=20):
    url = f"https://{instance}/api/v1/trends/tags"
    log(f"Fetching trending tags from {instance}...")
    try:
        resp = request_with_retry(url, {"limit": limit})
        return resp.json()
    except requests.RequestException as e:
        log(f"  [warn] failed: {e}")
        return []


def fetch_trending_statuses(instance, limit=20):
    url = f"https://{instance}/api/v1/trends/statuses"
    log(f"Fetching trending statuses from {instance}...")
    try:
        resp = request_with_retry(url, {"limit": limit})
        return resp.json()
    except requests.RequestException as e:
        log(f"  [warn] failed: {e}")
        return []


def fetch_link_timeline(instance, url, limit=10):
    """Requires Mastodon 4.3+ (GET /api/v1/timelines/link). Returns [] on
    any failure - including a 404 from an older instance - so a link
    still renders with no attributed posters rather than failing."""
    api_url = f"https://{instance}/api/v1/timelines/link"
    try:
        resp = request_with_retry(api_url, {"url": url, "limit": limit})
        return resp.json()
    except requests.RequestException as e:
        log(f"    [warn] link timeline fetch failed for {url}: {e}")
        return []


def top_linkers_for(link, instance, limit=3):
    statuses = fetch_link_timeline(instance, link.get("url", ""))
    return sorted(
        statuses,
        key=lambda s: s.get("favourites_count", 0) + s.get("reblogs_count", 0),
        reverse=True,
    )[:limit]


def fetch_trending_links(instance, limit=20):
    url = f"https://{instance}/api/v1/trends/links"
    log(f"Fetching trending links from {instance}...")
    try:
        resp = request_with_retry(url, {"limit": limit})
        return resp.json()
    except requests.RequestException as e:
        log(f"  [warn] failed: {e}")
        return []


def apply_denylist(tags):
    return [t for t in tags if t.get("name", "").lower() not in DENYLIST]


def _yesterday_bucket(tag):
    """The last FULL UTC day (index 1), not the still-accumulating
    current day (index 0)."""
    history = tag.get("history") or []
    if len(history) > 1:
        return history[1]
    if history:
        return history[0]
    return {"uses": 0}


def _yesterday_uses(tag):
    try:
        return int(_yesterday_bucket(tag).get("uses", 0))
    except (ValueError, TypeError):
        return 0


def merge_at_large(instance_list, limit=20):
    """Returns (merged_ranked, per_instance_ranked). merged_ranked pools
    all instances into one ranked list (the "Trending at-large" section).
    per_instance_ranked maps each instance to its own denylist-filtered
    top TAGS_PER_GROUP tags - name-only, for the TOC breakout. Each merged
    tag also keeps a by_instance usage breakdown so the hashtag footer can
    link "Overall" tags back to whichever instance actually drove them."""
    merged = {}
    per_instance_ranked = {}
    for instance in instance_list:
        tags = apply_denylist(fetch_trending_tags(instance, limit=limit))
        for tag in tags:
            tag["uses"] = _yesterday_uses(tag)
        per_instance_ranked[instance] = sorted(
            tags, key=lambda t: t["uses"], reverse=True
        )[:TAGS_PER_GROUP]

        for tag in tags:
            name_key = tag.get("name", "").lower()
            if not name_key:
                continue
            if name_key in merged:
                merged[name_key]["uses"] += tag["uses"]
                merged[name_key]["by_instance"][instance] = tag["uses"]
            else:
                merged[name_key] = {
                    "name": tag.get("name"),
                    "uses": tag["uses"],
                    "by_instance": {instance: tag["uses"]},
                }
    ranked = sorted(merged.values(), key=lambda t: t["uses"], reverse=True)
    log(f"  merged {len(ranked)} unique tags across {len(instance_list)} instances")
    return ranked, per_instance_ranked


# -------------------------------
# Trending statuses & links (at-large merge + home)
# -------------------------------


def merge_at_large_statuses(instance_list, limit=20):
    """Pools trending statuses across instances, dedup'd by URI, ranked
    by favs+boosts. No use-count history on Status objects (unlike tags
    and links), so engagement score is the only ranking signal."""
    pool = {}
    for instance in instance_list:
        for s in fetch_trending_statuses(instance, limit=limit):
            key = s.get("uri") or s.get("url") or s.get("id")
            if not key:
                continue
            score = s.get("favourites_count", 0) + s.get("reblogs_count", 0)
            if key not in pool or score > pool[key][0]:
                pool[key] = (score, s)
    ranked = sorted(pool.values(), key=lambda p: p[0], reverse=True)
    return [s for _, s in ranked[:STATUSES_PER_GROUP]]


def merge_at_large_links(instance_list, limit=20):
    """Same pooling approach as merge_at_large for tags - links carry a
    "history" field with the same day/uses shape, so reuse _yesterday_uses.
    Also tracks by_instance so a linked article can be queried against
    whichever instance actually drove its trending status."""
    merged = {}
    for instance in instance_list:
        for link in fetch_trending_links(instance, limit=limit):
            key = link.get("url")
            if not key:
                continue
            uses = _yesterday_uses(link)
            if key in merged:
                merged[key]["uses"] += uses
                merged[key]["by_instance"][instance] = (
                    merged[key]["by_instance"].get(instance, 0) + uses
                )
            else:
                entry = dict(link)
                entry["uses"] = uses
                entry["by_instance"] = {instance: uses}
                merged[key] = entry
    ranked = sorted(merged.values(), key=lambda l: l["uses"], reverse=True)
    return ranked[:LINKS_PER_GROUP]


def rank_statuses(statuses, limit):
    return sorted(
        statuses,
        key=lambda s: s.get("favourites_count", 0) + s.get("reblogs_count", 0),
        reverse=True,
    )[:limit]


def is_local_status(status):
    """Mastodon's own convention: "acct" is bare (no "@domain") for local
    accounts, "user@domain" for remote ones - reliable when queried
    directly against the home instance's own trends endpoint."""
    return "@" not in (status.get("account") or {}).get("acct", "")


# -------------------------------
# Post sampling
# -------------------------------


def utc_day_bounds():
    """Returns (start_of_yesterday, start_of_today) in UTC - the exact
    window that history[1]'s use-count covers, so post sampling can be
    bounded to match instead of drifting to "whatever's newest right now"."""
    now = datetime.now(timezone.utc)
    start_of_today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start_of_yesterday = start_of_today - timedelta(days=1)
    return start_of_yesterday, start_of_today


def snowflake_id_for_utc(dt):
    """Approximate a Mastodon status ID for a given UTC datetime, usable
    as a min_id/max_id bound on timeline queries. Mastodon IDs encode a
    millisecond timestamp in the high bits."""
    ms = int(dt.timestamp() * 1000)
    return str(ms << 16)


def fetch_top_posts_for_tag(
    instance, hashtag, since_dt, before_dt, limit=3, pool_size=40
):
    """Pull candidate posts bounded to [since_dt, before_dt) - the same
    UTC day the reported use-count covers - then rank by engagement.
    Without this bound, "top posts" ends up meaning "whatever's most
    recently posted," which hasn't had time to accumulate favs/boosts."""
    url = f"https://{instance}/api/v1/timelines/tag/{hashtag}"
    log(f"  fetching posts for #{hashtag}...")
    params = {
        "limit": pool_size,
        "min_id": snowflake_id_for_utc(since_dt),
        "max_id": snowflake_id_for_utc(before_dt),
    }
    try:
        resp = request_with_retry(url, params)
        posts = resp.json()
    except requests.RequestException as e:
        log(f"    [warn] failed: {e}")
        return []

    def score(post):
        return post.get("favourites_count", 0) + post.get("reblogs_count", 0)

    return sorted(posts, key=score, reverse=True)[:limit]


def all_posts_non_english(posts):
    """True only when there's at least one sampled post and every post's
    language falls outside NATIVE_LANGUAGES. A tag with zero sampled
    posts is NOT considered here - that's the separate "no sample posts
    available" case (fetch failure or an empty timeline window), which
    stays included rather than being treated as a language skip."""
    if not posts:
        return False
    return all(p.get("language") not in NATIVE_LANGUAGES for p in posts)


def select_tags_with_posts(
    candidates, instance_for_posts, since_dt, before_dt, target_count
):
    """Walks ranked candidate tags in order, fetching each one's sample
    posts up front (rather than at render time) so a tag that turns out
    to be all-non-English can be skipped and backfilled by the
    next-ranked candidate, instead of just being flagged after the fact.
    Returns up to target_count (tag, posts) pairs, in rank order."""
    selected = []
    for tag in candidates:
        if len(selected) >= target_count:
            break
        posts = fetch_top_posts_for_tag(
            instance_for_posts, tag["name"], since_dt, before_dt, limit=POSTS_PER_TAG
        )
        if all_posts_non_english(posts):
            log(f"  skipping #{tag['name']} (all sampled posts non-English)")
            continue
        selected.append((tag, posts))
    return selected


def clean_post_text(raw_html):
    """Mastodon status content is HTML. Convert to readable plain text:
    - </p> and <br> become real line breaks
    - remaining tags stripped
    - HTML entities (&#39; etc) decoded, not left as literal text
    """
    text = raw_html or ""
    text = re.sub(r"</p\s*>", "\n\n", text)
    text = re.sub(r"<br\s*/?>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def format_timestamp(created_at):
    """Converts a post's UTC created_at into local (Muncie, IN) time."""
    if not created_at:
        return ""
    try:
        dt_utc = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        dt_local = dt_utc.astimezone(LOCAL_TZ)
        tz_abbr = dt_local.tzname()  # "EDT" or "EST", handled automatically
        hour_12 = dt_local.strftime("%I:%M %p").lstrip("0") or dt_local.strftime(
            "%I:%M %p"
        )
        return f"{dt_local.strftime('%b')} {dt_local.day}, {hour_12} {tz_abbr}"
    except Exception:
        return created_at


# -------------------------------
# Tag frequency log (recurring-tags footer)
# -------------------------------


def load_log():
    if LOG_PATH.exists():
        try:
            return json.loads(LOG_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            log(f"[warn] {LOG_PATH} unreadable, starting fresh")
    return {}


def save_log(log_data):
    """Atomic write: write to a temp file, then rename over the real
    path. Rename is atomic on Windows, so a crash mid-write can't leave
    a truncated/corrupt JSON log."""
    tmp_path = LOG_PATH.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(log_data, indent=2), encoding="utf-8")
    tmp_path.replace(LOG_PATH)


def record_tags(log_data, tag_names):
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for name in tag_names:
        key = name.lower()
        log_data.setdefault(key, {"display": name, "dates": []})
        if today not in log_data[key]["dates"]:
            log_data[key]["dates"].append(today)
    return log_data


def prune_log(log_data, window_days=RECURRING_WINDOW_DAYS):
    """Drop dates older than the retention window, and drop any tag key
    left with no remaining dates. Without this, fed_digest_tag_log.json
    grows forever - every one-off trending tag adds a permanent key
    that nothing ever removes, even long after it's aged out of the
    recurring summary."""
    cutoff = datetime.now(timezone.utc).date()
    pruned = {}
    for key, entry in log_data.items():
        recent_dates = [
            d
            for d in entry["dates"]
            if (cutoff - datetime.strptime(d, "%Y-%m-%d").date()).days <= window_days
        ]
        if recent_dates:
            pruned[key] = {"display": entry["display"], "dates": recent_dates}
    return pruned


def recurring_summary(
    log_data, window_days=RECURRING_WINDOW_DAYS, top_n=RECURRING_TOP_N
):
    cutoff = datetime.now(timezone.utc).date()
    counts = []
    for entry in log_data.values():
        recent = [
            d
            for d in entry["dates"]
            if (cutoff - datetime.strptime(d, "%Y-%m-%d").date()).days <= window_days
        ]
        if recent:
            counts.append((entry["display"], len(recent)))
    counts.sort(key=lambda c: c[1], reverse=True)
    return counts[:top_n]


# -------------------------------
# HTML email assembly - all styles INLINE (Gmail strips <head><style>
# in some rendering contexts, which is why backgrounds/widths went
# missing before).
# -------------------------------

S_BODY = "font-family:'Atkinson Hyperlegible',-apple-system,Segoe UI,Helvetica,Arial,sans-serif;background:#123524;color:#F0EBE0;max-width:680px;margin:0 auto;padding:24px 16px;"
S_H1 = "font-family:'Bricolage Grotesque',-apple-system,Segoe UI,Helvetica,Arial,sans-serif;font-size:24px;font-weight:bold;margin:0 0 2px 0;color:#F0EBE0;border-bottom:2px solid #FF8C42;padding-bottom:8px;"
S_SUBHEAD = "color:#B8AFA0;font-size:12px;margin:8px 0;"
S_H2 = "font-family:'Bricolage Grotesque',-apple-system,Segoe UI,Helvetica,Arial,sans-serif;font-size:17px;font-weight:bold;text-transform:uppercase;letter-spacing:0.06em;color:#F0EBE0;border-bottom:3px solid #FF8C42;padding-bottom:6px;margin-top:40px;"
S_TAGBOX = "border:1px solid #2F5B3E;border-radius:8px;padding:12px 16px;margin:22px 0;background:#1A4A30;"
S_TAGNAME = "font-family:'Bricolage Grotesque',-apple-system,Segoe UI,Helvetica,Arial,sans-serif;font-weight:bold;font-size:15px;color:#FF8C42;"
S_META = "color:#B8AFA0;font-size:12px;"
S_TAGLINK = "font-size:12px;color:#FF8C42;margin-top:6px;text-align:right;"
S_EMPTY = "color:#8C8577;font-style:italic;font-size:13px;"
S_SEPARATOR = "border:none;border-top:1px solid #2F5B3E;margin:10px 0;"
S_POST_SEPARATOR = "border:none;border-top:1px dashed #3E6B4E;margin:10px 0 0 0;"
S_TOPICBOX = "border:1px solid #3E6B4E;border-left:3px solid #FF8C42;border-radius:8px;padding:10px 14px;margin-bottom:16px;"
S_LINKER_SEPARATOR = "border:none;border-top:1px dotted #5C7C6C;margin:10px 0;"
S_POSTCARD = "padding-top:8px;margin-top:0;"
S_POSTCARD_FIRST = "padding-top:0;margin-top:0;"
S_NAME = "font-weight:bold;font-size:13px;color:#F0EBE0;display:block;"
S_HANDLE = "color:#B8AFA0;font-size:12px;display:block;margin:2px 0;"
S_TIME = (
    "color:#8C8577;font-size:11px;font-style:italic;display:block;margin-bottom:8px;"
)
S_POSTBODY = "font-size:13px;line-height:1.4;margin:6px 0;max-width:65ch;overflow-wrap:break-word;white-space:normal;color:#F0EBE0;"
S_POSTIMG = "display:block;width:100%;max-width:480px;height:auto;border-radius:6px;margin:6px 0;"
S_LANG = "color:#8C8577;font-style:italic;font-size:11px;"
S_FOOTER_LEFT = "font-size:12px;color:#B8AFA0;text-align:left;vertical-align:middle;"
S_FOOTER_CENTER = "font-size:12px;text-align:center;vertical-align:middle;"
S_LINK = "color:#FF8C42;text-decoration:none;"
S_RECURRING = "background:#1A4A30;border:1px solid #2F5B3E;border-radius:8px;padding:12px 16px;margin-top:28px;font-size:13px;color:#B8AFA0;"
S_MIXED_SEPARATOR = "border:none;border-top:2px solid #FF8C42;margin:16px 0;"
S_AVATAR = "border-radius:50%;vertical-align:middle;"
S_TOC = "font-size:13px;margin:6px 0 18px 0;color:#B8AFA0;"
S_TOC_LABEL = "font-weight:bold;color:#F0EBE0;"
S_TOC_LINK = "color:#FF8C42;text-decoration:none;"
S_LINKPROVIDER = (
    "color:#8C8577;font-size:11px;text-transform:uppercase;letter-spacing:0.04em;"
)
S_LINKTITLE = "font-weight:bold;font-size:14px;color:#FF8C42;text-decoration:none;display:block;margin:2px 0 4px 0;"


def first_image_url(post):
    """Returns the preview URL of the post's first image/gifv attachment,
    or None. Video/audio-only attachments are skipped - their preview_url
    doesn't represent visual content worth showing here."""
    for att in post.get("media_attachments", []) or []:
        if att.get("type") in ("image", "gifv") and att.get("preview_url"):
            return att["preview_url"]
    return None


def composite_blurred_image(img_url, width=480, height=280, blur_radius=20, quality=75):
    """Downloads the source image once and bakes a blurred, cropped
    background with the same image, un-cropped, centered on top into one
    flat JPEG - as actual pixels, not CSS layering, since Gmail strips
    position, filter, and negative margins from inline styles (all three
    were tried, in that order). Returns a base64 data URI, or None on any
    failure so the caller can fall back to a plain image cleanly."""
    try:
        resp = requests.get(img_url, headers={"User-Agent": USER_AGENT}, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        source = Image.open(BytesIO(resp.content)).convert("RGB")
    except Exception as e:
        log(f"    [warn] image composite failed for {img_url}: {e}")
        return None

    bg = ImageOps.fit(source, (width, height), method=Image.LANCZOS)
    bg = bg.filter(ImageFilter.GaussianBlur(blur_radius))

    fg = source.copy()
    fg.thumbnail((width, height), Image.LANCZOS)
    offset = ((width - fg.width) // 2, (height - fg.height) // 2)
    bg.paste(fg, offset)

    buf = BytesIO()
    bg.save(buf, format="JPEG", quality=quality)
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"


def blurred_image_html(img_url, width=480, height=280):
    data_uri = composite_blurred_image(img_url, width, height)
    src = data_uri or html.escape(img_url)
    return f'<img src="{src}" width="{width}" height="{height}" style="{S_POSTIMG}" alt="">'


def post_card_html(post, home_instance, first=False, show_image=True):
    account = post.get("account", {}) or {}
    display_name = html.escape(
        account.get("display_name") or account.get("username") or "unknown"
    )
    acct = html.escape(account.get("acct", "unknown"))
    timestamp = format_timestamp(post.get("created_at", ""))
    favs = post.get("favourites_count", 0)
    boosts = post.get("reblogs_count", 0)
    lang = post.get("language")

    lang_html = ""
    if lang not in NATIVE_LANGUAGES:
        lang_html = f'<div style="{S_LANG}">lang: {html.escape(lang)}</div>'

    body_text = clean_post_text(post.get("content", ""))
    if len(body_text) > BODY_CHAR_LIMIT:
        body_text = body_text[:BODY_CHAR_LIMIT].rstrip() + "..."
    body_html = html.escape(body_text).replace("\n", "<br>")

    post_url = post.get("url") or post.get("uri") or ""
    interact_link = ""
    if post_url:
        interact_link = f"https://{home_instance}/authorize_interaction?uri={requests.utils.quote(post_url, safe='')}"

    img_url = first_image_url(post) if show_image else None
    image_html = ""
    if img_url:
        img_block = blurred_image_html(img_url)
        image_html = (
            f'<a href="{html.escape(interact_link)}" style="display:block;">{img_block}</a>'
            if interact_link
            else img_block
        )

    card_style = S_POSTCARD_FIRST if first else S_POSTCARD
    interact_cell = (
        f'<a href="{html.escape(interact_link)}" style="{S_LINK}">Open &amp; interact &#8599;</a>'
        if interact_link
        else ""
    )

    return f"""<div style="{card_style}">
<div style="{S_NAME}">{display_name}</div>
<div style="{S_HANDLE}">@{acct}</div>
<div style="{S_TIME}">{timestamp}</div>
{image_html}
<div style="{S_POSTBODY}">{body_html}</div>
{lang_html}
<table role="presentation" width="100%" style="border-collapse:collapse;margin-top:4px;">
<tr>
<td style="{S_FOOTER_LEFT}">{favs} favs &middot; {boosts} boosts</td>
<td style="{S_FOOTER_CENTER}">{interact_cell}</td>
<td style="width:20%;"></td>
</tr>
</table>
</div>"""


def link_card_html(link, home_instance, linkers, first=False):
    url = link.get("url", "")
    title = html.escape(link.get("title") or url)
    provider = link.get("provider_name") or urlparse(url).netloc
    description = clean_post_text(link.get("description") or "")
    if len(description) > 200:
        description = description[:200].rstrip() + "..."
    image_url = link.get("image")

    image_html = ""
    if image_url:
        image_html = f'<a href="{html.escape(url)}" style="display:block;">{blurred_image_html(image_url)}</a>'

    linkers_html = "".join(
        f'<hr style="{S_LINKER_SEPARATOR}">{post_card_html(s, home_instance, first=False, show_image=False)}'
        for s in linkers
    )

    card_style = S_POSTCARD_FIRST if first else S_POSTCARD
    return f"""<div style="{card_style}">
<div style="{S_LINKPROVIDER}">{html.escape(provider)}</div>
<a href="{html.escape(url)}" style="{S_LINKTITLE}">{title}</a>
{image_html}
<div style="{S_POSTBODY}">{html.escape(description)}</div>
{linkers_html}
</div>"""


def posts_section_html(statuses, home_instance, anchor_prefix):
    if not statuses:
        return f'<div style="{S_EMPTY}">(nothing available today)</div>'
    parts = []
    for i, s in enumerate(statuses):
        parts.append(
            f'<div id="{anchor_prefix}-status-{i}" style="{S_TOPICBOX}">'
            f"{post_card_html(s, home_instance, first=True)}</div>"
        )
    return "".join(parts)


def links_section_html(links, home_instance, anchor_prefix):
    if not links:
        return f'<div style="{S_EMPTY}">(nothing available today)</div>'
    parts = []
    for i, l in enumerate(links):
        parts.append(
            f'<div id="{anchor_prefix}-link-{i}" style="{S_TOPICBOX}">'
            f'{link_card_html(l, home_instance, l.get("linkers", []), first=True)}</div>'
        )
    return "".join(parts)


def render_section(title, body_html):
    return f'<div style="{S_H2}">{html.escape(title)}</div><div style="{S_TAGBOX}">{body_html}</div>'


def best_link_instances(tag):
    """Which instance(s) a merged/"Overall" tag should link out to: the
    instance(s) that contributed the most uses to it. Returns more than
    one entry only on an exact tie."""
    by_instance = tag.get("by_instance") or {}
    if not by_instance:
        return []
    max_uses = max(by_instance.values())
    return sorted(inst for inst, uses in by_instance.items() if uses == max_uses)


def tag_toc_link(tag, instances):
    """One tag, rendered as a link to its best-match instance - or as one
    link per tied instance, back to back, on an exact tie."""
    name = html.escape(tag["name"])
    if len(instances) <= 1:
        instance = instances[0] if instances else AT_LARGE_INSTANCES[0]
        return f'<a href="https://{instance}/tags/{tag["name"]}" style="{S_TOC_LINK}">#{name}</a>'
    return "".join(
        f'<a href="https://{inst}/tags/{tag["name"]}" style="{S_TOC_LINK}">#{name}</a>'
        for inst in instances
    )


def status_key(status):
    """Same identity logic merge_at_large_statuses already uses for dedup -
    factored out so the home-vs-at-large dedup below uses an identical key."""
    return status.get("uri") or status.get("url") or status.get("id")


def dedup_home_tags(home_ranked, at_large_pairs, limit):
    """Drops any home-instance tag that's already showing in the At-large
    line, then backfills from the rest of home_ranked so the footer still
    shows up to `limit` tags where possible."""
    at_large_names = {t["name"].lower() for t, _ in at_large_pairs}
    filtered = [t for t in home_ranked if t["name"].lower() not in at_large_names]
    return filtered[:limit]


def dedup_at_large_tags(at_large_ranked, at_large_per_instance):
    """One flat, deduped At-large tag list: merged/"Overall" top tags
    first (already usage-ranked), then any additional tags that only
    showed up in a single instance's own top list, in instance order.
    Returns (tag, link_instances) pairs so hashtag_list_html doesn't
    need to re-derive where each tag came from."""
    seen = set()
    pairs = []
    for tag in at_large_ranked[:TAGS_PER_GROUP]:
        key = tag["name"].lower()
        if key not in seen:
            seen.add(key)
            pairs.append((tag, best_link_instances(tag)))
    for instance in AT_LARGE_INSTANCES:
        for tag in at_large_per_instance.get(instance, []):
            key = tag["name"].lower()
            if key not in seen:
                seen.add(key)
                pairs.append((tag, [instance]))
    return pairs


def hashtag_list_html(label, tag_instance_pairs):
    if not tag_instance_pairs:
        return ""
    entries = [tag_toc_link(tag, instances) for tag, instances in tag_instance_pairs]
    joined = " &middot; ".join(entries)
    return f'<div style="{S_TOC}"><span style="{S_TOC_LABEL}">{html.escape(label)}:</span> {joined}</div>'


def render_hashtag_footer(home_tags, at_large_pairs):
    home_pairs = [(t, [HOME_INSTANCE]) for t in home_tags]
    home_line = hashtag_list_html(HOME_INSTANCE, home_pairs)
    at_large_line = hashtag_list_html("At-large", at_large_pairs)
    return f'<div style="{S_H2}">Trending hashtags</div>{home_line}{at_large_line}'


def tag_html(tag, posts, instance_for_posts, home_instance, anchor_id):
    name = tag["name"]
    uses = tag.get("uses")
    uses_html = (
        f' <span style="{S_META}">{uses} uses yesterday</span>'
        if uses is not None
        else ""
    )

    if posts:
        cards = []
        for i, p in enumerate(posts):
            if i > 0:
                cards.append(f'<hr style="{S_POST_SEPARATOR}">')
            cards.append(post_card_html(p, home_instance, first=(i == 0)))
        posts_html = "".join(cards)
    else:
        posts_html = f'<div style="{S_EMPTY}">(no sample posts available)</div>'

    separator = f'<hr style="{S_SEPARATOR}">'

    return (
        f'<div id="{anchor_id}" style="{S_TAGBOX}">'
        f'<span style="{S_TAGNAME}">#{html.escape(name)}</span>{uses_html}'
        f"{separator}"
        f"{posts_html}"
        f"{separator}"
        f'<div style="{S_TAGLINK}"><a href="https://{instance_for_posts}/tags/{name}" style="{S_LINK}">full tag feed &rarr;</a></div>'
        f"</div>"
    )


def render_group_section(
    title, selected, instance_for_posts, home_instance, anchor_prefix
):
    if not selected:
        body = f'<div style="{S_EMPTY}">(no tags survived filtering today)</div>'
    else:
        body = "".join(
            tag_html(
                tag, posts, instance_for_posts, home_instance, f"{anchor_prefix}-{i}"
            )
            for i, (tag, posts) in enumerate(selected)
        )
    return f'<div style="{S_H2}">{html.escape(title)}</div>{body}'


def build_digest_html(
    at_large_ranked,
    home_ranked,
    recurring,
    at_large_per_instance,
    at_large_statuses,
    at_large_links,
    home_talking_statuses,
    home_talking_links,
    home_actual_statuses,
):
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    at_large_posts_section = render_section(
        "Trending posts at-large",
        posts_section_html(at_large_statuses, HOME_INSTANCE, "atlarge-posts"),
    )
    at_large_links_section = render_section(
        "Trending links at-large",
        links_section_html(at_large_links, HOME_INSTANCE, "atlarge-links"),
    )
    home_posts_section = render_section(
        f"Trending posts on {HOME_INSTANCE}",
        posts_section_html(home_talking_statuses, HOME_INSTANCE, "home-posts"),
    )
    home_links_section = render_section(
        f"Trending links on {HOME_INSTANCE}",
        links_section_html(home_talking_links, HOME_INSTANCE, "home-links"),
    )
    home_actual_section = render_section(
        f"Actually on {HOME_INSTANCE}",
        posts_section_html(home_actual_statuses, HOME_INSTANCE, "home-actual"),
    )

    at_large_pairs = dedup_at_large_tags(at_large_ranked, at_large_per_instance)
    home_tags = dedup_home_tags(home_ranked, at_large_pairs, TAGS_PER_GROUP)
    hashtag_footer = render_hashtag_footer(home_tags, at_large_pairs)

    legacy_html = ""
    if INCLUDE_LEGACY_TAG_SECTIONS:
        since_dt, before_dt = utc_day_bounds()
        at_large_selected = select_tags_with_posts(
            at_large_ranked, AT_LARGE_INSTANCES[0], since_dt, before_dt, TAGS_PER_GROUP
        )
        at_large_names_lower = {t["name"].lower() for t, _ in at_large_selected}
        home_candidates_deduped = [
            t for t in home_ranked if t["name"].lower() not in at_large_names_lower
        ]
        home_selected = select_tags_with_posts(
            home_candidates_deduped, HOME_INSTANCE, since_dt, before_dt, TAGS_PER_GROUP
        )
        legacy_html = render_group_section(
            "Trending at-large",
            at_large_selected,
            AT_LARGE_INSTANCES[0],
            HOME_INSTANCE,
            "atlarge",
        ) + render_group_section(
            f"Trending on {HOME_INSTANCE}",
            home_selected,
            HOME_INSTANCE,
            HOME_INSTANCE,
            "home",
        )

    recurring_html = ""
    if recurring:
        items = "".join(
            f"<li>#{html.escape(n)} - appeared {c}x</li>" for n, c in recurring
        )
        recurring_html = (
            f'<div style="{S_RECURRING}"><strong>Recurring tags (last {RECURRING_WINDOW_DAYS} days):</strong> '
            f"candidates for your denylist.<ul>{items}</ul></div>"
        )

    doc = f"""<html><head><meta charset="utf-8"><meta name="color-scheme" content="dark"><meta name="supported-color-schemes" content="dark"></head><body style="{S_BODY}">
<div style="{S_H1}">Fediverse Trending Digest</div>
<div style="{S_SUBHEAD}">{date_str} &middot; use counts are for the last full UTC day</div>
{at_large_posts_section}
{at_large_links_section}
{home_posts_section}
{home_links_section}
{home_actual_section}
{hashtag_footer}
{legacy_html}
{recurring_html}
</body></html>"""

    included_names = [t["name"] for t in at_large_ranked[:TAGS_PER_GROUP]] + [
        t["name"] for t in home_ranked[:TAGS_PER_GROUP]
    ]
    return doc, included_names


# -------------------------------
# Send
# -------------------------------


def send_email(subject, html_body):
    load_dotenv(DOTENV_PATH)
    gmail_address = os.getenv("GMAIL_ADDRESS")
    gmail_app_password = os.getenv("GMAIL_APP_PASSWORD")

    if not gmail_address or not gmail_app_password:
        raise RuntimeError(
            "Missing GMAIL_ADDRESS or GMAIL_APP_PASSWORD - check DOTENV_PATH "
            f"({DOTENV_PATH}) points at a valid .env file."
        )

    msg = MIMEText(html_body, "html", "utf-8")
    msg["Subject"] = f"{SUBJECT_PREFIX} {subject}"
    msg["From"] = gmail_address
    msg["To"] = gmail_address

    log("Connecting to Gmail SMTP...")
    context = ssl.create_default_context()
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=context) as server:
        server.login(gmail_address, gmail_app_password)
        server.sendmail(gmail_address, [gmail_address], msg.as_string())
    log("Sent.")


# -------------------------------
# Main
# -------------------------------


def main():
    global USER_AGENT
    load_dotenv(DOTENV_PATH)
    contact = os.getenv("GMAIL_ADDRESS")
    if contact:
        USER_AGENT = f"fed-digest-script/1.0 (contact: {contact})"

    log("=== fed_digest.py starting ===")

    log("\n--- At-large trends ---")
    at_large_ranked, at_large_per_instance = merge_at_large(AT_LARGE_INSTANCES)
    log(f"Candidates: {', '.join(t['name'] for t in at_large_ranked) or '(none)'}")

    log(f"\n--- {HOME_INSTANCE} trends ---")
    home_ranked = fetch_trending_tags(HOME_INSTANCE)
    home_ranked = apply_denylist(home_ranked)
    for tag in home_ranked:
        tag["uses"] = _yesterday_uses(tag)
    home_ranked = sorted(home_ranked, key=lambda t: t["uses"], reverse=True)
    log(f"Candidates: {', '.join(t['name'] for t in home_ranked) or '(none)'}")

    log("\n--- At-large statuses & links ---")
    at_large_statuses = merge_at_large_statuses(AT_LARGE_INSTANCES)
    at_large_links = merge_at_large_links(AT_LARGE_INSTANCES)
    for link in at_large_links:
        sources = best_link_instances(link)
        source_instance = sources[0] if sources else AT_LARGE_INSTANCES[0]
        link["linkers"] = top_linkers_for(link, source_instance)

    log(f"\n--- {HOME_INSTANCE} statuses & links ---")
    home_status_candidates = fetch_trending_statuses(HOME_INSTANCE, limit=40)
    home_link_candidates = fetch_trending_links(HOME_INSTANCE, limit=40)
    for link in home_link_candidates:
        link["uses"] = _yesterday_uses(link)

    at_large_status_keys = {status_key(s) for s in at_large_statuses}
    home_status_candidates_deduped = [
        s for s in home_status_candidates if status_key(s) not in at_large_status_keys
    ]
    home_talking_statuses = rank_statuses(
        home_status_candidates_deduped, STATUSES_PER_GROUP
    )

    at_large_link_urls = {l.get("url") for l in at_large_links}
    home_link_candidates_deduped = [
        l for l in home_link_candidates if l.get("url") not in at_large_link_urls
    ]
    home_talking_links = sorted(
        home_link_candidates_deduped, key=lambda l: l["uses"], reverse=True
    )[:LINKS_PER_GROUP]
    for link in home_talking_links:
        link["linkers"] = top_linkers_for(link, HOME_INSTANCE)

    home_actual_statuses = rank_statuses(
        [s for s in home_status_candidates if is_local_status(s)], STATUSES_PER_GROUP
    )

    log(
        f"  {HOME_INSTANCE}: {len(home_talking_statuses)} talking-about statuses, "
        f"{len(home_actual_statuses)} local-only statuses"
    )

    log("\n--- Building digest ---")
    log_data = load_log()
    recurring = recurring_summary(log_data)
    html_body, included_names = build_digest_html(
        at_large_ranked,
        home_ranked,
        recurring,
        at_large_per_instance,
        at_large_statuses,
        at_large_links,
        home_talking_statuses,
        home_talking_links,
        home_actual_statuses,
    )

    log_data = record_tags(log_data, included_names)
    log_data = prune_log(log_data)
    save_log(log_data)

    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    log("\n--- Sending ---")
    send_email(f"Fediverse Trending Digest - {date_str}", html_body)

    log("\n=== Done ===")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        tb = traceback.format_exc()
        log("\n!!! ERROR !!!")
        print(tb)

        # Headless (Task Scheduler) runs have no visible console, so a
        # failure here would otherwise vanish silently. Write it to a
        # local log file and try to email a short failure notice.
        try:
            timestamp = datetime.now(timezone.utc).isoformat()
            with open(ERROR_LOG_PATH, "a", encoding="utf-8") as f:
                f.write(f"\n=== {timestamp} ===\n{tb}\n")
        except Exception as log_err:
            print(f"(also failed to write error log: {log_err})")

        try:
            send_email(
                "Fediverse Trending Digest - FAILED",
                f"<html><body><pre>{html.escape(tb)}</pre></body></html>",
            )
        except Exception as mail_err:
            print(f"(also failed to send failure email: {mail_err})")

    pause_before_exit()
