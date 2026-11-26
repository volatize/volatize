"""Offline regression tests for the bounded, receipt-aware next-prompt reader."""
import copy
import json
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import continuity
import prompt_queue as queue


def raw_plan():
    def slot(key, at):
        return {"id": key, "at": at, "title": "Inspect " + key,
                "prompt": "Inspect " + key + ".\nRecord the evidence.", "task_id": "t-one",
                "row_url": "https://example.invalid/records/t-one"}
    # The two 1:30 readings are an hour apart in absolute time.
    return {"schema_version": 1, "reset_at": "2025-11-02T08:00:00Z",
            "slots": [slot("later", "2025-11-02T01:30:00-05:00"),
                      slot("early", "2025-11-02T01:30:00-04:00")]}


class PromptQueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state"
        seed = {"schema_version":1, "project":"Example", "as_of":"2025-11-01T00:00:00Z",
                "baseline":[], "tasks":[{"id":"t-one","summary":"Inspect receipts.","status":"In progress"}]}
        continuity.init_state(self.state,seed)
        self.raw = raw_plan()
        self.plan = queue.parse_plan(self.raw)

    def read(self,at):
        return queue.read_prompt(self.plan,continuity.load_state(self.state)[1],at)

    def receipt(self,slot="early",outcome="done",evidence="proof/one",at="2025-11-02T06:00:00Z",note=None):
        return queue.record_receipt(self.plan,self.state,slot,outcome,evidence,at,note)

    def test_boundaries_dst_and_future_prompt_privacy(self):
        before = self.read("2025-11-02T05:29:59.999999Z")
        self.assertIn("Waiting",before)
        self.assertIn("01:30:00-04:00",before)
        self.assertNotIn("Copyable prompt:",before)
        self.assertNotIn("Record the evidence.",before)
        a = self.read("2025-11-02T05:30:00Z")
        self.assertIn("Slot: early",a)
        self.assertIn("https://example.invalid/records/t-one",a)
        self.assertIn(self.raw["slots"][1]["prompt"],a)
        self.assertIn("Slot: early",self.read("2025-11-02T06:29:59.999999Z"))
        self.assertIn("Slot: later",self.read("2025-11-02T01:30:00-05:00"))
        self.assertIn("Slot: later",self.read("2025-11-02T07:59:59.999999Z"))
        self.assertIn("Expired",self.read("2025-11-02T08:00:00Z"))
        self.assertIn("Expired",self.read("2025-11-03T10:00:00Z"))

    def test_handled_current_never_reopens_missed_or_future_slot(self):
        self.receipt(slot="later",outcome="blocked",at="2025-11-02T06:40:00Z")
        result=self.read("2025-11-02T06:45:00Z")
        self.assertIn("No unhandled slot",result)
        self.assertNotIn("Copyable prompt:",result)
        # Querying an earlier instant does not import a later observation.
        self.assertIn("Slot: later",self.read("2025-11-02T06:35:00Z"))

    def test_prevent_early_receipt_and_show_next_after_handling(self):
        with self.assertRaisesRegex(ValueError,"before"):
            self.receipt(at="2025-11-02T05:29:59Z")
        self.assertEqual(continuity.load_state(self.state)[1],[])
        self.receipt()
        waiting=self.read("2025-11-02T06:00:00Z")
        self.assertIn("Waiting",waiting)
        self.assertIn("01:30:00-05:00",waiting)
        self.assertNotIn("Copyable prompt:",waiting)

    def test_retries_preserve_first_instant_and_optional_note(self):
        first,added=self.receipt(note="Recorded locally.")
        self.assertTrue(added)
        again,added=self.receipt(at="2025-11-02T09:00:00Z")
        self.assertFalse(added)
        self.assertEqual(first,again)
        self.assertIn("in window",again["change"])
        self.assertIn("Recorded locally.",again["change"])
        self.assertEqual(first["evidence"],[self.raw["slots"][1]["row_url"],"proof/one"])
        for kwargs in [{"outcome":"blocked"},{"evidence":"proof/two"},{"note":"Rewritten"}]:
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError,"conflicting"):
                self.receipt(**kwargs)
        self.assertEqual(len(continuity.load_state(self.state)[1]),1)

    def test_late_and_expired_evidence_does_not_schedule_or_complete_task(self):
        for key,at in [("early","2025-11-02T06:30:00Z"),("later","2025-11-02T09:30:00Z")]:
            event,added=self.receipt(slot=key,at=at,evidence="proof/"+key)
            self.assertTrue(added)
            self.assertIn("historical",event["change"])
            self.assertNotIn("status",event)
        seed,events=continuity.load_state(self.state)
        self.assertEqual(continuity.current_tasks(seed,events)["t-one"]["status"],"In progress")
        self.assertIn("Slot: later",self.read("2025-11-02T07:00:00Z"))
        self.assertIn("Expired",self.read("2025-11-02T10:00:00Z"))

    def test_concurrent_identical_receipts_and_conflicting_writers(self):
        def contend(proofs):
            sync=Barrier(2)
            def write(args):
                i,proof=args
                sync.wait()
                try:
                    return self.receipt(evidence=proof,at="2025-11-02T06:00:0%dZ" % i)
                except ValueError as exc:
                    return str(exc)
            with ThreadPoolExecutor(2) as pool:
                return list(pool.map(write,enumerate(proofs)))
        r=contend(["proof/one","proof/one"])
        self.assertEqual(sorted(added for _,added in r),[False,True])
        self.assertEqual(r[0][0],r[1][0])
        r=contend(["proof/two","proof/one"])
        self.assertIn("conflicting",r[0])
        self.assertFalse(r[1][1])
        self.assertEqual(len(continuity.load_state(self.state)[1]),1)

    def test_reused_slot_next_reset_and_edits_within_cycle(self):
        e,_=self.receipt()
        revised=copy.deepcopy(self.raw)
        revised["slots"][1]["prompt"]+=" Revised."
        with self.assertRaisesRegex(ValueError,"no longer matches"):
            queue.read_prompt(queue.parse_plan(revised),[e],"2025-11-02T06:03:00Z")
        revised["reset_at"]="2025-11-03T08:00:00Z"
        revised["slots"][1]["at"]="2025-11-03T05:30:00Z"
        self.assertIn("Slot: early",queue.read_prompt(queue.parse_plan(revised),[e],"2025-11-03T06:03:00Z"))

    def test_invalid_plan_and_inputs(self):
        for key,value in [("id","later"),("at","2025-11-02T06:30:00Z"),
                          ("at",self.raw["reset_at"]),("at","2025-11-02T01:30:00"),
                          ("row_url","relative/task"),("row_url","https://user:pass@example.invalid/task"),
                          ("title",""),("prompt","bad\x1btext")]:
            r=copy.deepcopy(self.raw);r["slots"][1][key]=value
            with self.subTest(key=key,value=value),self.assertRaises(ValueError):
                queue.parse_plan(r)
        for kwargs in [{"slot":"missing"},{"outcome":"invalid"},{"evidence":""},{"note":"first\nsecond"}]:
            with self.assertRaises(ValueError):
                self.receipt(**kwargs)
        self.assertEqual(continuity.load_state(self.state)[1],[])
        r=dict(self.raw,slots=[])
        self.assertIn("No unhandled slot",queue.read_prompt(queue.parse_plan(r),[],"2025-11-02T01:00:00Z"))

    def test_cli_read_receipt_and_duplicate_json_key(self):
        path=Path(self.tmp.name)/"plan.json";path.write_text(json.dumps(self.raw))
        cli=[sys.executable,str(Path(queue.__file__)),"--plan",str(path),"--state-dir",str(self.state),
             "--at","2025-11-02T06:00:00Z"]
        def run(args):
            return subprocess.run(cli+args,text=True,capture_output=True)
        self.assertIn("Copyable prompt:",run([]).stdout)
        for args in [["--outcome","done"],["--receipt-slot","early","--outcome","done"]]:
            self.assertEqual(run(args).returncode,2)
        flags=["--receipt-slot","early","--outcome","done","--evidence","proof/one"]
        self.assertIn("Recorded at",run(flags).stdout)
        self.assertIn("Already recorded",run(flags).stdout)
        self.assertIn("Waiting",run([]).stdout)
        path.write_text('{"slots":[],"slots":[]}')
        self.assertEqual(run([]).returncode,2)


if __name__ == "__main__":
    unittest.main()
