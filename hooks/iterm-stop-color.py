#!/usr/bin/env python3
"""iTerm2 Stop-hook color — signals, at the end of a turn, whose move it is.

Two end-states on a GENUINE hand-back:
  - amber   Claude is WAITING ON THE USER — it asked a question or needs a
            decision / approval before it can continue.
  - reset   Claude is DONE with nothing pending (a sign-off, a status report) —
            drop back to the profile default background. NOT navy: navy means
            "working," and a finished turn is not working.
  (navy itself is only ever set by UserPromptSubmit / auth_success — never here.)

"Waiting" is semantic, judged by Haiku (via _audit_common.run_judge): a keyword
match can't tell "Still need your two calls" (a real request, no '?') from
"Enjoy the harness" (a sign-off). A trailing '?' short-circuits to amber with no
model call. The judge is non-deterministic (no temperature control on `claude -p`),
so the prompt is biased conservative and judge errors fail to reset, not amber.

GUARD:
  - CLAUDE_AUDIT_NESTED=1 -> exit 0. Never run inside a judge subprocess; the
    Haiku call below spawns one, and its own Stop must not re-enter here.

RE-ENTRANCY (stop_hook_active): a single turn can Stop several times — when an
auditor blocks, Claude continues and Stops again (those later stops carry
stop_hook_active=True). The real question is sometimes asked in one of those
continuations (e.g. after the discipline auditor forces a note capture), so
AMBER must fire on ANY stop. But RESET fires ONLY on the first, genuine stop:
otherwise a note-capture continuation ending on a statement would clobber an
amber a question had legitimately set. Net: amber is sticky across a turn's
stops; reset only ever fires on the real hand-back.
"""

import subprocess
import sys

try:
    import _audit_common as ac
except Exception as _e:
    sys.stderr.write(f"iterm-stop-color: _audit_common import failed: {_e}\n")
    sys.exit(0)

COLOR_SCRIPT = str(ac.HOOKS_DIR / "iterm-session-color.sh")
HAIKU_TIMEOUT_SEC = 20
_MSG_TAIL_CHARS = 2000

JUDGE_PROMPT = """\
You are classifying the FINAL message Claude sent to the user at the end of its turn.

Decide whether Claude is WAITING ON THE USER: is Claude blocked, needing the user to answer or decide something before it can continue?

Answer true ONLY if the message contains an explicit question directed at the user, OR an explicit request for the user to choose / confirm / approve / supply something specific that Claude needs.

Answer false for EVERYTHING else. In particular, false includes:
- sign-offs and closing remarks ("enjoy", "you're all set", "glad it worked");
- status updates or reports of finished work;
- statements of fact or explanations;
- OPTIONAL, courtesy offers where Claude has finished and is not blocked
  ("if you want, I can...", "let me know if you need anything", "happy to help").
A mention of something the user COULD optionally do next is NOT waiting. When genuinely unsure, answer false.

Reply with ONLY a JSON object and nothing else: {"waiting": true} or {"waiting": false}

Claude's final message:
---
%s
---"""


def _fire(state: str) -> None:
    """Run iterm-session-color.sh SYNCHRONOUSLY and wait for it to finish.

    Do NOT Popen here. Popen returns in ~0.01s and leaves the .sh as an orphaned
    child mid-way through its 0.3s debounce sleep; Claude Code then reaps this hook
    and kills that orphan BEFORE it writes, so the colour never lands. Blocking
    until the .sh has written guarantees the byte is on the pty before this hook
    exits — nothing left to kill."""
    try:
        subprocess.run(
            [COLOR_SCRIPT, state],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=5,
        )
    except Exception:
        pass


def ends_with_question(text: str) -> bool:
    """Fast-path: the message effectively ends with '?' -> unambiguous ask, fire
    amber instantly with no model call. Strips trailing whitespace + markdown /
    punctuation closers first, because messages end on '?**', '?)', '?"' far more
    often than on a bare '?'. Anything this misses (a full sentence after the
    question) falls through to the Haiku judge."""
    if not text:
        return False
    return text.rstrip().rstrip('*_`~"\')]}>. \t\r\n').endswith("?")


def is_waiting_via_haiku(text: str) -> bool:
    """Semantic judgement. Fails safe to False on any judge error: a spurious
    amber is worse than a spurious reset for a 'your turn' signal, and the judge
    is non-deterministic, so we bias conservative."""
    if not text:
        return False
    result = ac.run_judge(JUDGE_PROMPT % text[-_MSG_TAIL_CHARS:], "haiku", HAIKU_TIMEOUT_SEC)
    return bool(result.get("waiting"))


def main() -> int:
    if ac.is_nested():
        return 0

    hook_input = ac.read_stdin_json()
    transcript_path = hook_input.get("transcript_path", "")
    last_msg = ac.extract_last_assistant_message(transcript_path)
    if not last_msg:
        return 0

    waiting = ends_with_question(last_msg) or is_waiting_via_haiku(last_msg)

    if waiting:
        # Question / request -> amber, on EVERY stop. When the discipline auditor
        # blocks and the continuation is where Claude actually asks the user
        # something, that stop carries stop_hook_active=True; firing here (rather
        # than skipping) is what lets that real question turn the pane amber.
        _fire("amber")
    elif not hook_input.get("stop_hook_active"):
        # Done, nothing pending -> reset to the profile default. ONLY on the
        # genuine first stop: on a re-entrant continuation we must NOT reset, or a
        # note-capture continuation ending on a statement would clobber an amber a
        # question legitimately set on the turn's first stop.
        _fire("reset")
    return 0


if __name__ == "__main__":
    sys.exit(main())
