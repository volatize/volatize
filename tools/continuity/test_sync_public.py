import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree as ET

import continuity
import sync_public as poller


CHANNEL = "UC" + "x" * 22
VIDEO = "abcdefghijk"
OTHER = "zyxwvutsrqp"
OLD = "2025-01-01T00:00:00Z"
BASE = "2026-05-20T12:00:00Z"
NEW = "2026-05-21T12:00:00Z"
LATE = "2026-05-22T11:00:00Z"
YT = {"kind": "youtube", "channel_id": CHANNEL, "task_id": "films"}
WP = {"kind": "wordpress", "site_id": 123, "host": "example.wordpress.com"}


def feed(videos, root=CHANNEL, entry_channel=CHANNEL):
    node = ET.Element(poller.ATOM + "feed")
    ET.SubElement(node, poller.YT + "channelId").text = root
    ET.SubElement(node, poller.ATOM + "link", rel="alternate", href="https://www.youtube.com/channel/" + CHANNEL)
    for identity, title, published, updated, description in videos:
        entry = ET.SubElement(node, poller.ATOM + "entry")
        for tag, value in [(poller.YT + "videoId", identity), (poller.YT + "channelId", entry_channel),
                           (poller.ATOM + "title", title), (poller.ATOM + "published", published),
                           (poller.ATOM + "updated", updated)]:
            ET.SubElement(entry, tag).text = value
        group = ET.SubElement(entry, poller.MEDIA + "group")
        ET.SubElement(group, poller.MEDIA + "description").text = description
    return ET.tostring(node)


