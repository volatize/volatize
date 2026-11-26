"""Offline synthetic fixtures and regression tests.

Run in this directory: python3 -m unittest -v test_retention
To print a complete example: python3 test_retention.py --example | python3 retention.py -
"""
import copy
import json
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from retention import compare


def study_example(providers=("service-one", "service-two"), lengths=(16, 16)):
    """Fictional source locators and timestamps; no live accounts or analytics."""
    clip_ids = ("cut-a", "cut-b")
    registered = datetime(2024, 1, 1, 12, tzinfo=timezone.utc)
    study = {"enrollment": {"id": "trial-one", "registered_at": registered.isoformat(),
                            "receipt": "local/protocol#one", "tolerance_seconds": 0,
                            "pair": [{"media_id": clip, "duration_seconds": duration}
                                     for clip, duration in zip(clip_ids, lengths)]},
             "platforms": []}
    for provider in providers:
        platform = {"platform": provider, "posts": []}
        for idx, clip in enumerate(clip_ids):
            posted = registered + timedelta(days=idx+1)
            post_id = provider + "-" + clip
            post = {"media_id": clip, "post_id": post_id, "duration_seconds": lengths[idx],
                    "published_at": posted.isoformat(), "release_receipt": "posts#" + post_id,
                    "release_context": "matched organic midday release", "measurements": []}
            for checkpoint in (24, 72):
                post["measurements"].append({
                    "enrollment_id": "trial-one", "post_id": post_id, "checkpoint_hours": checkpoint,
                    "observed_at": (posted + timedelta(hours=checkpoint)).isoformat(),
                    "elapsed_seconds": checkpoint * 3600, "receipt": "metrics#%s-%s" % (post_id, checkpoint),
                    "exposure": "organic", "plays": 50 if checkpoint == 24 else 100,
                    "play_definition": "native starts including replays",
                    "average_watch_seconds": lengths[idx] * (1.25 if idx == 0 else 1.0),
                    "watch_definition": "total watch seconds divided by native starts"})
            platform["posts"].append(post)
        study["platforms"].append(platform)
    return study


def row(study, provider=0, clip=0, checkpoint=72):
    return next(r for r in study["platforms"][provider]["posts"][clip]["measurements"]
                if r["checkpoint_hours"] == checkpoint)


