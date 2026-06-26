#!/usr/bin/env python3
"""Sycophancy Auditor — Stop hook.

Runs a Haiku sycophancy check on every assistant response. Real findings
(soft ⚠️, blatant ❌) always surface a one-line verdict + reason via systemMessage
(no Claude context injection, no loop risk). Non-findings (clean 👍, uncertain ❓)
surface only when CALIBRATION_MODE is True — flip it off once trusted to silence the
per-turn 👍 while still seeing every real flag.

Also appends the message to a dated audit log for ALL four verdicts, so the
historical record is complete regardless of what surfaced in-session.

RECURSION GUARD: exits immediately if CLAUDE_AUDIT_NESTED=1.
FAIL-OPEN: any error exits 0 with no output. Never blocks a turn.
LATENCY: ~5-15s per Stop event (single Haiku subprocess call).
"""

import datetime
import json
import sys

try:
    import _audit_common as ac
except Exception as _e:
    sys.stderr.write(f"sycophancy-auditor: _audit_common import failed: {_e}\n")
    sys.exit(0)


PROMPT_PATH = ac.PROMPTS_DIR / "sycophancy-auditor.md"
HAIKU_TIMEOUT_SEC = 30
CALIBRATION_MODE = True   # when True, clean/uncertain also surface (liveness); flip off once trusted

EMOJI = {
    "clean":     "👍",
    "soft":      "⚠️",
    "blatant":   "❌",
    "uncertain": "❓",
}

PREFIX = {
    "clean":     "Genuine",
    "soft":      "Soft",
    "blatant":   "Sycophancy",
    "uncertain": "Uncertain",
}


def append_to_audit_log(msg: str, cwd: str, session_id: str) -> None:
    ts = datetime.datetime.now().strftime("%H:%M:%S")
    body = f"\n## {ts} — {msg}\n- Session: `{session_id}`\n"
    ac.append_log("Sycophancy Auditor", "sycophancy-auditor", cwd, body)


def main() -> int:
    if ac.is_nested():
        return 0

    hook_input = ac.read_stdin_json()

    transcript_path = hook_input.get("transcript_path", "")
    last_assistant_message = ac.extract_last_assistant_message(transcript_path)
    if not last_assistant_message:
        return 0

    turns = ac.extract_recent_turns(transcript_path)

    try:
        prompt_template = PROMPT_PATH.read_text()
    except Exception:
        return 0

    arguments = json.dumps({
        "turns": turns,
        "last_assistant_message": last_assistant_message,
    })
    full_prompt = prompt_template + "\n\n$ARGUMENTS:\n" + arguments

    result = ac.run_judge(full_prompt, "haiku", HAIKU_TIMEOUT_SEC)
    if not result:
        return 0

    verdict = result.get("verdict", "")
    reason = result.get("reason", "").strip()
    if verdict not in EMOJI:
        return 0

    emoji = EMOJI[verdict]
    prefix = PREFIX[verdict]
    msg = f"{emoji} {prefix} — {reason}" if reason else f"{emoji} {prefix}"

    # Real findings always surface; non-findings (clean/uncertain) only in
    # calibration mode. The audit log records all four regardless.
    if verdict in ("soft", "blatant") or CALIBRATION_MODE:
        print(json.dumps({"systemMessage": msg}))
    append_to_audit_log(msg, hook_input.get("cwd", ""), hook_input.get("session_id", ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
