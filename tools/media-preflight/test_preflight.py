from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import preflight as p

CHANNEL = "UC" + "x" * 22
STUDIO = "UC" + "y" * 22
WATCH = "https://www.youtube.com/shorts/0123456789a"


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.file = self.root / "clip.mp4"
        self.file.write_bytes(b"demo clip")
        self.clip = dict(id="one", brand="Example", channel=CHANNEL, title="One", path="clip.mp4",
                         sha256=p.digest(self.file), layout="portrait")
        self.catalog = dict(version=1, channels={CHANNEL: "Example", STUDIO: "Other"},
                            clips=[self.clip], receipts=[])
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.result = dict(seconds=2, width=90, height=160, peak_dbfs=-8.2, notes=[])
        self.scan = self.enter_patch("preflight.inspect", return_value=self.result)
        self.enter_patch("preflight.run", return_value=subprocess.CompletedProcess([], 0, stdout="mock version", stderr=""))

    def enter_patch(self, *args, **kwargs):
        obj = patch(*args, **kwargs)
        self.addCleanup(obj.stop)
        return obj.start()

    def check(self):
        return p.evaluate(self.catalog, self.root, self.conn, ("ffmpeg", "ffprobe"))

    def receipt(self, **changes):
        receipt = dict(asset_id="one", channel=CHANNEL, sha256=self.clip["sha256"], visibility="public", url=WATCH)
        receipt.update(changes)
        self.catalog["receipts"].append(receipt)

    def test_unchanged_file_avoids_second_decode(self):
        self.assertEqual(self.check()[0]["cache"], "decoded")
        self.assertEqual(self.check()[0]["cache"], "hit")
        self.assertEqual(self.scan.call_count, 1)

    def test_replacement_is_flagged_even_at_same_size(self):
        self.check()
        self.file.write_bytes(b"new bytes")
        self.assertEqual(self.check()[0]["status"], "review")
        self.assertEqual(self.scan.call_count, 1)

    def test_matching_receipt_and_another_channel(self):
        self.receipt()
        self.catalog["clips"].append(dict(self.clip, brand="Other", channel=STUDIO))
        self.assertEqual([r["status"] for r in self.check()], ["recorded", "ready for destination check"])

    def test_private_placement_and_renamed_duplicate(self):
        self.receipt(visibility="private")
        self.catalog["clips"].append(dict(self.clip, id="rename"))
        rows = self.check()
        self.assertEqual([r["status"] for r in rows], ["recorded", "recorded"])
        self.assertEqual(rows[1]["receipts"][0]["visibility"], "private")

    def test_receipt_for_older_master_needs_review(self):
        self.receipt(sha256="a" * 64)
        row = self.check()[0]
        self.assertEqual(row["status"], "recorded")
        self.assertTrue(any("reconcile" in text for text in row["notes"]))

    def test_unregistered_channel_and_duplicate_local_asset(self):
        self.clip["brand"] = "Other"
        self.assertEqual(self.check()[0]["status"], "review")
        self.assertEqual(self.scan.call_count, 0)
        self.clip["brand"] = "Example"
        self.catalog["clips"].append(dict(self.clip, id="dup"))
        self.assertEqual([r["status"] for r in self.check()], ["review", "review"])

    def test_measured_audio_review_survives_cache(self):
        self.result["notes"] = ["Quiet audio near 1s."]
        self.assertEqual(self.check()[0]["status"], "review")
        self.assertEqual(self.check()[0]["notes"], self.result["notes"])

    def test_detect_silence_and_invalid_receipt(self):
        log = "silence_start: 0\nsilence_end: 2.25\nsilence_start: 8"
        self.assertEqual(p.sampled_silence(log, 10), [1, 9])
        self.receipt(url="https://example.net/shorts/0123456789a")
        with self.assertRaises(ValueError):
            self.check()

    def test_missing_asset_does_not_hide_recorded_placement(self):
        self.receipt()
        self.file.unlink()
        row = self.check()[0]
        self.assertEqual(row["status"], "review")
        self.assertEqual(row["receipts"][0]["url"], WATCH)


if __name__ == "__main__":
    unittest.main()
