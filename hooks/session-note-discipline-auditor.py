#!/usr/bin/env python3
"""Session-Note Discipline Auditor — Stop hook.

Rename-sync runs first: if the user /renamed the session so the note's title no
longer matches, the note is renamed on disk (original stamp preserved) and inbound
wikilinks are rewritten, before any of the checks below. Requires SESSION_NOTES_DIR.

Then checks, in order, on every assistant response (when PROJECT_PREFIX is set,
only when cwd is under that prefix — otherwise fires in all projects):

1. Plan-note diagram check (Python): a Plan note written in recent turns
   without a Mermaid block blocks immediately. No model call.

2. No-note safety net (Python): if the session is underway (>= MIN_ASSISTANT_TURNS),
   real Write/Edit activity has happened, and NO session note is registered for
   this session, CREATE one immediately, register it, and block ONCE telling Claude
   to capture the session so far. Requires SESSION_NOTES_DIR to be configured.

3. Capture-cadence check (Sonnet): if no *session note* was written anywhere in
   the window the judge is shown AND significant planning content occurred in it,
   nudge to capture it. The guard counts Write/Edit AND Bash appends (`cat >>`,
   `tee -a`), and is anchored to the judge's own window — see
   session_note_written_since().

No-ops for all three checks if SESSION_NOTES_DIR is not configured.

RECURSION GUARD: exits immediately if CLAUDE_AUDIT_NESTED=1.
FAIL-OPEN: any error exits 0. Never blocks a turn on a bug.
LATENCY: ~4s per Stop event when the judge runs; ~0.2s when the guard skips it.
Judge is Sonnet, not Haiku. Counter-intuitive but measured: on these auditor
prompts Haiku spent ~3,151 output tokens and ~38s to emit a small JSON object,
exceeded its own 30s timeout about half the time (a timeout yields no verdict at
all), and returned different verdicts run-to-run on identical input. Sonnet
answered in 13 output tokens and ~4s, deterministically. Sonnet is faster AND
cheaper here — output-token count swamps the per-token price difference. Stop
hooks run concurrently, so the slowest judge owns the turn's wall-clock. Do not
"optimize" these back to Haiku.
"""

import datetime
import json
import pathlib
import re
import sys

try:
    import _audit_common as ac
except Exception as _e:
    sys.stderr.write(f"session-note-discipline-auditor: _audit_common import failed: {_e}\n")
    sys.exit(0)


PROMPT_PATH = ac.PROMPTS_DIR / "session-note-discipline-auditor.md"
JUDGE_TIMEOUT_SEC = 15     # Sonnet lands in ~4s; this is a hang budget, not a working one
RECENT_TURNS = 8
PLAN_SCAN_TURNS = 8
MIN_ASSISTANT_TURNS = 4
CALIBRATION_MODE = True

TOUCH_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}

# Add repo-name overrides here when titlecase gets a name wrong.
# Example: "my-project" -> "MyProject"
REPO_TITLE_OVERRIDES = {}


def read_assistant_contents(transcript_path: str, n: int) -> list:
    """Return content block lists for the last n assistant turns."""
    if not transcript_path:
        return []
    try:
        lines = pathlib.Path(transcript_path).read_text().splitlines()
    except Exception:
        return []

    result = []
    for line in lines:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        msg = obj.get("message") or {}
        if not isinstance(msg, dict):
            continue
        if msg.get("role") != "assistant":
            continue
        model = msg.get("model", "")
        if model and not model.startswith("claude-"):
            continue
        content = msg.get("content")
        if isinstance(content, list):
            result.append(content)

    return result[-n:]


def scan_session(transcript_path: str):
    """One pass: (assistant_turn_count, had_substantive_write)."""
    if not transcript_path:
        return (0, False)
    try:
        lines = pathlib.Path(transcript_path).read_text().splitlines()
    except Exception:
        return (0, False)

    count = 0
    had_write = False
    for line in lines:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        msg = obj.get("message") or {}
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        model = msg.get("model", "")
        if model and not model.startswith("claude-"):
            continue
        count += 1
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") != "tool_use" or block.get("name") not in TOUCH_TOOLS:
                continue
            inp = block.get("input") or {}
            if inp.get("file_path") or inp.get("notebook_path"):
                had_write = True
    return (count, had_write)


