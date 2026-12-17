#!/usr/bin/env python3
"""Write a weekly Markdown digest of what agents wrote in the journal."""

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import time

import journal

PROMPT = """You are reading one week of a private journal that AI coding agents keep while working with {person}.
Write a short briefing for {person} with these sections, as Markdown with ### headings:
### About working with {person}
### Complaints and friction
### Open questions
### Ideas worth a look
Use only what the entries say. Cite each point with the entry id in backticks. Leave a section as "Nothing this week." when no entry supports it. Do not invent, soften or add advice of your own. Keep it under 300 words.

Entries (JSON Lines):
"""


class ScrubError(RuntimeError):
    """privacy-scrub did not return clean text, so the input must not be used."""


def _scrub_secrets(text):
    return _scrub_all([text])[0] if text else ""


def _scrub_all(texts):
    """Scrub each string as if alone, with one privacy-scrub --jsonl process."""
    if not texts:
        return []
    binary = os.environ.get("PRIVACY_SCRUB_BIN") or str(Path.home() / ".local/bin/privacy-scrub")
    # --jsonl refuses lone surrogates, so they become U+FFFD first.
    lines = "".join(
        json.dumps(t.encode("utf-16", "surrogatepass").decode("utf-16", "replace"), ensure_ascii=False) + "\n" for t in texts
    )
    try:
        done = subprocess.run(
            [binary, "--profile", "default", "--no-names", "--jsonl"],
            input=lines.encode("utf-8"), capture_output=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ScrubError(f"privacy-scrub did not run ({type(exc).__name__}: {binary})") from None
    if done.returncode != 0:
        raise ScrubError(f"privacy-scrub exited {done.returncode}: {binary}")
    try:
        answers = [json.loads(line) for line in done.stdout.splitlines()]
    except ValueError:
        raise ScrubError(f"privacy-scrub answered unreadable JSON: {binary}") from None
    if len(answers) != len(texts):
        raise ScrubError(f"privacy-scrub answered {len(answers)} of {len(texts)} strings: {binary}")
    for answer in answers:
        if not (isinstance(answer, dict) and isinstance(answer.get("text"), str) and isinstance(answer.get("changed"), bool)):
            raise ScrubError(f"privacy-scrub answered a record without text and changed: {binary}")
        if answer.get("refused") or answer.get("blocked"):
            raise ScrubError(f"privacy-scrub refused a string: {binary}")
    return [answer["text"] for answer in answers]


def _parse_iso_utc(raw):
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def load(root, since):
    entries = journal.read_entries(root / "entries")
    resolved = {entry["relates_to"] for entry in entries if entry["kind"] == "resolution"}
    since_dt = _parse_iso_utc(since) if isinstance(since, str) else since
    week = []
    for entry in entries:
        if entry["kind"] not in (*journal.WRITTEN_KINDS, "milestone"):
            continue
        entry_dt = _parse_iso_utc(entry.get("created_at"))
        if since_dt is not None and entry_dt is not None:
            if entry_dt >= since_dt:
                week.append(entry)
        elif str(entry.get("created_at") or "") >= str(since):
            week.append(entry)
    open_questions = [entry for entry in entries if entry["kind"] == "question" and entry["id"] not in resolved]
    return sorted(week, key=lambda entry: (_parse_iso_utc(entry.get("created_at")) or datetime.min.replace(tzinfo=timezone.utc))), open_questions


DEFAULT_CMD = [
    "claude", "--print", "--model", "sonnet", "--setting-sources", "project", "--no-session-persistence",
]


def _summarizer_commands():
    override = (os.environ.get("AGENT_JOURNAL_SUMMARIZER_CMD") or "").strip()
    if not override:
        return [("Sonnet", DEFAULT_CMD)]
    try:
        parts = shlex.split(override)
    except ValueError:
        parts = []
    cmds = [(parts[0], parts)] if parts else []
    if os.environ.get("AGENT_JOURNAL_SUMMARIZER_FALLBACK_CLAUDE") == "1":
        cmds.append(("Sonnet", DEFAULT_CMD))
    return cmds


def _close_pipes(proc):
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        if pipe is not None:
            try:
                pipe.close()
            except OSError:
                pass


def _signal_process_group(proc, sig):
    if os.name == "posix" and isinstance(getattr(proc, "pid", None), int) and proc.pid > 0:
        try:
            os.killpg(proc.pid, sig)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    if sig == signal.SIGKILL:
        proc.kill()
    else:
        proc.terminate()


class DigestTerminated(BaseException):
    """Raised when digest receives a termination signal while summarizing."""


def _terminate_and_reap(proc):
    _signal_process_group(proc, signal.SIGTERM)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        _signal_process_group(proc, signal.SIGKILL)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
    finally:
        _close_pipes(proc)


def _run_with_graceful_timeout(cmd, *, prompt, env, timeout_secs):
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        cwd="/",
        start_new_session=(os.name == "posix"),
    )
    terminated = {"sig": None}
    prev_sigterm = None
    if os.name == "posix":
        try:
            def _forward_sigterm(signum, _frame):
                terminated["sig"] = signum
                _signal_process_group(proc, signum)
                raise DigestTerminated(signum)
            prev_sigterm = signal.signal(signal.SIGTERM, _forward_sigterm)
        except ValueError:
            prev_sigterm = None

    try:
        stdout, stderr = proc.communicate(input=prompt, timeout=timeout_secs)
        if terminated["sig"] is not None:
            raise DigestTerminated(terminated["sig"])
        return proc.returncode, stdout, stderr or ""
    except DigestTerminated:
        _terminate_and_reap(proc)
        raise
    except subprocess.TimeoutExpired:
        _terminate_and_reap(proc)
        return None, "", f"timed out after {timeout_secs:.1f}s"
    finally:
        if prev_sigterm is not None:
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
            except ValueError:
                pass


