import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import context
from continuity import add_event, init_state


class RetrievalTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        init_state(self.root, {
            "schema_version": 1, "project": "Fictional studio", "as_of": "2026-01-01T00:00:00Z",
            "baseline": ["Example only"],
            "tasks": [{"id": "media-01", "status": "Queued", "summary": "Stale cut"},
                      {"id": "store-02", "status": "Open", "summary": "Bag packaging",
                       "evidence": ["A carton estimate"]}]})
        add_event(self.root, {"id": "edit", "at": "2026-01-02T00:00:00Z",
                              "task_id": "media-01", "change": "Master approved", "status": "Ready",
                              "summary": "Film packaging", "evidence": ["Zebra credit reviewed",
                              "Contact private@example.com; password=fake-only"]})
        add_event(self.root, {"id": "old", "at": "2025-12-31T00:00:00Z",
                              "task_id": "media-01", "change": "Old note", "summary": "Superseded"})

    def invoke_cli(self, *args):
        return subprocess.run([sys.executable, str(Path(context.__file__)),
                               "--state-dir", str(self.root), *args],
                              capture_output=True, text=True, timeout=5)

    def test_cli_reads_latest_state_evidence_and_leaves_ledger_untouched(self):
        files = [self.root / name for name in ("seed.json", "activity.jsonl")]
        before = [p.read_bytes() for p in files]
        result = self.invoke_cli("zebra")
        self.assertEqual(result.returncode, 0, result.stderr)
        records = json.loads(result.stdout)["matches"]
        self.assertEqual([(r["id"], r["summary"], r["status"]) for r in records],
                         [("media-01", "Film packaging", "Ready")])
        self.assertIn("Zebra credit reviewed", records[0]["evidence"])
        self.assertNotIn("private@example.com", result.stdout)
        self.assertNotIn("fake-only", result.stdout)
        self.assertEqual(before, [p.read_bytes() for p in files])
        for query in ("Superseded", "Stale", "absent"):
            self.assertEqual(json.loads(self.invoke_cli(query).stdout)["matches"], [])

    def test_exact_id_limit_and_default_no_network(self):
        out = io.StringIO()
        with patch.object(context.http.client, "HTTPConnection") as socket, redirect_stdout(out):
            code = context.main(["--state-dir", str(self.root), "--limit", "1", "MEDIA-01"])
        socket.assert_not_called()
        self.assertEqual(code, 0)
        self.assertEqual([x["id"] for x in json.loads(out.getvalue())["matches"]], ["media-01"])
        self.assertNotEqual(self.invoke_cli("--limit", "0", "cut").returncode, 0)

    def test_missing_daemon_preserves_retrieval_and_is_explicit(self):
        out = io.StringIO()
        with patch.object(context.http.client, "HTTPConnection", side_effect=ConnectionRefusedError(
                "offline synthetic connection refused")), redirect_stdout(out):
            code = context.main(["--state-dir", str(self.root), "--ollama", "local", "zebra"])
        result = json.loads(out.getvalue())
        self.assertEqual(code, 1)
        self.assertEqual(result["matches"][0]["id"], "media-01")
        self.assertIn("unavailable", result["draft_error"])
        self.assertNotIn("suggestion", result)


class OfflineDraftTests(unittest.TestCase):
    models = {"models": [{"name": "local:latest"}]}
    metadata = {"details": {"format": "gguf"}, "model_info": {"general.architecture": "llama"}}

    def replies(self, *values):
        connection = Mock()
        responses = []
        for value in values:
            response = Mock()
            response.status = 200 if isinstance(value, dict) else value
            response.read.return_value = json.dumps(value).encode()
            responses.append(response)
        connection.getresponse.side_effect = responses
        return connection

    def test_no_prompts_sent_before_verifying_server_and_installed_model(self):
        checks = [
            ([302], "HTTP 302"), ([{}], "cloud disabled"),
            ([{"cloud": {"disabled": False}}], "cloud disabled"),
            ([{"cloud": {"disabled": True}}, {"models": []}], "absent"),
            ([{"cloud": {"disabled": True}}, self.models, dict(self.metadata, remote_host="elsewhere")], "metadata"),
            ([{"cloud": {"disabled": True}}, self.models, {}], "metadata"),
        ]
        for responses, reason in checks:
            with self.subTest(reason=reason):
                conn = self.replies(*responses)
                with patch.object(context.http.client, "HTTPConnection", return_value=conn) as factory:
                    with self.assertRaisesRegex(context.DraftUnavailable, reason):
                        context.local_draft("private query", [], "local")
                factory.assert_called_once_with("127.0.0.1", 11434, timeout=3)
                self.assertNotIn("private query", str(conn.request.call_args_list))
                self.assertNotIn("/api/generate", str(conn.request.call_args_list))

    def test_reject_cloud_name_before_contact(self):
        with patch.object(context.http.client, "HTTPConnection") as factory:
            for name in ("name:cloud", "https://other.host", "127.0.0.1:11435/name", "../a"):
                with self.assertRaises(context.DraftUnavailable):
                    context.local_draft("test", [], name)
        factory.assert_not_called()

    def test_verified_local_suggestion(self):
        conn = self.replies({"cloud": {"disabled": True}}, self.models,
                            self.metadata, {"done": True, "response": "Check row test-task."})
        with patch.object(context.http.client, "HTTPConnection", return_value=conn):
            result = context.local_draft("check test", [{"id": "test-task", "evidence": ["proof"]}], "local")
        self.assertEqual(result, "Check row test-task.")
        self.assertEqual([call.args[1] for call in conn.request.call_args_list],
                         ["/api/status", "/api/tags", "/api/show", "/api/generate"])
        message = json.loads(conn.request.call_args_list[-1].kwargs["body"])
        self.assertFalse(message["stream"])
        self.assertIn("proof", message["prompt"])
        conn.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