def check_plan_note_missing_diagram(assistant_contents: list) -> str | None:
    """A Plan note written in recent turns without a Mermaid diagram → reason to block."""
    if ac.SESSION_NOTES_DIR is None:
        return None
    for content in assistant_contents:
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") != "tool_use":
                continue
            if block.get("name") not in TOUCH_TOOLS:
                continue
            tool_input = block.get("input", {})
            file_path = tool_input.get("file_path", "")
            if not file_path:
                continue
            fp = pathlib.Path(file_path)
            try:
                fp.relative_to(ac.SESSION_NOTES_DIR)
            except ValueError:
                continue
            if not fp.name.endswith(ac.PLAN_SUFFIX):
                continue
            try:
                current_content = fp.read_text()
            except Exception:
                continue
            if "```mermaid" not in current_content:
                return (
                    f"📊 Plan-note check — `{fp.name}` is missing a Mermaid diagram. "
                    "Every Plan note must include at minimum one workflow or sequence diagram. "
                    "Add one before continuing."
                )
    return None


# Matches an appending shell redirect. The append-only sentinel's deny message
# explicitly instructs appending with Bash `>>`, so Bash — not Write/Edit — is
# how session notes actually get written most of the time. A TOUCH_TOOLS-only
# check is blind to exactly the mechanism its sibling hook mandates, which is
# why this auditor nudged for content the note already held.
_BASH_APPEND_RE = re.compile(r">>|\btee\s+(?:-a\b|--append\b)")


def _bash_appends_session_note(cmd: str) -> bool:
    """True if a Bash command looks like an append to a session note.

    Heuristic by necessity: the target is frequently a shell variable
    (`F="… - Session.md"` … `cat >> "$F"`), which cannot be resolved without
    running the command — so this matches an append redirect plus a session-note
    filename anywhere in the same command. Read-only commands (wc/head/tail/cp/
    grep/find) name the note but carry no redirect, so they do not match.

    Deliberately biased toward over-matching: a false hit only costs silence,
    and a missed nudge is far cheaper than blocking a turn for nothing.
    """
    if not cmd or ac.SESSION_SUFFIX not in cmd:
        return False
    return bool(_BASH_APPEND_RE.search(cmd))


def session_note_written_since(transcript_path: str, start_line: int) -> bool:
    """True if a Session note was written at/after start_line — via a Write/Edit
    tool call OR a Bash append.

    Anchored to the judge's window start rather than a raw-entry count, so the
    guard can never see less than the judge it is silencing. Only a Session-note
    write buys silence; other notes or code writes do not.
    """
    if ac.SESSION_NOTES_DIR is None or not transcript_path:
        return False
    try:
        lines = pathlib.Path(transcript_path).read_text().splitlines()
    except Exception:
        return False

    for line in lines[start_line:]:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        msg = obj.get("message") or {}
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        model = msg.get("model", "")
        if model and not model.startswith("claude-"):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            name = block.get("name")
            tool_input = block.get("input") or {}
            if name == "Bash":
                if _bash_appends_session_note(tool_input.get("command") or ""):
                    return True
                continue
            if name not in TOUCH_TOOLS:
                continue
            file_path = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
            if not file_path:
                continue
            fp = pathlib.Path(file_path)
            try:
                fp.relative_to(ac.SESSION_NOTES_DIR)
            except ValueError:
                continue
            if fp.name.endswith(ac.SESSION_SUFFIX):
                return True
    return False


def no_note_already_nudged(session_id: str) -> bool:
    state_file = ac.SESSION_STATE_DIR / f"{session_id}-notecheck.json"
    try:
        return bool(json.loads(state_file.read_text()).get("no_note_nudged"))
    except Exception:
        return False


def mark_no_note_nudged(session_id: str) -> None:
    state_file = ac.SESSION_STATE_DIR / f"{session_id}-notecheck.json"
    try:
        ac.SESSION_STATE_DIR.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps({"no_note_nudged": True}))
    except Exception:
        pass


def feature_from_cwd(cwd: str) -> str:
    """Pretty repo/topic title for an auto-created note, from the cwd dirname.
    Override map first, else titlecase on - / _ separators."""
    name = pathlib.Path(cwd).name if cwd else ""
    if not name:
        return "Session"
    key = name.lower()
    if key in REPO_TITLE_OVERRIDES:
        return REPO_TITLE_OVERRIDES[key]
    parts = re.split(r"[-_]+", name)
    return " ".join(p[:1].upper() + p[1:] for p in parts if p) or name


def append_to_audit_log(msg: str, cwd: str, session_id: str) -> None:
    ts = datetime.datetime.now().strftime("%H:%M:%S")
    body = f"\n## {ts} — {msg}\n- Session: `{session_id}`\n"
    ac.append_log("Session-Note Auditor", "session-note-discipline-auditor", cwd, body)


