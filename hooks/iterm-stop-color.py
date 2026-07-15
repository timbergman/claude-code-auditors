#!/usr/bin/env python3
"""iTerm2 Stop-hook color — at the end of a turn, flags whether it's the user's move.

This hook has exactly two outcomes, and every stop it judges paints one of them (the sole
no-paint path is an unreadable/absent final message — no data, no opinion). Stop is the one
event that fires at every turn boundary, which makes it the reconciliation point for the
whole colour state machine — whatever a mid-turn painter left on the pane, the next Stop
overrides with ground truth.
  - amber     Claude is WAITING ON THE USER — it asked a question or needs a decision /
              approval before it can continue. Fired on ANY stop (including re-entrant
              ones), so a question asked in an auditor-forced continuation still lands.
  - engaged   Not waiting -> working-navy.

WHY NOT-WAITING PAINTS RATHER THAN NO-OPS. This branch used to return without painting,
on the assumption that "not waiting" implies the pane is ALREADY navy. It isn't, whenever
something painted amber EARLIER IN THE SAME TURN — and two painters do exactly that:
  - this hook, on a re-entrant stop, when a Stop-auditor then BLOCKS and forces a
    continuation (no UserPromptSubmit fires on a continuation, so nothing repainted navy);
  - the sentinels (bash / blind-compliance / session-note-append-only), which fire `authz`
    -> amber on a deny that Claude may then work around without ever asking the user.
Amber was one-way: nothing downstream of those repainted navy, and the idle-settle holds
amber deliberately (your move), so a working pane sat amber until the NEXT user prompt.
Captured directly: an amber stop at 07:40:47, a session-note-auditor block 2s later, and a
not-waiting continuation stop at 07:41:43 that painted nothing — pane stayed amber for the
11 minutes a background subagent kept working. Painting navy here makes Stop total, which
fixes both painters at the source rather than teaching each one to clean up after itself.

It DELIBERATELY never fires reset — navy is as far as the not-waiting branch goes. "Turn
done, settle to the calm profile default" is owned by the idle_prompt Notification
(iterm-session-color.sh), which fires ~60s after a turn GENUINELY ends with the user not
responding — and, unlike Stop, never during an auditor-forced continuation (the session
isn't idle then). Firing reset on Stop painted "done" onto panes that an auditor
immediately sent back to work, with no path back to navy; moving it to idle_prompt fixes
that at the root. Navy here is safe where reset was not: a genuinely-finished turn lands
on navy + state `engaged`, which idle_prompt then settles normally 60s later.

BACKGROUND SUBAGENTS. As of Claude Code v2.1.198, subagents run in the BACKGROUND by
default. idle_prompt fires ~60s after the MAIN thread goes idle EVEN WHILE a background
subagent is still running (measured directly: idle_prompt fired with a `sleep 120`
subagent still in-flight) — so it is NOT "handled for free," and a naive settle would
paint "done" onto a pane that is still working. To prevent that, this Stop hook maintains
a per-session marker `/tmp/cc-bgpending-<session_id>` from the Stop input's
`background_tasks` (which DOES list running subagents, `type:"subagent"/status:"running"`).
iterm-session-color.sh's idle-settle reads that marker — both events carry session_id —
and stays working-navy while it exists. The marker self-clears on the auto-continue Stop
(`background_tasks=[]`) that fires when the last subagent finishes.

"Waiting" is semantic, judged by Sonnet (via _audit_common.run_judge): a keyword match
can't tell "Still need your two calls" (a real request, no '?') from "Enjoy the harness"
(a sign-off). A trailing '?' short-circuits to amber with no model call. The judge is
non-deterministic (no temperature control on `claude -p`), so it is biased conservative;
a judge error fails to "not waiting" (leave navy), never to a spurious amber.

Navy itself is only ever set by UserPromptSubmit / auth_success — never here.

GUARD:
  - CLAUDE_AUDIT_NESTED=1 -> exit 0. Never run inside a judge subprocess; the
    judge call below spawns one, and its own Stop must not re-enter here.
"""

import os
import subprocess
import sys

try:
    import _audit_common as ac
except Exception as _e:
    sys.stderr.write(f"iterm-stop-color: _audit_common import failed: {_e}\n")
    sys.exit(0)

