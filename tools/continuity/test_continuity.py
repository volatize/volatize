"""Run offline with python3 -m unittest -v test_continuity."""
import copy
import json
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import continuity as c


def seed():
    return {"schema_version": 1, "project": "Example lab", "as_of": "2026-01-02T12:00:00Z",
            "baseline": ["The upstream queue owns completion status."], "changes": ["Snapshot reviewed."],
            "evidence": ["snapshot/ref-1"], "next_steps": ["Review the next intake."],
            "tasks": [{"id": "sample-1", "status": "Open", "summary": "Awaiting a sample",
                       "owner": "Editor", "next_step": "Inspect the sample.",
                       "evidence": ["sample/ref-1"], "handoff_context": "Contact editor@example.invalid."}]}


def event(key="sample-1-verified", **fields):
    return {"id": key, "at": "2026-01-03T12:00:00Z", "change": "Sample receipt verified.",
            "task_id": "sample-1", **fields}


class ContinuityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        self.out = self.root / "out"
        self.assertTrue(c.init_state(self.state, seed()))

    def test_identical_init_and_retries_do_not_change_bytes(self):
        self.assertTrue(c.add_event(self.state, event()))
        path = self.state / "activity.jsonl"
        original = path.read_bytes()
        self.assertFalse(c.init_state(self.state, seed()))
        self.assertFalse(c.add_event(self.state, event(at="2026-01-03T07:00:00-05:00")))
        self.assertEqual(path.read_bytes(), original)
        with self.assertRaisesRegex(ValueError, "different content"):
            c.add_event(self.state, event(change="Another receipt."))
        with self.assertRaisesRegex(ValueError, "different snapshot"):
            c.init_state(self.state, dict(seed(), project="Different lab"))
        self.assertEqual(path.read_bytes(), original)

    def test_validated_boundaries(self):
        for bad in [{"id": "has spaces"}, {"at": "2026-01-03"}, {"at": "roughly yesterday"},
                    {"change": "two\nlines"}, {"private": "unexpected"}, {"evidence": "s"}]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                c.add_event(self.state, event(**bad))
        with self.assertRaisesRegex(ValueError, "task fields require task_id"):
            c.add_event(self.state, {"id": "x", "at": "2026-01-03T00:00:00Z", "change": "X", "status": "Done"})
        bad = seed()
        bad["tasks"] *= 2
        with self.assertRaisesRegex(ValueError, "unique"):
            c.init_state(self.root/"bad", bad)

    def test_reduction_uses_checkpoint_and_event_time_even_if_late(self):
        past = event("old", at="2026-01-01T12:00:00Z", status="Earlier", evidence=["archive/ref"])
        same = event("equal", at=seed()["as_of"], status="Ignored")
        newer = event("late", at="2026-01-03T14:00:00Z", status="Done", next_step="", evidence=["sample/ref-2"])
        earlier = event("early", at="2026-01-03T13:00:00Z", status="Review", next_step="Review first")
        for e in (newer, same, earlier, past):
            c.add_event(self.state, e)
        s, es = c.load_state(self.state)
        baseline_copy = copy.deepcopy(s)
        result = c.current_tasks(s, es)["sample-1"]
        self.assertEqual(result["status"], "Done")
        self.assertEqual(result["next_step"], "")
        self.assertEqual(result["evidence"], ["sample/ref-1", "sample/ref-2"])
        self.assertEqual(s, baseline_copy)
        self.assertEqual([e["id"] for e in es], ["old","equal","early","late"])
        self.assertIn("archive/ref", c.render_texts(s, es)[1])

    def test_unknown_task_and_project_observation(self):
        c.add_event(self.state, event("new", task_id="upstream-2", evidence=["source/b"]))
        c.add_event(self.state, {"id":"note", "at":"2026-01-03T15:00:00Z",
                                 "change":"Project-wide observation", "evidence":["source/p"]})
        s, es = c.load_state(self.state)
        self.assertEqual(c.current_tasks(s, es)["upstream-2"]["status"], "Unreported")
        self.assertIn("source/p", c.render_texts(s, es)[1])

    def test_concurrent_writers_and_same_ids(self):
        script = Path(c.__file__)
        def send(i):
            e = event("retry" if i%2 else "unique-" + str(i))
            return subprocess.run([sys.executable, str(script), "add", "--state-dir", str(self.state),
                                   "--event", "-"], text=True, input=json.dumps(e), capture_output=True)
        with ThreadPoolExecutor(max_workers=8) as workers:
            calls = list(workers.map(send, range(18)))
        self.assertTrue(all(call.returncode == 0 for call in calls), [r.stderr for r in calls])
        self.assertEqual(sum(call.stdout.startswith("added") for call in calls), 10)
        _, es = c.load_state(self.state)
        self.assertEqual(len(es),10)
        self.assertEqual(len((self.state/"activity.jsonl").read_text().splitlines()),10)

    def test_conflicting_concurrent_retry_has_one_result(self):
        def send(label):
            try:
                return c.add_event(self.state,event(change=label))
            except ValueError:
                return False
        with ThreadPoolExecutor(max_workers=2) as workers:
            success = list(workers.map(send, ("left","right")))
        self.assertEqual(success.count(True),1)
        self.assertEqual(len(c.load_state(self.state)[1]),1)

    def test_reject_corrupt_journal_without_losing_data(self):
        path = self.state/"activity.jsonl"
        path.write_bytes(b'{"incomplete"')
        with self.assertRaisesRegex(ValueError, "line 1"):
            c.add_event(self.state,event())
        with self.assertRaisesRegex(ValueError, "line 1"):
            c.render(self.state,self.out)
        self.assertEqual(path.read_bytes(),b'{"incomplete"')
        self.assertFalse((self.out/"handoff.txt").exists())

    def test_staged_write_failure_preserves_previous_journal(self):
        c.add_event(self.state,event())
        prior = (self.state/"activity.jsonl").read_bytes()
        with mock.patch.object(c.os, "replace", side_effect=OSError("simulated failure")), self.assertRaises(OSError):
            c.add_event(self.state,event("another"))
        self.assertEqual((self.state/"activity.jsonl").read_bytes(),prior)

    def test_redaction_and_sections(self):
        c.add_event(self.state,event(handoff_context="User joe@example.invalid; token password=safe-placeholder; DeskBlue."))
        s, es = c.load_state(self.state)
        owner, plain = c.render_texts(s,es)
        for section in ("Durable baseline","Changes","Current statuses","Evidence","Actionable next steps"):
            self.assertIn("## " + section,owner)
            self.assertIn(section.upper(),plain)
        self.assertNotIn("DeskBlue",plain+owner)
        owner, plain = c.render_texts(s,es,True,["DeskBlue"])
        self.assertIn("REDACTED TASK CONTEXT",plain)
        self.assertIn("[redacted email]",plain)
        self.assertNotIn("joe@example",plain+owner)
        self.assertNotIn("safe-placeholder",plain+owner)
        self.assertNotIn("DeskBlue",plain+owner)
        self.assertNotEqual(owner.splitlines()[0],plain.splitlines()[0])

    def test_render_can_refresh_but_preserves_external_edits(self):
        a,b = c.render(self.state,self.out)
        initial = a.read_bytes()
        self.assertEqual(c.render(self.state,self.out),(a,b))
        c.add_event(self.state,event())
        c.render(self.state,self.out)
        self.assertNotEqual(a.read_bytes(),initial)
        b.write_text("owner's annotation")
        a_before = a.read_bytes()
        with self.assertRaisesRegex(ValueError,"preserving edited"):
            c.render(self.state,self.out)
        self.assertEqual(b.read_text(),"owner's annotation")
        self.assertEqual(a.read_bytes(),a_before)

    def test_interrupted_report_pair_can_recover(self):
        a,b = c.render(self.state,self.out)
        c.add_event(self.state,event())
        write = c._atomic
        def failing(path,data):
            if path == b:
                raise OSError("interrupted")
            write(path,data)
        with mock.patch.object(c,"_atomic",side_effect=failing), self.assertRaises(OSError):
            c.render(self.state,self.out)
        a,b = c.render(self.state,self.out)
        self.assertIn("sample-1-verified",a.read_text())
        self.assertIn("sample-1-verified",b.read_text())

    def test_limits_and_disclosure(self):
        for i in range(3):
            c.add_event(self.state,event("evt-"+str(i),change="Change "+str(i)))
        s, es = c.load_state(self.state)
        owner, plain = c.render_texts(s,es,limit=1)
        self.assertIn("2 older event(s)",plain)
        self.assertNotIn("Change 0",owner+plain)
        self.assertIn("reconciliation",plain.lower())
        self.assertNotIn("## ",plain)
        self.assertIn("## Actionable next steps",owner)
        with self.assertRaises(ValueError):
            c.render_texts(s,es,limit=0)

    def test_cli_smoke_and_missing_seed(self):
        script = str(Path(c.__file__))
        other = self.root/"other"
        cmd = [sys.executable,script,"init","--state-dir",str(other),"--seed","-"]
        self.assertEqual(subprocess.run(cmd,input=json.dumps(seed()),text=True,capture_output=True).returncode,0)
        args = [sys.executable,script,"render","--state-dir",str(other),"--out-dir",str(self.out)]
        self.assertEqual(subprocess.run(args,capture_output=True).returncode,0)
        missing = subprocess.run([sys.executable,script,"add","--state-dir",str(self.root/"missing"),"--event","-"],
                                 input=json.dumps(event()),text=True,capture_output=True)
        self.assertEqual(missing.returncode,2)


if __name__ == "__main__":
    unittest.main()
