#!/usr/bin/env python3
"""iTerm2 Stop-hook color — fires amber when Claude is waiting for user input.

Uses a fast pure-Python heuristic instead of a model call: any '?' in the
tail of the last assistant message, plus a list of common waiting phrases.
Zero network dependency, fires instantly after Stop.

Only fires amber; never fires navy/reset from Stop. Stop is re-entrant
(a Stop hook can block/re-fire up to 8x, and auditor systemMessage cycles
ride that path), so firing navy here would clobber a legitimately-set amber
on the next re-entrant cycle. Navy comes only from genuine user actions
(UserPromptSubmit, auth_success). SessionEnd and cc-park reset to profile
background.
RECURSION GUARD: exits 0 immediately if CLAUDE_AUDIT_NESTED=1.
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
    # Not waiting: do nothing. Stop is re-entrant; firing navy here clobbers
    # a legitimately-set amber. Navy comes only from UserPromptSubmit /
    # auth_success. Reset comes only from SessionEnd / cc-park.
    return 0


if __name__ == "__main__":
    sys.exit(main())