COLOR_SCRIPT = str(ac.HOOKS_DIR / "iterm-session-color.sh")
# Sonnet, not Haiku: Stop hooks run concurrently, so the slowest one owns the
# turn's wall-clock. Haiku spent ~38s and 3,151 output tokens emitting a small
# JSON object on a comparable auditor prompt (Sonnet: ~4s, 13 tokens), so a Haiku
# judge here silently set the floor for EVERY stop no matter how fast the sibling
# auditors got. Sonnet is faster and cheaper here.
JUDGE_TIMEOUT_SEC = 15
_MSG_TAIL_CHARS = 2000

# Per-session background-pending marker — the bridge that keeps a pane working-navy while
# a background subagent runs (see the module docstring). Keyed on session_id because that
# is the only field carried by BOTH the Stop input (which lists background_tasks) and the
# idle_prompt Notification (whose payload has no background field).
_BG_MARKER = "/tmp/cc-bgpending-%s"

# A background task counts as "still pending" unless its status is one of these terminal
# values. Unknown/blank status -> treated as pending (bias toward navy: never prematurely
# calm a pane that might still be working).
_TERMINAL_STATUS = {
    "completed", "complete", "failed", "cancelled", "canceled", "killed",
    "error", "errored", "done", "succeeded", "success", "timeout", "timed_out",
}


def has_pending_background(hook_input: dict) -> bool:
    """True if a background task (e.g. a v2.1.198+ background subagent) is still running,
    so the session will auto-continue when it finishes and the pane must stay working-navy.
    Reads the Stop input's `background_tasks` (each {id, type, status, ...}); `session_crons`
    (scheduled future jobs) do NOT count — they aren't active now."""
    tasks = hook_input.get("background_tasks") or []
    if not isinstance(tasks, list):
        return False
    return any(
        isinstance(t, dict) and str(t.get("status", "")).strip().lower() not in _TERMINAL_STATUS
        for t in tasks
    )


def update_bg_marker(hook_input: dict) -> None:
    """Maintain the per-session background-pending marker on every stop: create it while
    background work is pending, remove it once it clears. iterm-session-color.sh's
    idle-settle skips the reset while this file exists, so a pane with running subagents
    stays working-navy instead of falsely settling to 'done'. Fail-open (never raises)."""
    sid = hook_input.get("session_id") or ""
    if not sid:
        return
    path = _BG_MARKER % sid
    try:
        if has_pending_background(hook_input):
            open(path, "w").close()
        else:
            os.remove(path)
    except FileNotFoundError:
        pass
    except Exception:
        pass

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
    question) falls through to the model judge."""
    if not text:
        return False
    return text.rstrip().rstrip('*_`~"\')]}>. \t\r\n').endswith("?")


def is_waiting_via_judge(text: str) -> bool:
    """Semantic judgement. Fails safe to False on any judge error: a spurious
    amber is worse than a spurious reset for a 'your turn' signal, and the judge
    is non-deterministic, so we bias conservative."""
    if not text:
        return False
    result = ac.run_judge(JUDGE_PROMPT % text[-_MSG_TAIL_CHARS:], "sonnet", JUDGE_TIMEOUT_SEC)
    return bool(result.get("waiting"))


def main() -> int:
    if ac.is_nested():
        return 0

    hook_input = ac.read_stdin_json()

    # Keep the background-pending marker current on EVERY stop (before any early return),
    # so the idle-settle in iterm-session-color.sh knows whether a subagent is still running.
    update_bg_marker(hook_input)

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

    if ends_with_question(last_msg) or is_waiting_via_judge(last_msg):
        # Question / request -> amber, on EVERY stop (including re-entrant ones). When an
        # auditor blocks and the continuation is where Claude actually asks the user
        # something, that stop carries stop_hook_active=True; firing here is what lets
        # that real question turn the pane amber.
        _fire("amber")
    else:
        # Not waiting -> navy, ALWAYS. Not a no-op: this is what clears a stale amber left
        # by an earlier painter in the same turn (see the module docstring). Never reset —
        # "turn done, settle to calm" stays owned by the idle_prompt Notification, gated by
        # the background-pending marker maintained above so it never settles a pane whose
        # subagents are still running.
        _fire("engaged")
    return 0


if __name__ == "__main__":
    sys.exit(main())
