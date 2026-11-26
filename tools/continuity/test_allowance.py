import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from io import StringIO

import allowance


class AllowanceTest(unittest.TestCase):
    def make_event(self, when, used=31):
        return json.dumps({"timestamp": when, "type": "event_msg", "payload": {
            "type": "token_count", "rate_limits": {"limit_id": "codex", "primary": {
                "used_percent": used, "window_minutes": 10080, "resets_at": 1735689600}}}}).encode()

    def test_selects_latest_real_observation(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "sample.jsonl"
            path.write_bytes(b"{}\n" + b"\n".join(self.make_event(t) for t in
                             ("2025-02-01T10:00:00Z", "2025-01-03T00:00:00Z", "2025-01-02T00:00:00Z")))
            now = datetime(2025, 1, 4, tzinfo=timezone.utc)
            observed, windows = allowance.latest_event([path], now)
            self.assertEqual(observed.day, 3)
            self.assertNotIn("secondary", windows)

    def test_missing_or_invalid_percentage_is_unknown(self):
        for used in (None, 101, -1, True):
            self.assertIsNone(allowance.quota_event(self.make_event("2025-02-01T10:00:00Z", used)))

    def test_passed_window_does_not_suggest_remaining_capacity(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "q.jsonl"
            p.write_bytes(self.make_event("2024-12-20T00:00:00Z"))
            with patch("sys.argv", ["allowance", "--log", str(p)]), patch("sys.stdout", new_callable=StringIO) as out:
                allowance.main()
                self.assertIn("Remaining allowance is unknown", out.getvalue())
                self.assertNotIn("69%", out.getvalue())