class RetentionTests(unittest.TestCase):
    def test_eligible_replay_and_auditable_receipts(self):
        result = compare(study_example())
        self.assertEqual(result["candidate"], "cut-a")
        self.assertEqual(result["supporting_platforms"]["cut-a"], ["service-one", "service-two"])
        sample = result["platforms"][0]["checkpoints"]["72"]
        self.assertEqual(sample["gap_pp"], 25)
        self.assertEqual([r["normalized_percent"] for r in sample["observations"]], [125, 100])
        self.assertEqual(sample["observations"][0]["plays"], 100)
        self.assertTrue(sample["observations"][0]["receipt"])

    def test_duration_mismatch_is_exploratory(self):
        result = compare(study_example(lengths=(16, 19.5)))
        self.assertEqual(result["status"], "inconclusive")
        self.assertIn("two seconds", result["reasons"][0])
        self.assertEqual(result["platforms"][0]["checkpoints"]["72"]["observations"][0]["normalized_percent"], 125)

    def test_inclusive_duration_play_and_gap_boundaries(self):
        study = study_example(lengths=(18, 20))
        for i in range(2):
            row(study, i)["average_watch_seconds"] = 19.8
            row(study, i, 1)["average_watch_seconds"] = 20
        self.assertEqual(compare(study)["candidate"], "cut-a")
        row(study)["plays"] = 99
        self.assertIsNone(compare(study)["candidate"])
        row(study)["plays"] = 100
        row(study)["average_watch_seconds"] = 19.79999999
        self.assertIsNone(compare(study)["candidate"])

    def test_unmatched_definition_context_exposure_post_or_enrollment(self):
        cases = [("watch_definition", "median seconds"), ("play_definition", "unique viewers"),
                 ("exposure", "paid and organic"), ("post_id", "different-post"),
                 ("enrollment_id", "another-study"), ("receipt", ""), ("plays", True),
                 ("average_watch_seconds", -2), ("average_watch_seconds", None)]
        for key, value in cases:
            with self.subTest(key=key):
                study = study_example()
                row(study)[key] = value
                report = compare(study)
                self.assertIsNone(report["candidate"])
                self.assertTrue(report["platforms"][0]["checkpoints"]["72"]["reasons"])
        study = study_example()
        study["platforms"][0]["posts"][1]["release_context"] = "paid launch"
        self.assertIsNone(compare(study)["candidate"])

    def test_fixed_pair_and_published_duration(self):
        for key, value in [("media_id", "a-different-cut"), ("duration_seconds", 17),
                           ("release_receipt", ""), ("published_at", "2023-01-01T12:00:00Z")]:
            study = study_example()
            study["platforms"][0]["posts"][1][key] = value
            self.assertIsNone(compare(study)["candidate"])

    def test_timing_and_prospective_tolerance(self):
        study = study_example()
        obs = row(study)
        actual = datetime.fromisoformat(obs["observed_at"]) + timedelta(seconds=30)
        obs["observed_at"] = actual.isoformat()
        study["enrollment"]["tolerance_seconds"] = 30
        self.assertIsNone(compare(study)["candidate"])  # Explicit elapsed contradicts the dates.
        obs["elapsed_seconds"] += 30
        self.assertEqual(compare(study)["candidate"], "cut-a")
        study["enrollment"]["tolerance_seconds"] = 29
        self.assertIsNone(compare(study)["candidate"])
        study["enrollment"]["tolerance_seconds"] = 30
        obs["observed_at"] = actual.replace(tzinfo=None).isoformat()
        self.assertIsNone(compare(study)["candidate"])
        obs["observed_at"] = actual.astimezone(timezone(timedelta(hours=-5))).isoformat()
        self.assertEqual(compare(study)["candidate"], "cut-a")

    def test_no_pooling_no_24_hour_decision(self):
        study = study_example(providers=("one",))
        row(study)["plays"] = 10000
        self.assertIsNone(compare(study)["candidate"])
        study = study_example()
        for platform in study["platforms"]:
            for post in platform["posts"]:
                post["measurements"] = post["measurements"][:1]
                post["measurements"][0]["plays"] = 10000
        report = compare(study)
        self.assertIsNone(report["candidate"])
        self.assertTrue(all(p["checkpoints"]["24"]["gap_pp"] == 25 for p in report["platforms"]))

    def test_72_can_be_valid_with_unavailable_24(self):
        study = study_example()
        for platform in study["platforms"]:
            for post in platform["posts"]:
                post["measurements"].pop(0)
        self.assertEqual(compare(study)["candidate"], "cut-a")

    def test_declining_cumulative_counts_require_review(self):
        study = study_example()
        row(study, checkpoint=24)["plays"] = 200
        result = compare(study)
        self.assertIsNone(result["candidate"])
        self.assertIn("decreased", " ".join(result["platforms"][0]["checkpoints"]["72"]["reasons"]))

    def test_duplicate_or_disjoint_records_do_not_vote(self):
        for mode in ("platform", "post", "observation", "metric locator", "release locator", "disjoint"):
            with self.subTest(mode=mode):
                study = study_example()
                p0,p1 = study["platforms"]
                if mode == "platform":
                    p1["platform"] = p0["platform"].upper()
                elif mode == "post":
                    p0["posts"].append(copy.deepcopy(p0["posts"][1]))
                elif mode == "observation":
                    p0["posts"][0]["measurements"].append(copy.deepcopy(row(study)))
                elif mode == "metric locator":
                    row(study,1)["receipt"] = row(study)["receipt"]
                elif mode == "release locator":
                    p1["posts"][0]["release_receipt"] = p0["posts"][0]["release_receipt"]
                else:
                    p0["posts"].pop(0)
                    p1["posts"].pop(1)
                self.assertIsNone(compare(study)["candidate"])

    def test_reverse_signal_and_conflicting_support(self):
        study = study_example(("s1","s2","s3","s4"))
        for i in range(2):
            row(study,i)["average_watch_seconds"] = 8
        result = compare(study)
        self.assertIsNone(result["candidate"])
        self.assertIn("opposing", result["reasons"][0])
        study["platforms"] = study["platforms"][:2]
        self.assertEqual(compare(study)["candidate"], "cut-b")

    def test_enrollment_and_file_errors(self):
        for key in ["receipt", "registered_at", "pair", "tolerance_seconds"]:
            study = study_example()
            del study["enrollment"][key]
            with self.assertRaises(ValueError):
                compare(study)
        path = Path(__file__).with_name("retention.py")
        for raw in ('{"enrollment": {}, "enrollment": {}}','{"bad": NaN}'):
            r = subprocess.run([sys.executable,str(path),"-"],input=raw,text=True,capture_output=True)
            self.assertEqual(r.returncode,2)
            self.assertEqual(r.stdout,"")
        r = subprocess.run([sys.executable,str(path),"-"],input=json.dumps(study_example()),
                           text=True,capture_output=True,check=True)
        self.assertEqual(json.loads(r.stdout)["status"],"repeat_candidate")


if __name__ == "__main__":
    if sys.argv[1:] == ["--example"]:
        print(json.dumps(study_example(), indent=2))
    else:
        unittest.main()
