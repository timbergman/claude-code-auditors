#!/usr/bin/env python3
"""iTerm2 Stop-hook color — at the end of a turn, flags whether it's the user's move.

This hook has exactly two outcomes:
  - amber     Claude is WAITING ON THE USER — it asked a question or needs a decision /
              approval before it can continue. Fired on ANY stop (including re-entrant
              ones), so a question asked in an auditor-forced continuation still lands.
  - (nothing) Not waiting -> leave the pane on working-navy and return.

It DELIBERATELY never fires reset. "Turn done, settle to the calm profile default" is
owned by the idle_prompt Notification (iterm-session-color.sh), which fires 60s after a
turn GENUINELY ends with the user not responding — and, unlike Stop, never during an
auditor-forced continuation (the session isn't idle then). Firing reset on Stop painted
"done" onto panes that an auditor immediately sent back to work, with no path back to
navy. Moving it to idle_prompt fixes that at the root and handles pending background
tasks for free: a pending task keeps the session non-idle, so idle_prompt (and thus the
settle-to-reset) simply doesn't fire until the work is actually finished.

"Waiting" is semantic, judged by Haiku (via _audit_common.run_judge): a keyword match
can't tell "Still need your two calls" (a real request, no '?') from "Enjoy the harness"
(a sign-off). A trailing '?' short-circuits to amber with no model call. The judge is
non-deterministic (no temperature control on `claude -p`), so it is biased conservative;
a judge error fails to "not waiting" (leave navy), never to a spurious amber.

Navy itself is only ever set by UserPromptSubmit / auth_success — never here.

GUARD:
  - CLAUDE_AUDIT_NESTED=1 -> exit 0. Never run inside a judge subprocess; the
    Haiku call below spawns one, and its own Stop must not re-enter here.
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

    # Use the last_assistant_message Claude Code passes in the hook input. Reading it from
    # the transcript instead races the async transcript write: at Stop time the final text
    # often isn't flushed yet, so the last transcript entry is the preceding tool_use marker
    # ("[tool_use: Bash]"), which the judge reads as not-waiting — so amber never fired. The
    # transcript read is kept only as a fallback for a Claude Code that omits the field.
    lam = hook_input.get("last_assistant_message")
    if isinstance(lam, str):
        last_msg = lam.strip()
    elif isinstance(lam, dict):
        last_msg = ac.flatten_content(lam).strip()
    else:
        last_msg = ""
    if not last_msg:
        last_msg = ac.extract_last_assistant_message(hook_input.get("transcript_path", ""))
    if not last_msg:
        return 0

    if ends_with_question(last_msg) or is_waiting_via_haiku(last_msg):
        # Question / request -> amber, on EVERY stop (including re-entrant ones). When an
        # auditor blocks and the continuation is where Claude actually asks the user
        # something, that stop carries stop_hook_active=True; firing here is what lets
        # that real question turn the pane amber.
        _fire("amber")
    # else: do NOTHING — a not-waiting stop leaves the pane on working-navy. The
    # "turn done, settle to calm" reset is owned by the idle_prompt Notification (see the
    # module docstring / iterm-session-color.sh), which fires only when the turn GENUINELY
    # ended and the user has been idle 60s — never during an auditor-forced continuation.
    return 0


if __name__ == "__main__":
    sys.exit(main())
