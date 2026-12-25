"""Publishes the digest as six Atom feeds in docs/, one item per post or link."""

import html
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlparse

import fed_digest as fd

OUT_DIR = Path(__file__).parent / "docs"
KEEP_DAYS = 14
ATOM = "http://www.w3.org/2005/Atom"
ET.register_namespace("", ATOM)


def add(parent, name, text=None, **attrs):
    element = ET.SubElement(parent, f"{{{ATOM}}}{name}", attrs)
    element.text = text
    return element


def write_feed(slug, title, items, now):
    """Merges today's items with the existing file. Items are (id, title, link, html)."""
    path = OUT_DIR / f"{slug}.xml"
    entries = {}
    if path.exists():
        for old in ET.parse(path).getroot().findall(f"{{{ATOM}}}entry"):
            entries[old.findtext(f"{{{ATOM}}}id")] = old

    stamp = now.isoformat(timespec="seconds")
    for item_id, item_title, link, body in items:
        if item_id in entries:
            entries[item_id].find(f"{{{ATOM}}}updated").text = stamp
            continue
        entry = ET.Element(f"{{{ATOM}}}entry")
        add(entry, "id", item_id)
        add(entry, "title", item_title)
        add(entry, "link", href=link)
        add(entry, "published", stamp)
        add(entry, "updated", stamp)
        add(entry, "content", body, type="html")
        entries[item_id] = entry

    cutoff = now - timedelta(days=KEEP_DAYS)
    feed = ET.Element(f"{{{ATOM}}}feed")
    add(feed, "id", f"urn:fed-digest:{slug}")
    add(feed, "title", title)
    add(feed, "updated", stamp)
    add(add(feed, "author"), "name", "fed-digest")
    for entry in entries.values():
        if datetime.fromisoformat(entry.findtext(f"{{{ATOM}}}updated")) >= cutoff:
            feed.append(entry)
    ET.ElementTree(feed).write(path, encoding="utf-8", xml_declaration=True)


def plain(text):
    """Drops custom emoji shortcodes such as :v_bi: and collapses spaces."""
    return " ".join(re.sub(r":[A-Za-z0-9_]+:", "", text or "").split())


def post_body(status, show_image=True):
    """Unstyled card: readers strip or mangle the email's inline styles."""
    text = fd.clean_post_text(status.get("content", ""))
    if len(text) > fd.BODY_CHAR_LIMIT:
        text = text[: fd.BODY_CHAR_LIMIT].rstrip() + "..."
    parts = [f"<p>{html.escape(p).replace(chr(10), '<br>')}</p>" for p in text.split("\n\n") if p]

    image = fd.first_image_url(status) if show_image else None
    if image:
        parts.append(f'<p><img src="{html.escape(image)}" alt=""></p>')

    stats = f"{status.get('favourites_count', 0)} favs · {status.get('reblogs_count', 0)} boosts"
    lang = status.get("language")
    if lang and lang not in fd.NATIVE_LANGUAGES:
        stats += f" · lang: {html.escape(lang)}"
    url = status.get("url") or status.get("uri") or ""
    if url:
        interact = f"https://{fd.HOME_INSTANCE}/authorize_interaction?uri={quote(url, safe='')}"
        stats += f' · <a href="{html.escape(interact)}">Open &amp; interact</a>'
    parts.append(f"<p><small>{stats}</small></p>")
    return "".join(parts)


def author(status):
    account = status.get("account") or {}
    name = plain(account.get("display_name")) or account.get("username") or "unknown"
    return name, account.get("acct") or "unknown"


def post_item(status):
    name, acct = author(status)
    text = plain(fd.clean_post_text(status.get("content", "")))
    short = text if len(text) <= 70 else text[:70].rsplit(" ", 1)[0] + "..."
    link = status.get("url") or status.get("uri") or ""
    byline = f"<p><small>@{html.escape(acct)} · {fd.format_timestamp(status.get('created_at', ''))}</small></p>"
    title = f"{name}: {short}" if short else name
    return fd.status_key(status), title, link, byline + post_body(status)


def link_item(link):
    url = link.get("url", "")
    provider = link.get("provider_name") or urlparse(url).netloc
    description = fd.clean_post_text(link.get("description") or "")
    if len(description) > 200:
        description = description[:200].rstrip() + "..."
    parts = [f"<p><small>{html.escape(provider)}</small></p>"]
    if link.get("image"):
        parts.append(f'<p><img src="{html.escape(link["image"])}" alt=""></p>')
    parts.append(f"<p>{html.escape(description)}</p>")
    for status in link.get("linkers", []):
        name, acct = author(status)
        parts.append(
            f"<blockquote><p><strong>{html.escape(name)}</strong> @{html.escape(acct)}</p>"
            f"{post_body(status, show_image=False)}</blockquote>"
        )
    return url, link.get("title") or url, url, "".join(parts)


def main():
    fd.USER_AGENT = "fed-digest-script/1.0"
    data = fd.collect()
    now = datetime.now(timezone.utc)

    feeds = [
        ("atlarge-posts", "Trending posts at-large", "at_large_statuses", post_item),
        ("atlarge-links", "Trending links at-large", "at_large_links", link_item),
        ("home-posts", f"Trending posts on {fd.HOME_INSTANCE}", "home_talking_statuses", post_item),
        ("home-links", f"Trending links on {fd.HOME_INSTANCE}", "home_talking_links", link_item),
        ("home-actual", f"Actually on {fd.HOME_INSTANCE}", "home_actual_statuses", post_item),
    ]
    if not any(data[key] for _, _, key, _ in feeds):
        raise RuntimeError("Every section came back empty; feeds left unchanged.")

    OUT_DIR.mkdir(exist_ok=True)
    for slug, title, key, build in feeds:
        write_feed(slug, title, [build(item) for item in data[key]], now)

    at_large = fd.dedup_at_large_tags(data["at_large_ranked"], data["at_large_per_instance"])
    home = fd.dedup_home_tags(data["home_ranked"], at_large, fd.TAGS_PER_GROUP)
    day = now.strftime("%Y-%m-%d")
    item = (
        f"urn:fed-digest:hashtags:{day}",
        f"Trending hashtags {day}",
        f"https://{fd.HOME_INSTANCE}/explore",
        fd.render_hashtag_footer(home, at_large),
    )
    write_feed("hashtags", "Trending hashtags", [item], now)


if __name__ == "__main__":
    main()