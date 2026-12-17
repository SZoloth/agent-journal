import base64
from contextlib import contextmanager
from datetime import datetime, timezone
from io import StringIO
import json
import os
from pathlib import Path
import plistlib
import re
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest import mock

import digest
import service


REAL_POPEN = subprocess.Popen
# digest._scrub_secrets as it was before privacy-scrub replaced it.
OLD_SECRET_RE = re.compile(
    r"\b(?:lin_api_[A-Za-z0-9_]+|sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{20,}|"
    r"hf_[A-Za-z0-9]{16,}|AKIA[0-9A-Z]{16})\b|Bearer\s+[A-Za-z0-9._-]{12,}"
)
CASES = Path.home() / "Projects/primitives/bench/privacy-scrub/cases.jsonl"


# Stands in for privacy-scrub --jsonl so these tests run where it is not installed. Like the
# real binary, an unterminated PEM header swallows the rest of its own record.
FAKE_SCRUB = f"""#!{sys.executable}
import json, re, sys
for line in sys.stdin.buffer:
    text = json.loads(line)
    out = re.sub(r"-----BEGIN[\\s\\S]*|" + {OLD_SECRET_RE.pattern!r}, "[REDACTED_SECRET]", text)
    print(json.dumps({{"text": out, "changed": out != text}}), flush=True)
"""


def setUpModule():
    tmp = TemporaryDirectory()
    unittest.addModuleCleanup(tmp.cleanup)
    fake = Path(tmp.name) / "privacy-scrub"
    fake.write_text(FAKE_SCRUB, encoding="utf-8")
    fake.chmod(0o755)
    patcher = mock.patch.dict(os.environ, {"PRIVACY_SCRUB_BIN": str(fake)})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


@contextmanager
def mock_summarizer(**kwargs):
    """Mock the summarizer's Popen while privacy-scrub still runs for real."""
    summarizer = mock.Mock(**kwargs)

    def popen(cmd, *args, **kw):
        if "--profile" in cmd:
            return REAL_POPEN(cmd, *args, **kw)
        return summarizer(cmd, *args, **kw)

    with mock.patch("digest.subprocess.Popen", popen):
        yield summarizer


