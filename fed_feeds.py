"""Publishes the digest as six Atom feeds in docs/, one item per post or link."""

import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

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


def post_item(status):
    account = status.get("account") or {}
    name = account.get("display_name") or account.get("username") or "unknown"
    text = " ".join(fd.clean_post_text(status.get("content", "")).split())
    link = status.get("url") or status.get("uri") or ""
    title = f"{name}: {text[:80]}" if text else name
    return fd.status_key(status), title, link, fd.post_card_html(status, fd.HOME_INSTANCE, first=True)


def link_item(link):
    url = link.get("url", "")
    body = fd.link_card_html(link, fd.HOME_INSTANCE, link.get("linkers", []), first=True)
    return url, link.get("title") or url, url, body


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
