from datetime import datetime, timezone
import os
from pathlib import Path
import plistlib
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest import mock

import digest
import service


class DigestTest(unittest.TestCase):
    def setUp(self):
        self.sample_entries = [
            {
                "id": "abc123456789",
                "kind": "note",
                "client": "claude",
                "project": "/tmp/demo-project",
                "goal": "test digest",
                "body": "Sam reviews rendered artifacts faster than plans.",
                "created_at": "2026-12-08T12:00:00Z",
                "form": "field-note",
            }
        ]

    def test_custom_summarizer_cmd_sets_env_and_returns_stdout(self):
        with mock.patch.dict(
            os.environ,
            {"AGENT_JOURNAL_SUMMARIZER_CMD": "/usr/local/bin/ask fast --via claude2:sonnet,claude:sonnet"},
            clear=False,
        ):
            with mock.patch("digest.subprocess.Popen") as popen_mock:
                proc = mock.Mock(returncode=0)
                proc.communicate.return_value = ("### About working with Sam\n- Concise.", "")
                popen_mock.return_value = proc
                out = digest.summarize(self.sample_entries, "Sam")

        self.assertEqual(out, "### About working with Sam\n- Concise.")
        popen_mock.assert_called_once()
        cmd = popen_mock.call_args[0][0]
        env = popen_mock.call_args[1]["env"]
        self.assertEqual(cmd, ["/usr/local/bin/ask", "fast", "--via", "claude2:sonnet,claude:sonnet"])
        self.assertEqual(env["AGENT_JOURNAL_HEADLESS"], "1")
        self.assertEqual(env["ASK_CALLER"], "agent-journal-digest")

    def test_custom_override_does_not_fall_back_to_claude_by_default(self):
        env_patch = {
            "AGENT_JOURNAL_SUMMARIZER_CMD": "/usr/local/bin/ask private",
            "AGENT_JOURNAL_SUMMARIZER_FALLBACK_CLAUDE": "",
        }
        with mock.patch.dict(os.environ, env_patch, clear=False):
            with mock.patch("digest.subprocess.Popen") as popen_mock:
                popen_mock.side_effect = FileNotFoundError("no such binary")
                out = digest.summarize(self.sample_entries, "Sam")

        self.assertIsNone(out)
        self.assertEqual(popen_mock.call_count, 1)

    def test_custom_override_falls_back_to_claude_only_when_opted_in(self):
        with mock.patch.dict(
            os.environ,
            {
                "AGENT_JOURNAL_SUMMARIZER_CMD": "/missing/ask fast",
                "AGENT_JOURNAL_SUMMARIZER_FALLBACK_CLAUDE": "1",
            },
            clear=False,
        ):
            with mock.patch("digest.subprocess.Popen") as popen_mock:
                fallback_proc = mock.Mock(returncode=0)
                fallback_proc.communicate.return_value = ("### Complaints and friction\nNothing this week.", "")
                popen_mock.side_effect = [FileNotFoundError("no such binary"), fallback_proc]
                out = digest.summarize(self.sample_entries, "Sam")

        self.assertEqual(out, "### Complaints and friction\nNothing this week.")
        self.assertEqual(popen_mock.call_count, 2)
        self.assertEqual(popen_mock.call_args_list[0][0][0], ["/missing/ask", "fast"])
        self.assertEqual(popen_mock.call_args_list[1][0][0], digest.DEFAULT_CMD)

    def test_timeout_terminates_gracefully_before_killing(self):
        proc = mock.Mock()
        proc.communicate.side_effect = subprocess.TimeoutExpired(cmd="ask", timeout=10)
        proc.wait.return_value = -15
        with mock.patch.dict(os.environ, {"AGENT_JOURNAL_SUMMARIZER_CMD": "/usr/local/bin/ask fast"}, clear=False):
            with mock.patch("digest.subprocess.Popen", return_value=proc):
                out = digest.summarize(self.sample_entries, "Sam", timeout_secs=10)

        self.assertIsNone(out)
        proc.terminate.assert_called_once()
        proc.wait.assert_called_once_with(timeout=5)
        proc.kill.assert_not_called()

    def test_timeout_does_not_block_on_descendant_holding_pipes_open(self):
        cmd = [
            sys.executable,
            "-c",
            "import subprocess, sys, time; "
            f"subprocess.Popen([{sys.executable!r}, '-c', 'import time; time.sleep(5)']); "
            "time.sleep(5)",
        ]
        t0 = time.monotonic()
        rc, out = digest._run_with_graceful_timeout(
            cmd, prompt="hello", env=os.environ.copy(), timeout_secs=0.15,
        )
        elapsed = time.monotonic() - t0
        self.assertIsNone(rc)
        self.assertEqual(out, "")
        self.assertLess(elapsed, 2.0)

    def test_render_attribution_matches_summarizer_source(self):
        start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        end = datetime(2026, 12, 8, tzinfo=timezone.utc)
        open_q = [{"id": "q99999999", "body": "Keep or cut?", "project": "/tmp/demo-project"}]
        with mock.patch.dict(os.environ, {"AGENT_JOURNAL_SUMMARIZER_CMD": "/usr/local/bin/ask fast"}, clear=False):
            md_custom = digest.render(self.sample_entries, open_q, "### Summary block", start, end)
        self.assertIn("Summary generated automatically", md_custom)
        self.assertNotIn("Written by Sonnet", md_custom)

        with mock.patch.dict(os.environ, {"AGENT_JOURNAL_SUMMARIZER_CMD": ""}, clear=False):
            md_default = digest.render(self.sample_entries, open_q, "### Summary block", start, end)
        self.assertIn("Written by Sonnet", md_default)
        self.assertIn("## Open questions", md_default)
        self.assertIn("`q9999999` Keep or cut?", md_default)
        self.assertIn("form: field-note", md_default)

    def test_service_install_writes_summarizer_override_into_plist(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            agents_dir = root / "LaunchAgents"
            agents_dir.mkdir()
            logs_dir = root / "Logs"
            override = "/Users/example/.local/bin/ask fast --via claude2:sonnet,claude:sonnet"
            with mock.patch.object(service, "HOME", root), \
                 mock.patch.object(service, "AGENTS", agents_dir), \
                 mock.patch.object(service, "LOGS", logs_dir), \
                 mock.patch.dict(os.environ, {"AGENT_JOURNAL_SUMMARIZER_CMD": override}, clear=False), \
                 mock.patch("service.subprocess.run"):
                service.install()

            plist_path = agents_dir / "com.agent-journal.digest.plist"
            self.assertTrue(plist_path.is_file())
            plist_data = plistlib.loads(plist_path.read_bytes())
            self.assertEqual(
                plist_data["EnvironmentVariables"]["AGENT_JOURNAL_SUMMARIZER_CMD"],
                override,
            )


if __name__ == "__main__":
    unittest.main()