class DigestTest(unittest.TestCase):
    def setUp(self):
        self.sample_entries = [
            {
                "id": "abc123456789",
                "kind": "note",
                "client": "claude",
                "project": "/tmp/demo-project",
                "goal": "test digest",
                "body": "Sam reviews rendered artifacts faster than plans. sk-secret1234567890",
                "created_at": "2026-12-08T12:00:00Z",
                "form": "field-note",
            }
        ]

    def test_custom_summarizer_cmd_sets_env_scrubs_secrets_and_returns_stdout(self):
        env_patch = {
            "AGENT_JOURNAL_SUMMARIZER_CMD": "/usr/local/bin/ask fast --via claude2:sonnet,claude:sonnet",
            "AGENT_JOURNAL_SUMMARIZER_FALLBACK_CLAUDE": "",
        }
        with mock.patch.dict(os.environ, env_patch, clear=False):
            with mock_summarizer() as popen_mock:
                proc = mock.Mock(returncode=0, pid=12345)
                proc.communicate.return_value = ("### About working with Sam\n- Concise.", "")
                popen_mock.return_value = proc
                out = digest.summarize(self.sample_entries, "Sam")

        self.assertEqual(out, "### About working with Sam\n- Concise.")
        popen_mock.assert_called_once()
        cmd = popen_mock.call_args[0][0]
        env = popen_mock.call_args[1]["env"]
        sent_prompt = proc.communicate.call_args[1]["input"]
        self.assertEqual(cmd, ["/usr/local/bin/ask", "fast", "--via", "claude2:sonnet,claude:sonnet"])
        self.assertEqual(env["AGENT_JOURNAL_HEADLESS"], "1")
        self.assertEqual(env["ASK_CALLER"], "agent-journal-digest")
        self.assertNotIn("sk-secret1234567890", sent_prompt)
        self.assertIn("[REDACTED_SECRET]", sent_prompt)

    def test_custom_override_does_not_fall_back_to_claude_by_default(self):
        env_patch = {
            "AGENT_JOURNAL_SUMMARIZER_CMD": "/usr/local/bin/ask private",
            "AGENT_JOURNAL_SUMMARIZER_FALLBACK_CLAUDE": "",
        }
        with mock.patch.dict(os.environ, env_patch, clear=False):
            with mock_summarizer() as popen_mock:
                popen_mock.side_effect = FileNotFoundError("no such binary")
                err = StringIO()
                with mock.patch("sys.stderr", err):
                    out = digest.summarize(self.sample_entries, "Sam")

        self.assertIsNone(out)
        self.assertEqual(popen_mock.call_count, 1)
        self.assertIn("failed to launch", err.getvalue())

    def test_custom_override_falls_back_to_claude_only_when_opted_in(self):
        with mock.patch.dict(
            os.environ,
            {
                "AGENT_JOURNAL_SUMMARIZER_CMD": "/missing/ask fast",
                "AGENT_JOURNAL_SUMMARIZER_FALLBACK_CLAUDE": "1",
            },
            clear=False,
        ):
            with mock_summarizer() as popen_mock:
                fallback_proc = mock.Mock(returncode=0, pid=12346)
                fallback_proc.communicate.return_value = ("### Complaints and friction\nNothing this week.", "")
                popen_mock.side_effect = [FileNotFoundError("no such binary"), fallback_proc]
                err = StringIO()
                with mock.patch("sys.stderr", err):
                    out = digest.summarize(self.sample_entries, "Sam")

        self.assertEqual(out, "### Complaints and friction\nNothing this week.")
        self.assertEqual(popen_mock.call_count, 2)
        self.assertEqual(popen_mock.call_args_list[0][0][0], ["/missing/ask", "fast"])
        self.assertEqual(popen_mock.call_args_list[1][0][0], digest.DEFAULT_CMD)

    def test_timeout_terminates_gracefully_before_killing(self):
        proc = mock.Mock(pid=-1)
        proc.communicate.side_effect = subprocess.TimeoutExpired(cmd="ask", timeout=10)
        proc.wait.return_value = -15
        env_patch = {
            "AGENT_JOURNAL_SUMMARIZER_CMD": "/usr/local/bin/ask fast",
            "AGENT_JOURNAL_SUMMARIZER_FALLBACK_CLAUDE": "",
        }
        with mock.patch.dict(os.environ, env_patch, clear=False):
            with mock_summarizer(return_value=proc):
                err = StringIO()
                with mock.patch("sys.stderr", err):
                    out = digest.summarize(self.sample_entries, "Sam", timeout_secs=10)

        self.assertIsNone(out)
        proc.terminate.assert_called_once()
        proc.wait.assert_called_once_with(timeout=5)
        proc.kill.assert_not_called()
        self.assertIn("timed out", err.getvalue())

    def test_timeout_does_not_block_on_descendant_holding_pipes_open(self):
        cmd = [
            sys.executable,
            "-c",
            "import subprocess, sys, time; "
            f"subprocess.Popen([{sys.executable!r}, '-c', 'import time; time.sleep(3)']); "
            "time.sleep(3)",
        ]
        t0 = time.monotonic()
        rc, out, _err = digest._run_with_graceful_timeout(
            cmd, prompt="hello", env=os.environ.copy(), timeout_secs=0.15,
        )
        elapsed = time.monotonic() - t0
        self.assertIsNone(rc)
        self.assertEqual(out, "")
        self.assertLess(elapsed, 2.0)

    def test_failed_summarizer_sanitizes_stderr_tokens(self):
        proc = mock.Mock(returncode=2, pid=-1)
        proc.communicate.return_value = ("", "fatal: Bearer supersecretbearer12345 failed")
        env_patch = {
            "AGENT_JOURNAL_SUMMARIZER_CMD": "/usr/local/bin/ask fast",
            "AGENT_JOURNAL_SUMMARIZER_FALLBACK_CLAUDE": "",
        }
        with mock.patch.dict(os.environ, env_patch, clear=False):
            with mock_summarizer(return_value=proc):
                err = StringIO()
                with mock.patch("sys.stderr", err):
                    out = digest.summarize(self.sample_entries, "Sam")

        self.assertIsNone(out)
        self.assertNotIn("supersecretbearer12345", err.getvalue())
        self.assertIn("[REDACTED_SECRET]", err.getvalue())

    def test_scrub_failure_withholds_text_from_summarizer_and_stderr(self):
        for binary in ("/nonexistent", "/usr/bin/false"):
            with mock.patch.dict(os.environ, {"PRIVACY_SCRUB_BIN": binary}):
                with mock_summarizer() as popen_mock:
                    err = StringIO()
                    with mock.patch("sys.stderr", err):
                        out = digest.summarize(self.sample_entries, "Sam")
            self.assertIsNone(out)
            popen_mock.assert_not_called()
            self.assertIn("summary withheld", err.getvalue())
            self.assertNotIn("sk-secret1234567890", err.getvalue())

    def test_scrub_failure_withholds_summarizer_stderr(self):
        proc = mock.Mock(returncode=2, pid=-1)

        def fail(**_kwargs):
            os.environ["PRIVACY_SCRUB_BIN"] = "/nonexistent"
            return "", "fatal: Bearer supersecretbearer12345 failed"

        proc.communicate.side_effect = fail
        env_patch = {"AGENT_JOURNAL_SUMMARIZER_CMD": "/usr/local/bin/ask fast"}
        with mock.patch.dict(os.environ, env_patch), mock_summarizer(return_value=proc):
            err = StringIO()
            with mock.patch("sys.stderr", err):
                self.assertIsNone(digest.summarize(self.sample_entries, "Sam"))
        self.assertIn("stderr withheld", err.getvalue())
        self.assertNotIn("supersecretbearer12345", err.getvalue())

    def test_one_scrub_call_covers_every_entry(self):
        proc = mock.Mock(returncode=0, pid=12345)
        proc.communicate.return_value = ("ok", "")
        with mock.patch("digest.subprocess.run", wraps=subprocess.run) as run_spy:
            with mock_summarizer(return_value=proc):
                digest.summarize(self.sample_entries * 5, "Sam")
        self.assertEqual(run_spy.call_count, 1)
        self.assertNotIn("sk-secret1234567890", proc.communicate.call_args[1]["input"])

    def test_an_unterminated_pem_block_stays_inside_its_own_string(self):
        texts = ["see -----BEGIN PRIVATE KEY-----\nMIIfake", "second entry", ""]
        with mock.patch("digest.subprocess.run", wraps=subprocess.run) as run_spy:
            out = digest._scrub_all(texts)
        self.assertEqual(run_spy.call_count, 1)
        self.assertEqual(out[1:], ["second entry", ""])
        self.assertNotIn("MIIfake", out[0])

    def test_text_with_lone_surrogates_is_still_scrubbed(self):
        text = (b"bad \xff byte sk-secret1234567890").decode("utf-8", "surrogateescape")
        self.assertEqual(digest._scrub_all([text]), ["bad \ufffd byte [REDACTED_SECRET]"])

    def test_a_refused_or_malformed_answer_withholds_everything(self):
        answers = (
            '{"text":"","changed":true,"refused":true}',
            '{"text":"","changed":true,"blocked":true}',
            "null",
            '{"text":"x"}',
            "not json",
        )
        for answer in answers:
            with self.subTest(answer=answer), TemporaryDirectory() as tmp:
                fake = Path(tmp) / "privacy-scrub"
                fake.write_text(f"#!/bin/sh\nwhile read -r line; do echo '{answer}'; done\n", encoding="utf-8")
                fake.chmod(0o700)
                with mock.patch.dict(os.environ, {"PRIVACY_SCRUB_BIN": str(fake)}):
                    with self.assertRaises(digest.ScrubError):
                        digest._scrub_all(["sk-secret1234567890", "two"])

    def test_sigterm_to_digest_terminates_isolated_child_group(self):
        import journal

        script_dir = str(Path(__file__).resolve().parent)
        with TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            root = tpath / "journal"
            out_dir = tpath / "out"
            entries_dir = root / "entries"
            journal.write_entry(
                entries_dir,
                kind="note",
                client="codex",
                project=tmp,
                body="Entry for sigterm shutdown test",
            )
            pid_file = tpath / "child.pid"
            fallback_marker = tpath / "fallback.ran"
            fake_bin = tpath / "bin"
            fake_bin.mkdir()
            (fake_bin / "claude").write_text(
                f"#!/bin/sh\necho ran > {str(fallback_marker)!r}\nexit 0\n",
                encoding="utf-8",
            )
            (fake_bin / "claude").chmod(0o755)
            child_script = (
                "import os, pathlib, time\n"
                f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
                "time.sleep(10)\n"
            )
            override = f"{sys.executable} -c \"{child_script}\""
            env = {
                **os.environ,
                "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
                "AGENT_JOURNAL_SUMMARIZER_CMD": override,
                "AGENT_JOURNAL_SUMMARIZER_FALLBACK_CLAUDE": "1",
            }
            parent = subprocess.Popen(
                [sys.executable, f"{script_dir}/digest.py", "--root", str(root), "--out", str(out_dir)],
                env=env,
            )
            try:
                deadline = time.monotonic() + 5
                while not pid_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(pid_file.is_file())
                child_pid = int(pid_file.read_text())
                parent.terminate()
                rc = parent.wait(timeout=5)
                self.assertNotEqual(rc, 0)
                kill_deadline = time.monotonic() + 3
                alive = True
                while time.monotonic() < kill_deadline:
                    try:
                        os.kill(child_pid, 0)
                        time.sleep(0.05)
                    except ProcessLookupError:
                        alive = False
                        break
                self.assertFalse(alive, f"child process {child_pid} survived parent SIGTERM")
                self.assertFalse(fallback_marker.exists(), "fallback claude must not launch after SIGTERM")
                self.assertEqual(list(out_dir.glob("*.md")) if out_dir.exists() else [], [])
            finally:
                if parent.poll() is None:
                    parent.kill()
                    parent.wait()

    def test_render_attribution_overflow_and_failure_note(self):
        start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        end = datetime(2026, 12, 8, tzinfo=timezone.utc)
        open_q = [{"id": f"q{i:08d}", "body": f"Q {i}?", "project": "/tmp/demo-project"} for i in range(18)]
        with mock.patch.dict(os.environ, {"AGENT_JOURNAL_SUMMARIZER_CMD": "/usr/local/bin/ask fast"}, clear=False):
            md_custom = digest.render(self.sample_entries, open_q, "### Summary block", start, end)
        self.assertIn("Summary generated automatically", md_custom)
        self.assertNotIn("Written by Sonnet", md_custom)
        self.assertIn("(+3 more open questions)", md_custom)

        md_failed = digest.render(self.sample_entries, [], None, start, end, summary_failed=True)
        self.assertIn("Summary unavailable for this run", md_failed)

    def test_load_handles_timezone_offsets_and_main_writes_atomically(self):
        import journal
        import re as _re

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "journal"
            out_dir = Path(tmp) / "out"
            entries_dir = root / "entries"
            eid = journal.write_entry(
                entries_dir,
                kind="note",
                client="codex",
                project=tmp,
                body="Timezone entry",
            )
            entry_file = journal.entry_path(entries_dir, eid)
            raw = entry_file.read_text(encoding="utf-8")
            # 08:00-02:00 equals 10:00Z, so it clears 09:30Z even though naive string '08:00' < '09:30'
            raw = _re.sub(r'created_at: "[^"]+"', 'created_at: "2026-12-08T08:00:00-02:00"', raw)
            entry_file.write_text(raw, encoding="utf-8")

            loaded, oq = digest.load(root, "2026-12-08T09:30:00Z")
            self.assertEqual(len(loaded), 1)
            rendered = digest.render(loaded, oq, None, datetime(2026, 12, 8, tzinfo=timezone.utc), datetime(2026, 12, 9, tzinfo=timezone.utc))
            self.assertIn("2026-12-08 10:00 UTC", rendered)

            fixed_now = datetime(2026, 12, 9, 0, 0, tzinfo=timezone.utc)
            with mock.patch("digest.datetime") as dt_mock, \
                 mock.patch("digest.sys.argv", ["digest.py", "--root", str(root), "--out", str(out_dir), "--no-summary"]), \
                 mock.patch("adapter.person", return_value="Sam"):
                dt_mock.now.return_value = fixed_now
                dt_mock.min = datetime.min
                dt_mock.fromisoformat.side_effect = datetime.fromisoformat
                digest.main()
            files = list(out_dir.glob("*.md"))
            self.assertEqual(len(files), 1)
            out_txt = files[0].read_text(encoding="utf-8")
            self.assertIn("Timezone entry", out_txt)
            self.assertIn("2026-12-08 10:00 UTC", out_txt)

    def test_service_install_preserves_and_resets_and_handles_corrupt_plist(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            agents_dir = root / "LaunchAgents"
            agents_dir.mkdir()
            logs_dir = root / "Logs"
            override = "/Users/example/.local/bin/ask fast --via claude2:sonnet,claude:sonnet"
            custom_out = str(root / "Vault" / "Digests")
            env_clear = {
                k: v for k, v in os.environ.items()
                if k not in ("AGENT_JOURNAL_SUMMARIZER_CMD", "AGENT_JOURNAL_DIGEST_DIR", "PRIVACY_SCRUB_BIN")
            }
            plist_path = agents_dir / "com.agent-journal.digest.plist"
            plist_path.write_bytes(plistlib.dumps({
                "Label": "com.agent-journal.digest",
                "ProgramArguments": ["python3", "digest.py", "--out", custom_out],
                "EnvironmentVariables": {"AGENT_JOURNAL_SUMMARIZER_CMD": override,
                                         "PRIVACY_SCRUB_BIN": "/opt/privacy-scrub"},
                "Nice": 10,
                "LowPriorityIO": True,
                "ProcessType": "Background",
            }))

            with mock.patch.object(service, "HOME", root), \
                 mock.patch.object(service, "AGENTS", agents_dir), \
                 mock.patch.object(service, "LOGS", logs_dir), \
                 mock.patch.dict(os.environ, env_clear, clear=True), \
                 mock.patch("service.subprocess.run"):
                service.install()

            plist_data = plistlib.loads(plist_path.read_bytes())
            self.assertEqual(plist_data["EnvironmentVariables"]["AGENT_JOURNAL_SUMMARIZER_CMD"], override)
            self.assertEqual(plist_data["EnvironmentVariables"]["PRIVACY_SCRUB_BIN"], "/opt/privacy-scrub")
            self.assertIn(custom_out, plist_data["ProgramArguments"])
            self.assertEqual(plist_data["Nice"], 10)
            self.assertTrue(plist_data["LowPriorityIO"])
            self.assertEqual(plist_data["ProcessType"], "Background")

            # Explicit empty AGENT_JOURNAL_SUMMARIZER_CMD="" clears the saved override
            with mock.patch.object(service, "HOME", root), \
                 mock.patch.object(service, "AGENTS", agents_dir), \
                 mock.patch.object(service, "LOGS", logs_dir), \
                 mock.patch.dict(os.environ, {**env_clear, "AGENT_JOURNAL_SUMMARIZER_CMD": ""}, clear=True), \
                 mock.patch("service.subprocess.run"):
                service.install()
            reset_data = plistlib.loads(plist_path.read_bytes())
            self.assertNotIn("AGENT_JOURNAL_SUMMARIZER_CMD", reset_data["EnvironmentVariables"])

            # Truncated corrupt XML plist is replaced cleanly instead of crashing with ExpatError
            plist_path.write_text("<plist><dict>", encoding="utf-8")
            with mock.patch.object(service, "HOME", root), \
                 mock.patch.object(service, "AGENTS", agents_dir), \
                 mock.patch.object(service, "LOGS", logs_dir), \
                 mock.patch.dict(os.environ, env_clear, clear=True), \
                 mock.patch("service.subprocess.run"):
                service.install()
            rebuilt = plistlib.loads(plist_path.read_bytes())
            self.assertEqual(rebuilt["Label"], "com.agent-journal.digest")


INSTALLED = Path.home() / ".local/bin/privacy-scrub"


def _installed_supports_jsonl():
    try:
        done = subprocess.run([str(INSTALLED), "--help"], capture_output=True, timeout=10)
    except OSError:
        return False
    return b"--jsonl" in done.stdout + done.stderr


@unittest.skipUnless(_installed_supports_jsonl(), "privacy-scrub with --jsonl is not installed")
class RealPrivacyScrubTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"PRIVACY_SCRUB_BIN": str(INSTALLED)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_body_goal_and_project_are_cleaned_before_the_summarizer(self):
        entry = {
            "id": "abc", "kind": "note", "client": "claude", "goal": "mail jo@example.com",
            "project": "/Users/someone/proj", "body": "sk-secret1234567890",
        }
        proc = mock.Mock(returncode=0, pid=12345)
        proc.communicate.return_value = ("ok", "")
        with mock_summarizer(return_value=proc):
            digest.summarize([entry], "Sam")
        sent = proc.communicate.call_args[1]["input"]
        for leaked in ("jo@example.com", "/Users/someone", "sk-secret1234567890"):
            self.assertNotIn(leaked, sent)

    def test_unterminated_pem_does_not_swallow_later_entries(self):
        out = digest._scrub_all(["see -----BEGIN PRIVATE KEY-----\nMIIfake", "second entry"])
        self.assertEqual(out[1], "second entry")
        self.assertNotIn("MIIfake", out[0])

    @unittest.skipUnless(CASES.exists(), "privacy-scrub golden cases not on this machine")
    def test_default_profile_redacts_everything_the_old_regex_did(self):
        rows = [json.loads(line) for line in CASES.read_text(encoding="utf-8").splitlines()]
        inputs = [
            row["input"] if "input" in row else base64.b64decode(row["input_b64"]).decode("utf-8", "replace")
            for row in rows if row["profile"] == "journal"
        ]
        self.assertTrue(inputs)
        for text, batched in zip(inputs, digest._scrub_all(inputs)):
            alone = subprocess.run(
                [str(INSTALLED), "--profile", "default", "--no-names"],
                input=text.encode("utf-8", "replace"), capture_output=True, check=True, timeout=30,
            ).stdout.decode("utf-8", "replace")
            self.assertEqual(batched, alone)
            for match in OLD_SECRET_RE.finditer(text):
                self.assertNotIn(match.group(0), batched)


if __name__ == "__main__":
    unittest.main()