def post(identity, title="A post", published=OLD, updated=OLD, body="original"):
    return dict(ID=identity, site_ID=123, date=published, modified=updated, title=title,
                URL="https://example.wordpress.com/posts/" + str(identity), content=body, status="publish")


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        continuity.init_state(self.state, dict(schema_version=1, project="Test", as_of=BASE, baseline=[],
                                               tasks=[dict(id="films", status="open", summary="Owner project")]))
        self.video = feed([])
        self.wp = []
        self.site = dict(ID=123, URL="https://example.wordpress.com")
        self.seen_http = []
        self.network = None

    def fetch(self, url, headers):
        self.seen_http.append((url, headers))
        if self.network:
            reply = self.network(url, headers)
            if reply is not None:
                return reply
        if url.startswith("https://www.youtube.com/"):
            return 200, {"ETag": '"video"', "Last-Modified": "Wed, 20 May 2026 12:00:00 GMT"}, self.video
        if urlsplit(url).path.endswith("/posts/"):
            args = parse_qs(urlsplit(url).query)
            n, size = int(args['page'][0]), int(args['number'][0])
            data = dict(found=len(self.wp), posts=self.wp[(n-1)*size:n*size])
        else:
            data = self.site
        return 200, {"ETag": '"wp"'}, json.dumps(data).encode()

    def run_poll(self, sources=(YT,), now=BASE, add=continuity.add_event):
        return poller.sync(self.state, list(sources), add, self.fetch, now)

    def events(self):
        return continuity.load_state(self.state)[1]

    def test_baseline_validators_and_recent_new_video(self):
        self.video = feed([(VIDEO, "Original", OLD, OLD, "")])
        self.assertEqual(self.run_poll()[2], 0)
        self.network = lambda url, headers: (304, {}, b"")
        self.assertEqual(self.run_poll()[1:], ([], 0))
        self.assertEqual(self.seen_http[-1][1], {"If-None-Match": '"video"',
                                                 "If-Modified-Since": "Wed, 20 May 2026 12:00:00 GMT"})
        self.network = None
        self.video = feed([(OTHER, "New\nTitle", NEW, NEW, "")], root=CHANNEL[2:])
        self.assertEqual(self.run_poll(now=NEW)[2], 1)
        event = self.events()[0]
        self.assertEqual(event["change"], "YouTube published: New Title")
        self.assertEqual(event["task_id"], "films")
        self.assertEqual(event["evidence"], ["https://www.youtube.com/watch?v=" + OTHER])
        self.assertEqual(self.run_poll(now=LATE)[2], 0)
        self.video = feed([])
        self.assertEqual(self.run_poll()[2], 0)  # absent in recent feed is never deletion

    def test_late_changes_equal_timestamps_stale_versions_and_delayed_old_entries(self):
        self.video = feed([(VIDEO, "Post", OLD, OLD, "1")])
        self.run_poll()
        self.video = feed([(OTHER, "Resurfaced", OLD, OLD, "")])
        self.assertEqual(self.run_poll(now=NEW)[2], 0)
        self.video = feed([(VIDEO, "Post", OLD, NEW, "2")])
        self.assertEqual(self.run_poll(now=LATE)[2], 1)
        self.video = feed([(VIDEO, "Post", OLD, NEW, "Corrected body")])
        self.assertEqual(self.run_poll(now=LATE)[2], 1)
        self.video = feed([(VIDEO, "Earlier version", OLD, OLD, "")])
        self.assertEqual(self.run_poll(now=LATE)[2], 0)
        self.assertEqual(len({e["id"] for e in self.events()}), 2)
        self.assertTrue(all("updated" in e["change"] for e in self.events()))

    def test_invalid_identity_or_empty_error_never_seeds(self):
        self.video = feed([], root="UC" + "q"*22)
        self.assertTrue(self.run_poll()[1])
        self.video = feed([(VIDEO, "Weekend", OLD, NEW, "")], entry_channel="UC" + "q"*22)
        self.assertTrue(self.run_poll()[1])
        self.video = b"<not-xml"
        self.assertTrue(self.run_poll()[1])
        self.network = lambda *args: (304, {}, b"")
        self.assertTrue(self.run_poll()[1])
        self.network = None
        self.video = feed([(VIDEO, "Weekend", NEW, NEW, "")])
        checks, errors, count = self.run_poll(now=LATE)
        self.assertEqual((checks[0][1], errors, count), ("baseline", [], 0))
        self.assertEqual(self.events(), [])

    def test_wp_pagination_older_post_edit_and_no_partial_commit(self):
        self.wp = [post(1), post(2)]
        with patch.object(poller, "PAGE_SIZE", 1):
            self.assertEqual(self.run_poll((WP,))[1:], ([], 0))
            self.wp[1] = post(2, title="Books &amp; maps", updated=NEW, body="revised")
            self.network = lambda url, hdr: ((304, {}, b"") if "page=1&" in url else
                                               ((503, {}, b"") if "page=2&" in url else None))
            self.assertTrue(self.run_poll((WP,), now=NEW)[1])
            self.assertEqual(self.events(), [])
            self.network = lambda url, hdr: (304, {}, b"") if "page=1&" in url else None
            self.assertEqual(self.run_poll((WP,), now=LATE)[1:], ([], 1))
            self.assertEqual(self.events()[0]["change"], "WordPress updated: Books & maps")
            self.wp[1]["URL"] = "https://elsewhere.test/2"
            self.assertTrue(self.run_poll((WP,))[1])
            self.wp[1] = post(2)
            self.site["ID"] = 124
            self.assertTrue(self.run_poll((WP,))[1])
            self.assertEqual(len(self.events()), 1)

    def test_source_failure_does_not_block_other_source(self):
        self.run_poll((YT, WP))
        self.wp = [post(4, published=NEW, updated=NEW)]
        def timeout(url, headers):
            if "youtube.com" in url:
                raise TimeoutError("timeout")
        self.network = timeout
        checks, errors, count = self.run_poll((YT, WP), now=NEW)
        self.assertEqual((len(checks), len(errors), count), (1, 1, 1))
        self.assertEqual(self.events()[0]["change"], "WordPress published: A post")

    def test_crash_after_journal_write_then_retry_is_exactly_once(self):
        self.run_poll()
        self.video = feed([(VIDEO, "New", NEW, NEW, "")])
        def interrupted(state, event):
            continuity.add_event(state, event)
            raise OSError("interrupted")
        with self.assertRaisesRegex(OSError, "interrupted"):
            self.run_poll(now=NEW, add=interrupted)
        original = self.events()
        self.assertEqual(len(original), 1)
        self.assertEqual(self.run_poll(now=LATE)[1:], ([], 0))
        self.assertEqual(self.events(), original)

    def test_optional_config_and_duplicate_identity(self):
        with patch("sys.argv", ["sync_public.py", "--state-dir", str(self.state)]):
            self.assertEqual(poller.main(), 0)
            (self.state / "public_sources.json").write_text('{"sources":[]}')
            self.assertEqual(poller.main(), 0)
        self.assertFalse((self.state / "public_sync.sqlite3").exists())
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.run_poll((YT, YT))


if __name__ == "__main__":
    unittest.main()