def _summary_credit():
    override = (os.environ.get("AGENT_JOURNAL_SUMMARIZER_CMD") or "").strip()
    if override:
        return "_Summary generated automatically from the entries below; check the cited ids._"
    return "_Written by Sonnet from the entries below; check the cited ids._"


def summarize(entries, person, *, timeout_secs=450):
    written = [entry for entry in entries if entry["kind"] in journal.WRITTEN_KINDS]
    if not written:
        return None
    free_text = ("body", "goal", "project")
    try:
        clean = iter(_scrub_all([entry.get(key) or "" for entry in written for key in free_text]))
    except ScrubError as exc:
        print(f"agent-journal digest: summary withheld, {exc}", file=sys.stderr)
        return None
    written = [
        {"id": entry["id"], "kind": entry["kind"], "client": entry["client"], **{key: next(clean) for key in free_text}}
        for entry in written
    ]
    prompt = PROMPT.format(person=person) + "\n".join(json.dumps(entry) for entry in written)
    env = dict(os.environ, AGENT_JOURNAL_HEADLESS="1", ASK_CALLER="agent-journal-digest")
    deadline = time.monotonic() + timeout_secs
    for _label, cmd in _summarizer_commands():
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            print(f"agent-journal digest: deadline exhausted before {cmd[0]}", file=sys.stderr)
            break
        try:
            returncode, stdout, stderr = _run_with_graceful_timeout(
                cmd, prompt=prompt, env=env, timeout_secs=remaining,
            )
        except (OSError, ValueError) as exc:
            print(f"agent-journal digest: {cmd[0]} failed to launch: {exc}", file=sys.stderr)
            continue
        if returncode == 0 and stdout.strip():
            return stdout.strip()
        try:
            err_snippet = _scrub_secrets(" ".join((stderr or "").split()))[:200]
        except ScrubError:
            err_snippet = "stderr withheld, privacy-scrub failed"
        print(
            f"agent-journal digest: {cmd[0]} returned rc={returncode}"
            + (f" ({err_snippet})" if err_snippet else ""),
            file=sys.stderr,
        )
    return None


def render(entries, open_questions, summary, start, end, summary_note=None, summary_failed=False):
    lines = [f"# Agent journal, {start:%b %-d} to {end:%b %-d, %Y}", ""]
    written = [entry for entry in entries if entry["kind"] in journal.WRITTEN_KINDS]
    sessions = {(entry.get("session") or "").split("/")[0] for entry in written}
    lines += [f"{len(written)} entries from {len(sessions)} sessions; "
              f"{sum(entry['kind'] == 'milestone' for entry in entries)} pull request milestones.", ""]
    if summary:
        credit = summary_note or _summary_credit()
        lines += ["## Summary", "", credit, "", summary, ""]
    elif summary_failed and written:
        lines += ["## Summary", "", "_Summary unavailable for this run (see `com.agent-journal.digest.err.log`)._", ""]
    if open_questions:
        lines += ["## Open questions", ""]
        lines += [f"- `{entry['id'][:8]}` {entry['body'].strip()} ({Path(entry['project']).name})" for entry in open_questions[:15]]
        if len(open_questions) > 15:
            lines.append(f"- _(+{len(open_questions) - 15} more open questions)_")
        lines.append("")
    lines += ["## Entries", ""]
    for entry in written:
        dt_utc = _parse_iso_utc(entry.get("created_at"))
        when = dt_utc.strftime("%Y-%m-%d %H:%M") if dt_utc is not None else entry["created_at"][:16].replace("T", " ")
        where = Path(entry["project"]).name or entry["project"]
        goal = f", {entry['goal']}" if entry.get("goal") else ""
        goal += f" · form: {entry['form']}" if entry.get("form") else ""
        lines += [f"### {when} UTC · {entry['client']} · {entry['kind']} · {where}{goal} · `{entry['id'][:8]}`", "",
                  entry["body"].strip(), ""]
    return "\n".join(lines)


def _atomic_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=os.environ.get("AGENT_JOURNAL_DIR") or journal.DEFAULT_ROOT)
    parser.add_argument("--out", required=True, help="folder for the weekly digest files")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--no-summary", action="store_true", help="skip the model-written summary")
    args = parser.parse_args()
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=args.days)
    root = Path(args.root).expanduser().resolve()
    entries, open_questions = load(root, start.isoformat().replace("+00:00", "Z"))
    from adapter import person
    try:
        summary = None if args.no_summary else summarize(entries, person())
    except DigestTerminated:
        return 128 + signal.SIGTERM
    summary_failed = (not args.no_summary) and (summary is None)
    out = Path(args.out).expanduser()
    year, week, _ = start.astimezone().isocalendar()
    path = out / f"{year}-W{week:02d}.md"
    _atomic_write(path, render(entries, open_questions, summary, start.astimezone(), end.astimezone(), summary_failed=summary_failed))
    print(path)


if __name__ == "__main__":
    sys.exit(main())
