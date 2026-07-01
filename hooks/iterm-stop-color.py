#!/usr/bin/env python3
"""iTerm2 Stop-hook color — sets the pane color at the end of a turn.

Fast pure-Python, no model call, fires instantly after Stop. Three end-of-turn
states:

  amber  — waiting on the user: the last assistant message is a question or a
           waiting phrase (any '?' in the tail, or a known "want me to" / "let me
           know" phrase).
  navy   — still processing: a background task (agent/shell) is running, so the
           session will auto-continue when it finishes. Left untouched — the pane
           stays on the working navy set at UserPromptSubmit.
  reset  — full stop: the turn is done, it is NOT a question, and nothing is
           pending → the calm/neutral profile background (same color as
           SessionEnd), distinct from amber's "I need an answer."

Background-pending is read from the Stop hook's `background_tasks` field (each is
{id, type, status, ...}); a task counts as pending unless its status is terminal.
`session_crons` (scheduled future jobs) do NOT count — they aren't active now.

RE-ENTRANCY: an auditor that blocks at Stop re-invokes the assistant, firing Stop
again with `stop_hook_active=True`. `reset` fires ONLY on the turn's first Stop
(`stop_hook_active` falsy) so a re-entrant cycle can't clobber an amber an earlier
cycle set. amber may fire on any cycle — it always reflects a real "needs you".

RECURSION GUARD: exits 0 immediately if CLAUDE_AUDIT_NESTED=1. All paints route
through iterm-session-color.sh, which enforces the pane-ownership guard — a
child/subagent session's Stop cannot paint the owner's pane.
"""

import re
import subprocess
import sys

try:
    import _audit_common as ac
except Exception as _e:
    sys.stderr.write(f"iterm-stop-color: _audit_common import failed: {_e}\n")
    sys.exit(0)

COLOR_SCRIPT = str(ac.HOOKS_DIR / "iterm-session-color.sh")

# Checked case-insensitively against the tail of the last assistant message.
WAITING_PHRASES = [
    "let me know",
    "say 'done'",
    'say "done"',
    "reply with",
    "reply 'done'",
    'reply "done"',
    "want me to",
    "shall i",
    "would you like",
    "do you want",
    "once you",
    "when you",
    "ready to proceed",
    "go ahead?",
    "proceed?",
]


def is_waiting(text: str) -> bool:
    if not text:
        return False
    tail = text[-800:] if len(text) > 800 else text
    if re.search(r'\?', tail):
        return True
    tail_lower = tail.lower()
    return any(p in tail_lower for p in WAITING_PHRASES)


# A background task counts as "still pending" unless its status is one of these
# terminal values. Unknown/blank status → treated as pending (bias toward navy:
# never prematurely calm a pane that might still be working).
_TERMINAL_STATUS = {
    "completed", "complete", "failed", "cancelled", "canceled", "killed",
    "error", "errored", "done", "succeeded", "success", "timeout", "timed_out",
}


def has_pending_background(hook_input: dict) -> bool:
    """True if a background task will auto-continue this session — so the Stop is
    'still processing', not a full stop, and the pane stays navy. Reads the Stop
    hook's `background_tasks`; session_crons are ignored (scheduled, not active)."""
    tasks = hook_input.get("background_tasks") or []
    if not isinstance(tasks, list):
        return False
    return any(
        isinstance(t, dict) and str(t.get("status", "")).strip().lower() not in _TERMINAL_STATUS
        for t in tasks
    )


def _fire(state: str) -> None:
    try:
        subprocess.Popen(
            [COLOR_SCRIPT, state],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


def main() -> int:
    if ac.is_nested():
        return 0

    hook_input = ac.read_stdin_json()
    transcript_path = hook_input.get("transcript_path", "")
    last_msg = ac.extract_last_assistant_message(transcript_path)

    if is_waiting(last_msg):
        _fire("amber")
    elif not hook_input.get("stop_hook_active") and not has_pending_background(hook_input):
        # Genuine full stop — turn done, not a question, nothing pending, the
        # user's move → calm/neutral reset. Gated on the turn's first Stop
        # (stop_hook_active falsy) so a re-entrant auditor cycle can't clobber an
        # amber set earlier. Background pending → do nothing: stays working-navy.
        _fire("reset")
    return 0


if __name__ == "__main__":
    sys.exit(main())