def _block(reason: str, cwd: str, session_id: str) -> int:
    print(json.dumps({"decision": "block", "reason": reason}))
    append_to_audit_log(reason, cwd, session_id)
    return 0


def _clean() -> int:
    if CALIBRATION_MODE:
        print(json.dumps({"systemMessage": "📓 Session notes — current"}))
    return 0


def main() -> int:
    if ac.is_nested():
        return 0

    hook_input = ac.read_stdin_json()

    if hook_input.get("stop_hook_active"):
        return 0

    cwd = hook_input.get("cwd", "")
    transcript_path = hook_input.get("transcript_path", "")
    session_id = hook_input.get("session_id", "")
    last_assistant_message = ac.extract_last_assistant_message(transcript_path)

    # Rename-sync: if the user renamed the session (/rename) such that the note's
    # title no longer matches, rename the note on disk before anything else. Runs
    # ahead of the cwd/scope guards so it covers any session with a registered note;
    # no-ops cheaply when there's nothing to reconcile. Requires SESSION_NOTES_DIR.
    if ac.SESSION_NOTES_DIR is not None:
        renamed = ac.reconcile_session_note(session_id, transcript_path, cwd)
        if renamed:
            print(json.dumps({"systemMessage": f"📓 Session note renamed → {renamed}"}))
            return 0

    # Skip if a project prefix is configured and cwd doesn't match.
    if ac.PROJECT_PREFIX and not cwd.startswith(ac.PROJECT_PREFIX):
        return 0
    if not last_assistant_message:
        return 0

    # All three checks require SESSION_NOTES_DIR. Skip entirely if not configured.
    if ac.SESSION_NOTES_DIR is None:
        return 0

    # Check 1 — Plan note missing a Mermaid diagram (deterministic).
    diagram_reason = check_plan_note_missing_diagram(
        read_assistant_contents(transcript_path, PLAN_SCAN_TURNS))
    if diagram_reason:
        return _block(diagram_reason, cwd, session_id)

    # Check 2 — no session note for a substantive session: CREATE one, register it,
    # block once. Registration self-stops re-firing.
    assistant_turns, had_write = scan_session(transcript_path)
    note_registered = ac.get_session_note_path(session_id) is not None
    if (not note_registered and had_write
            and assistant_turns >= MIN_ASSISTANT_TURNS
            and not no_note_already_nudged(session_id)):
        mark_no_note_nudged(session_id)
        custom, ai = ac.effective_titles(transcript_path)
        name = ac.sanitize_component(custom or ai) or feature_from_cwd(cwd)
        repo = ac.repo_for(cwd)
        note_path = ac.create_session_note(repo, name)
        if note_path:
            stamp = pathlib.Path(note_path).name.split(" - ", 1)[0]
            ac.set_session_note_state(session_id, note_path=note_path, stamp=stamp,
                                      repo=repo, title=name)
            note_name = pathlib.Path(note_path).name
            msg = (f"📓 Started a session note for you — `{note_name}` — since this session has "
                   f"real build activity and nothing was captured yet. Capture what's happened "
                   f"so far before continuing, and rename it if `{name}` isn't the title you want.")
            return _block(msg, cwd, session_id)
        msg = ("📓 No session note yet and I couldn't auto-create one (session_notes_dir "
               "unreachable?). Start one before continuing.")
        return _block(msg, cwd, session_id)

    # Check 3 — capture cadence (Sonnet). Resolve the judge's window first, then
    # skip the judge entirely if the note was written anywhere inside it. Guard
    # and judge share one window by construction — they cannot disagree.
    turns_text, window_start = ac.extract_recent_turns_with_start(
        transcript_path, RECENT_TURNS)
    if not turns_text:
        return _clean()
    if session_note_written_since(transcript_path, window_start):
        return _clean()

    try:
        prompt_template = PROMPT_PATH.read_text()
    except Exception:
        return 0

    arguments = json.dumps({"turns": turns_text})
    full_prompt = prompt_template + "\n\n$ARGUMENTS:\n" + arguments

    result = ac.run_judge(full_prompt, "sonnet", JUDGE_TIMEOUT_SEC)
    if not result:
        return _clean()

    verdict = result.get("verdict", "")
    reason = result.get("reason", "").strip()
    if verdict == "nudge" and reason:
        return _block(f"📝 Session note — {reason}", cwd, session_id)

    return _clean()


if __name__ == "__main__":
    sys.exit(main())
