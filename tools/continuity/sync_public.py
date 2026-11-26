"""Poll configured public WordPress.com and YouTube sources into a local continuity journal."""
import argparse
from datetime import datetime, timezone
import hashlib
import html
from http.client import HTTPException
import json
from pathlib import Path
import re
import sqlite3
import sys
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

ATOM = "{http://www.w3.org/2005/Atom}"
YT = "{http://www.youtube.com/xml/schemas/2015}"
MEDIA = "{http://search.yahoo.com/mrss/}"
PAGE_SIZE = 100
MAX_BYTES = 16 * 1024 * 1024


def iso(stamp):
    if not isinstance(stamp, str):
        raise ValueError("missing source timestamp")
    when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if when.utcoffset() is None:
        raise ValueError("source timestamp has no timezone")
    return when.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def key(source):
    if "task_id" in source and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}", source["task_id"]):
        raise ValueError("invalid task_id")
    kind = source["kind"]
    if kind == "youtube" and re.fullmatch(r"UC[A-Za-z0-9_-]{22}", source["channel_id"]):
        return "youtube/" + source["channel_id"]
    if kind == "wordpress":
        site, host = source["site_id"], source["host"]
        if type(site) is int and site > 0 and re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host):
            return "wordpress/{}/{}".format(site, host)
    raise ValueError("invalid public source identity")


def get(url, headers):
    req = Request(url, headers=dict(headers, **{"User-Agent": "VentureContinuity/1.0"}))
    try:
        with urlopen(req, timeout=12) as response:
            if urlsplit(response.geturl()).netloc != urlsplit(url).netloc:
                raise ValueError("unexpected source redirect")
            raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ValueError("feed response exceeds size limit")
            return response.status, response.headers, raw
    except HTTPError as err:
        if err.code == 304:
            return 304, err.headers, b""
        raise


def item(identity, title, url, published, modified, content):
    name = " ".join("".join(c if c.isprintable() else " " for c in html.unescape(title)).split())
    if not name:
        name = "(untitled)"
    published, modified = iso(published), iso(modified)
    version = hashlib.sha256(json.dumps([name, url, published, modified, content],
                                       ensure_ascii=False).encode()).hexdigest()
    return dict(id=str(identity), title=name, url=url, published=published, modified=modified, version=version)


def youtube(raw, channel):
    feed = ET.fromstring(raw)
    channel_tag = feed.findtext(YT + "channelId")
    channel_url = "https://www.youtube.com/channel/" + channel
    alternate = feed.find(ATOM + "link[@rel='alternate']")
    channel_link = alternate.get("href") if alternate is not None else None
    # YouTube also issues feeds with the bare 22-character channel key at root.
    # Bind that representation to the canonical full channel URL before accepting it.
    if channel_tag is None:
        atom_id = feed.findtext(ATOM + "id", "")
        channel_tag = atom_id[len("yt:channel:"):] if atom_id.startswith("yt:channel:") else None
    correct = channel_tag == channel or (channel_tag == channel[2:] and channel_link == channel_url)
    other_channel = (channel_link or "").startswith("https://www.youtube.com/channel/") and channel_link != channel_url
    if feed.tag != ATOM + "feed" or not correct or other_channel:
        raise ValueError("feed channel does not match configuration")
    items = []
    for entry in feed.findall(ATOM + "entry"):
        video = entry.findtext(YT + "videoId", "")
        if entry.findtext(YT + "channelId") != channel or not re.fullmatch(r"[\w-]{11}", video, re.ASCII):
            raise ValueError("invalid video or wrong entry channel")
        items.append(item(video, entry.findtext(ATOM + "title", ""),
                          "https://www.youtube.com/watch?v=" + video, entry.findtext(ATOM + "published", ""),
                          entry.findtext(ATOM + "updated", ""), entry.findtext(MEDIA + "group/" + MEDIA + "description", "")))
    return dict(items=items)


def wordpress_site(raw, source):
    data = json.loads(raw)
    if data["ID"] != source["site_id"] or urlsplit(data["URL"]).hostname != source["host"]:
        raise ValueError("WordPress site identity does not match configuration")
    return {}


def wordpress_page(raw, source):
    data = json.loads(raw)
    total, posts = data["found"], data["posts"]
    if type(total) is not int or total < 0 or not isinstance(posts, list):
        raise ValueError("invalid WordPress page")
    records = []
    for post in posts:
        url = urlsplit(post["URL"])
        if (post.get("site_ID", source["site_id"]) != source["site_id"] or url.hostname != source["host"]
                or url.scheme not in ("https", "http") or url.username or url.password or url.port
                or not post["URL"].isprintable()
                or type(post["ID"]) is not int or post["ID"] <= 0 or post["status"] != "publish"):
            raise ValueError("unexpected WordPress post identity, URL or visibility")
        records.append(item(post["ID"], post["title"], post["URL"], post["date"], post["modified"], post["content"]))
    return dict(items=records, total=total)


