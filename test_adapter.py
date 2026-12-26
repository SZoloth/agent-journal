import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent


class AdapterTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cwd = Path(self.temp.name)
        # Force the hooks on: headless() would find a `claude -p` among this process's own parents in some shells.
        self.env = dict(os.environ, AGENT_JOURNAL_DIR=str(self.cwd / "data"), AGENT_JOURNAL_HEADLESS="0")

    def run_script(self, script, *args, payload=None, check=True):
        return subprocess.run(
            [sys.executable, str(HERE / script), *args], cwd=self.cwd, env=self.env,
            input=json.dumps(payload) if payload is not None else "", text=True,
            capture_output=True, check=check,
        )

    def entries(self, kind):
        return [json.loads(line) for line in self.run_script("journal.py", "list", "--kind", kind).stdout.splitlines()]

    def test_startup_offers_a_repeatable_freeform_note_command(self):
        payload = {"hook_event_name": "SessionStart", "source": "startup", "session_id": "thread-1",
                   "cwd": str(self.cwd)}
        reply = self.run_script("adapter.py", "hook", "codex", payload=payload)
        context = json.loads(reply.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("--kind reflection", context)
        line = next(line for line in context.splitlines() if "journal.py add " in line)
        bodies = ["This alias is confusing.", "Idea: surface the project name."]
        for body in bodies:
            subprocess.run(shlex.split(line), input=body, text=True, check=True, capture_output=True, env=self.env)
        self.assertEqual({note["body"] for note in self.entries("note")}, set(bodies))

    def test_subagent_start_offers_only_a_plain_note_command(self):
        # The diary-style invite got Sonnet 5.5 subagents blocked by the reasoning_extraction safeguard.
        payload = {"hook_event_name": "SubagentStart", "session_id": "thread-1", "agent_id": "agent-7",
                   "cwd": str(self.cwd)}
        reply = self.run_script("adapter.py", "hook", "claude", payload=payload)
        context = json.loads(reply.stdout)["hookSpecificOutput"]["additionalContext"]
        for phrase in ("diary", "unfiltered", "own voice", "working with", "form, if you want it"):
            self.assertNotIn(phrase, context)
        line = next(line for line in context.splitlines() if "journal.py add " in line)
        self.assertIn("--session thread-1/agent-7", line)
        self.assertNotIn("--form", line)
        subprocess.run(shlex.split(line), input="The fixture path is stale.", text=True, check=True,
                       capture_output=True, env=self.env)
        self.assertEqual([note["body"] for note in self.entries("note")], ["The fixture path is stale."])

    def test_hooks_record_lifecycle_and_offer_scoped_commands(self):
        for client in ("codex", "claude"):
            payload = {
                "hook_event_name": "SessionStart", "source": "startup", "session_id": "thread-1",
                "cwd": str(self.cwd), "transcript_path": "PRIVATE_TRANSCRIPT", "prompt": "PRIVATE_PROMPT",
            }
            result = self.run_script("adapter.py", "hook", client, payload=payload)
            context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn(f"--client {client} --session thread-1", context)
            self.assertIn("questions --limit 3 --project", context)
            self.assertNotIn("PRIVATE_", context)
            for _ in range(2):
                result = self.run_script("adapter.py", "hook", client, payload={**payload, "hook_event_name": "Stop", "source": None})
                self.assertEqual(json.loads(result.stdout), {})
        self.assertEqual(self.entries("lifecycle"), [])
        events = (self.cwd / "data" / "events.jsonl").read_text()
        self.assertEqual(events.count('"SessionStart"'), 2)
        self.assertEqual(events.count('"Stop"'), 4)
        self.assertNotIn("PRIVATE_", events)

    def stop(self, client="claude", session="thread-1", **extra):
        payload = {"hook_event_name": "Stop", "session_id": session, "cwd": str(self.cwd), **extra}
        return json.loads(self.run_script("adapter.py", "hook", client, payload=payload).stdout)

    def test_stop_asks_once_for_an_entry_after_enough_turns(self):
        self.assertEqual(self.stop(), {})
        self.assertEqual(self.stop(), {})
        reply = self.stop()
        self.assertEqual(reply["decision"], "block")
        line = next(line for line in reply["reason"].splitlines() if "journal.py add " in line)
        self.assertIn("--session thread-1", line)
        self.assertEqual(self.stop(), {})
        self.assertEqual(self.stop(stop_hook_active=True), {})

    def test_stop_stays_quiet_when_the_session_already_wrote(self):
        subprocess.run([sys.executable, str(HERE / "journal.py"), "add", "--client", "claude",
                        "--session", "thread-2", "--project", str(self.cwd)],
                       input="A gripe", text=True, env=self.env, check=True, capture_output=True)
        for _ in range(4):
            self.assertEqual(self.stop(session="thread-2"), {})

    def test_gemini_stop_never_blocks(self):
        for _ in range(4):
            self.assertEqual(self.stop(client="gemini", session="thread-3"), {})

    def test_headless_runs_record_nothing(self):
        self.env["AGENT_JOURNAL_HEADLESS"] = "1"
        payload = {"hook_event_name": "SessionStart", "source": "startup", "session_id": "bot", "cwd": str(self.cwd)}
        self.assertEqual(json.loads(self.run_script("adapter.py", "hook", "codex", payload=payload).stdout), {})
        for _ in range(4):
            self.assertEqual(self.stop(session="bot"), {})
        self.assertFalse((self.cwd / "data" / "events.jsonl").exists())

    def test_headless_zero_forces_hooks_on_for_safeguard_probes(self):
        self.env.update(AGENT_JOURNAL_HEADLESS="0", CLAUDE_CODE_ENTRYPOINT="sdk-cli")
        payload = {"hook_event_name": "SessionStart", "source": "startup", "session_id": "probe", "cwd": str(self.cwd)}
        reply = json.loads(self.run_script("adapter.py", "hook", "claude", payload=payload).stdout)
        self.assertIn("journal.py add", reply["hookSpecificOutput"]["additionalContext"])

    def test_hook_failure_logs_the_cause_without_the_payload(self):
        (self.cwd / "data").mkdir()
        (self.cwd / "data" / "events.jsonl").mkdir()  # make the event log unwritable
        payload = {"hook_event_name": "SessionStart", "source": "startup", "session_id": "s",
                   "cwd": str(self.cwd), "prompt": "PRIVATE_PROMPT"}
        reply = json.loads(self.run_script("adapter.py", "hook", "claude", payload=payload).stdout)
        self.assertIn("hook-errors.log", reply["systemMessage"])
        log = (self.cwd / "data" / "hook-errors.log").read_text()
        self.assertIn("IsADirectoryError", log)
        self.assertNotIn("PRIVATE_", log)

    def test_each_session_draws_one_form_and_records_it(self):
        payload = {"hook_event_name": "SessionStart", "source": "startup", "session_id": "thread-9", "cwd": str(self.cwd)}
        first = json.loads(self.run_script("adapter.py", "hook", "claude", payload=payload).stdout)
        again = json.loads(self.run_script("adapter.py", "hook", "claude", payload=payload).stdout)
        context = first["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(context, again["hookSpecificOutput"]["additionalContext"])
        self.assertIn("This session's form, if you want it:", context)
        line = next(line for line in context.splitlines() if "journal.py add " in line)
        form = shlex.split(line)[shlex.split(line).index("--form") + 1]
        subprocess.run(shlex.split(line), input="Dear you,", text=True, env=self.env, check=True, capture_output=True)
        entry, = self.entries("note")
        self.assertEqual(entry["form"], form)

    def test_headless_command_detection(self):
        sys.path.insert(0, str(HERE))
        from adapter import is_headless_command
        for args in ("claude -p hi", "/usr/local/bin/claude --print --model sonnet", "codex exec 'do it'",
                     "zsh -c 'claude -p x'", "gemini -p hi"):
            self.assertTrue(is_headless_command(args), args)
        for args in ("claude", "claude --resume abc", "codex", "codex app-server", "python3 adapter.py hook codex"):
            self.assertFalse(is_headless_command(args), args)

    def test_settings_install_replay_and_uninstall_preserve_other_hooks(self):
        path = self.cwd / "settings.json"
        original = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "other"}]}]}, "env": {"EXAMPLE": "value"}}
        path.write_text(json.dumps(original))
        args = ("setup_hooks.py", "claude", "--settings", str(path))
        self.run_script(*args)
        installed = path.read_bytes()
        self.run_script(*args)
        self.assertEqual(path.read_bytes(), installed)
        self.assertEqual(len(json.loads(installed)["hooks"]["Stop"]), 2)
        self.run_script(*args, "--remove")
        self.assertEqual(json.loads(path.read_bytes()), original)

    @staticmethod
    def have_jq():
        return os.access("/usr/bin/jq", os.X_OK) or shutil.which("jq") is not None

    def test_post_tool_gate_without_jq_forwards_everything(self):
        tools = self.cwd / "bin"
        tools.mkdir()
        for name in ("cat", "dirname"):  # the only external commands the gate and the fake interpreter use
            (tools / name).symlink_to(shutil.which(name))
        env = dict(self.env, PATH=str(tools), AGENT_JOURNAL_JQ="/nonexistent/jq")
        got = self.run_gate({"tool_name": "Bash", "tool_input": {"command": "ls -la"}}, env=env)
        self.assertIsNotNone(got)
        self.assertIn('"command":"ls -la"', got)  # the full payload reached the interpreter
        self.assertIn("adapter.py hook claude", got)

    def fake_python(self):
        """A fake interpreter that records its stdin and arguments in a marker file."""
        marker = self.cwd / "python-started"
        fake = self.cwd / "fake-python"
        fake.write_text("#!/bin/sh\n" + f"cat > '{marker}'\n" + "printf '%s' \"$1 $2 $3\" >> " + f"'{marker}'\n")
        fake.chmod(0o700)
        return fake

    def run_gate(self, payload, client="claude", env=None):
        """Run posttool_gate.sh with the fake interpreter; returns what it recorded, or None if it never started."""
        marker = self.cwd / "python-started"
        marker.unlink(missing_ok=True)
        fake = self.fake_python()
        subprocess.run(["/bin/sh", str(HERE / "posttool_gate.sh"), str(fake), client], env=env or self.env,
                       input=json.dumps(payload, separators=(",", ":")), text=True, check=True, timeout=10)
        return marker.read_text() if marker.exists() else None

    def test_post_tool_gate_skips_python_for_non_gh_commands(self):
        base = {"hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": "t", "cwd": str(self.cwd),
                "tool_response": {"stdout": ""}}
        if self.have_jq():  # the fast path needs jq; without it every payload goes to the adapter (tested below)
            for command in ("ls -la", "git status", "echo 'gh pr create'", "cd x && gh pr create", "python3 -c 'gh'"):
                self.assertIsNone(self.run_gate({**base, "tool_input": {"command": command}}), command)
        # Anything the gate can't decide goes to the adapter: escaped text, decoys, odd shapes, broken JSON.
        marker = self.cwd / "python-started"
        self.fake_python()
        tricky = (
            json.dumps({**base, "tool_input": {"command": "gh pr create --fill"}}, ensure_ascii=True)
            .replace('"gh pr', '"\\u0067h pr'),
            json.dumps({**base, "other": {"command": "ls"}, "tool_input": {"command": "gh pr create"}})
            .replace('"command": "gh', '"command":\t"gh'),
            json.dumps({**base, "tool_input": {"command": ["gh", "pr", "create"]}}),
            "not json at all",
        )
        for text in tricky:
            marker.unlink(missing_ok=True)
            subprocess.run(["/bin/sh", str(HERE / "posttool_gate.sh"), str(self.cwd / "fake-python"), "claude"],
                           input=text, text=True, check=True, timeout=10)
            self.assertTrue(marker.exists(), text)
        started = self.run_gate({**base, "tool_input": {"command": "gh pr create --fill"}})
        self.assertIsNotNone(started)
        self.assertIn('"gh pr create --fill"', started)  # the payload reaches the adapter unchanged
        self.assertIn("adapter.py hook claude", started)
        marker = self.cwd / "python-started"
        spaced = json.dumps({**base, "tool_input": {"command": "gh pr merge 1"}})  # Python-style ", " spacing
        tabbed = spaced.replace('"command": "gh', '"command":\t"gh')  # unusual encoding: must not be dropped
        for payload_text in (spaced, tabbed):
            marker.unlink(missing_ok=True)
            subprocess.run(["/bin/sh", str(HERE / "posttool_gate.sh"), str(self.cwd / "fake-python"), "codex"],
                           input=payload_text, text=True, check=True, timeout=10)
            got = marker.read_text()
            self.assertIn("gh pr merge 1", got)
            self.assertIn("adapter.py hook codex", got)

    def test_installer_gates_tool_hook_and_replaces_legacy_group(self):
        path = self.cwd / "settings.json"
        legacy_cmd = shlex.join(["/some/other/python3", str(HERE / "adapter.py"), "hook", "claude"])
        legacy = {"hooks": [{"type": "command", "command": legacy_cmd, "timeout": 12}], "matcher": "Bash"}
        path.write_text(json.dumps({"hooks": {"PostToolUse": [legacy]}}))
        self.run_script("setup_hooks.py", "claude", "--settings", str(path))
        groups = json.loads(path.read_text())["hooks"]["PostToolUse"]
        self.assertEqual(len(groups), 1)
        self.assertIn("posttool_gate.sh", groups[0]["hooks"][0]["command"])
        self.run_script("setup_hooks.py", "claude", "--settings", str(path), "--remove")
        self.assertNotIn("PostToolUse", json.loads(path.read_text()).get("hooks", {}))
        # A customized hook (wrapper, other timeout, extra fields) is never treated as ours.
        custom = {"hooks": [{"type": "command", "command": shlex.join(["/usr/local/bin/wrap", str(HERE / "adapter.py"),
                  "hook", "claude"]), "timeout": 60, "statusMessage": "x"}], "matcher": "Bash"}
        path.write_text(json.dumps({"hooks": {"PostToolUse": [custom]}}))
        self.run_script("setup_hooks.py", "claude", "--settings", str(path))
        self.assertIn(custom, json.loads(path.read_text())["hooks"]["PostToolUse"])
        self.run_script("setup_hooks.py", "claude", "--settings", str(path), "--remove")
        self.assertEqual(json.loads(path.read_text())["hooks"]["PostToolUse"], [custom])

    def test_pr_records_verified_state_and_never_records_failed_lookup(self):
        url = "https://github.com/acme/example/pull/42"
        gh = self.cwd / "gh"
        gh.write_text("#!/bin/sh\n" + f"test \"$3\" = '{url}' || exit 1\n" +
                      f"printf '%s\\n' '{json.dumps({'url': url, 'state': 'OPEN'})}'\n")
        gh.chmod(0o700)
        self.env["PATH"] = str(self.cwd) + os.pathsep + self.env["PATH"]
        args = ("adapter.py", "pr", "--client", "codex", "--session", "thread-1")
        first = self.run_script(*args, url).stdout
        self.assertEqual(self.run_script(*args, url).stdout, first)
        self.assertEqual(self.run_script(*args, url[:-2] + "99", check=False).returncode, 1)
        entries = self.entries("milestone")
        self.assertEqual(len(entries), 1)
        self.assertIn(url, entries[0]["body"])

    def test_post_tool_hook_records_real_pr_receipts_once(self):
        url = "https://github.com/acme/example/pull/42"
        gh = self.cwd / "gh"
        gh.write_text("#!/bin/sh\n" + f"test \"$3\" = '{url}' || exit 1\n" +
                      f"printf '%s\\n' '{json.dumps({'url': url, 'state': 'MERGED'})}'\n")
        gh.chmod(0o700)
        self.env["PATH"] = str(self.cwd) + os.pathsep + self.env["PATH"]
        payload = {"hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": "test",
                   "cwd": str(self.cwd), "tool_input": {"command": f"gh pr merge '{url}' --squash"},
                   "tool_response": "Process exited with code 0\nOutput:\n"}
        for wrong in (
            {**payload, "tool_response": "Process exited with code 1\nOutput:\n"},
            {**payload, "tool_input": {"command": f"gh pr merge '{url}' && echo done"}},
            {**payload, "tool_input": {"command": f"gh pr merge '{url}' --help"}},
            {**payload, "tool_name": "Read"},
        ):
            self.run_script("adapter.py", "hook", "codex", payload=wrong)
        self.assertEqual(self.entries("milestone"), [])
        for _ in range(2):
            result = self.run_script("adapter.py", "hook", "codex", payload=payload)
            self.assertIn("journal.py add", json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"])
        entry, = self.entries("milestone")
        self.assertIn("pull request merged", entry["body"])


if __name__ == "__main__":
    unittest.main()