def snapshot(source, previous, fetch):
    pages = {}

    def page(url, parse):
        cached = previous.get(url, {})
        headers = {name: cached[field] for name, field in
                   [("If-None-Match", "etag"), ("If-Modified-Since", "last")] if cached.get(field)}
        status, meta, raw = fetch(url, headers)
        if status == 304 and cached:
            data = cached["data"]
        elif status == 200:
            data = parse(raw)
            cached = {}
        else:
            raise ValueError("unexpected HTTP status {}".format(status))
        pages[url] = dict(etag=meta.get("ETag", cached.get("etag")),
                          last=meta.get("Last-Modified", cached.get("last")), data=data)
        return data

    if source["kind"] == "youtube":
        channel = source["channel_id"]
        url = "https://www.youtube.com/feeds/videos.xml?" + urlencode({"channel_id": channel})
        records = page(url, lambda raw: youtube(raw, channel))["items"]
    else:
        base = "https://public-api.wordpress.com/rest/v1.1/sites/{}".format(source["site_id"])
        page(base + "?fields=ID,URL", lambda raw: wordpress_site(raw, source))
        records = []
        n, total = 1, None
        while total is None or (n - 1) * PAGE_SIZE < total:
            params = dict(number=PAGE_SIZE, page=n, order_by="modified", order="DESC", status="publish",
                          fields="ID,site_ID,URL,title,date,modified,status,content")
            result = page(base + "/posts/?" + urlencode(params), lambda raw: wordpress_page(raw, source))
            if total is not None and result["total"] != total:
                raise ValueError("site changed during pagination; retry")
            total = result["total"]
            if len(result["items"]) != min(PAGE_SIZE, total - (n - 1) * PAGE_SIZE):
                raise ValueError("incomplete WordPress page; retry")
            records.extend(result["items"])
            n += 1
    if len({r["id"] for r in records}) != len(records):
        raise ValueError("duplicate source items; retry")
    return records, pages


def observation(source, project, record, action, prior):
    salt = json.dumps([project, record["id"], prior, record["version"], action], separators=(",", ":"))
    name = "YouTube" if source["kind"] == "youtube" else "WordPress"
    timestamp = record["published"] if action == "published" else record["modified"]
    event = dict(id="public-" + hashlib.sha256(salt.encode()).hexdigest()[:32], at=timestamp,
                 change="{} {}: {}".format(name, action, record["title"]), evidence=[record["url"]])
    if "task_id" in source:
        event["task_id"] = source["task_id"]
    return event


def poll(db, source, fetch, now):
    source_key = key(source)
    # Serialize overlapping polls. A failing or partial feed never advances its snapshot.
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT state FROM snapshots WHERE source=?", (source_key,)).fetchone()
        old = json.loads(row[0]) if row else {}
        since = old.get("baseline", now)
        items, pages = snapshot(source, old.get("pages", {}), fetch)
        seen = old.get("seen", {})
        for record in sorted(items, key=lambda r: (r["modified"], r["id"])):
            prev = seen.get(record["id"])
            current = [record["modified"], record["version"]]
            if prev == current or (prev and record["modified"] < prev[0]):
                continue
            # A historical item entering a limited feed is not proof of a fresh publication.
            if row and (prev is not None or record["modified"] >= since):
                action = "published" if prev is None and record["published"] >= since else "updated"
                event = observation(source, source_key, record, action, prev)
                db.execute("INSERT OR IGNORE INTO pending VALUES (?,?)", (event["id"], json.dumps(event)))
            seen[record["id"]] = current
        state = dict(baseline=since, seen=seen, pages=pages)
        db.execute("INSERT OR REPLACE INTO snapshots VALUES (?,?)", (source_key, json.dumps(state)))
    return "checked" if row else "baseline"


def flush(db, state_dir, add):
    added = 0
    for identity, payload in db.execute("SELECT id,event FROM pending ORDER BY rowid").fetchall():
        # If the process stops here, replay the identical event before removing it from the outbox.
        added += bool(add(state_dir, json.loads(payload)))
        with db:
            db.execute("DELETE FROM pending WHERE id=?", (identity,))
    return added


def sync(state_dir, sources, add, fetch=get, now=None):
    if not sources:
        return [], [], 0
    keys = [key(s) for s in sources]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate public source")
    now = iso(now or datetime.now(timezone.utc).isoformat())
    db = sqlite3.connect(str(Path(state_dir) / "public_sync.sqlite3"), timeout=15)
    try:
        db.execute("CREATE TABLE IF NOT EXISTS snapshots (source TEXT PRIMARY KEY, state TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS pending (id TEXT PRIMARY KEY, event TEXT NOT NULL)")
        statuses, errors = [], []
        added = flush(db, state_dir, add)
        for source, name in zip(sources, keys):
            try:
                statuses.append((name, poll(db, source, fetch, now)))
            except (OSError, HTTPException, ValueError, OverflowError, TypeError, KeyError, ET.ParseError) as err:
                errors.append((name, str(err)))
        added += flush(db, state_dir, add)
        return statuses, errors, added
    finally:
        db.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--config", type=Path, help="defaults to STATE_DIR/public_sources.json")
    args = parser.parse_args()
    config = args.config or args.state_dir / "public_sources.json"
    if not args.config and not config.exists():
        print("No public sources configured.")
        return 0
    try:
        sources = json.loads(config.read_text(encoding="utf-8"))["sources"]
        if not isinstance(sources, list):
            raise ValueError("sources must be a list")
        if not sources:
            print("No public sources configured.")
            return 0
        from continuity import add_event
        if not (args.state_dir / "seed.json").is_file():
            raise ValueError("initialize the continuity journal before polling")
        statuses, errors, added = sync(args.state_dir, sources, add_event)
        for name, status in statuses:
            print(name, status)
        for name, error in errors:
            print("{}: {}".format(name, error), file=sys.stderr)
        print("{} journal events added".format(added))
        return int(bool(errors))
    except (OSError, ValueError, TypeError, KeyError, ImportError, sqlite3.Error) as err:
        print("Public sync failed: {}".format(err), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
