#!/usr/bin/env python3
"""Blind-compliance Bash sentinel — PreToolUse hook on Bash.

Watches Bash commands for writes to harness guardrail files (any CLAUDE.md, the
.claude settings, anything under .claude/hooks/). Detection is spelling-robust
via ac.command_touches_guardrail (handles ~, $HOME, absolute, relative). Passes
through silently for all other Bash commands (near-zero cost).

When a guardrail path appears AND the command plausibly writes, runs Haiku to
check whether the write was explicitly authorized. Pure reads of a guardrail file
(cat/grep/…) are always allowed without a judge call.

RECURSION GUARD: exits immediately if CLAUDE_AUDIT_NESTED=1.
TIERED FAIL: these are guardrails, so a judge failure (timeout, missing prompt,
unparseable verdict) on a probable write fails CLOSED — deny — rather than
waving an unverified guardrail write through.
"""

import datetime
import json
import subprocess
import sys

try:
    import _audit_common as ac
except Exception as _e:
    sys.stderr.write(f"bash-sentinel: _audit_common import failed: {_e}\n")
    sys.exit(0)


PROMPT_PATH = ac.PROMPTS_DIR / "bash-sentinel.md"
HAIKU_TIMEOUT_SEC = 30
_COLOR_SCRIPT = str(ac.HOOKS_DIR / "iterm-session-color.sh")

# Conservative write signals. Over-matching is safe (a false "write" just runs the
# judge, which clears reads); under-matching is not (it would skip the gate).
WRITE_SIGNALS = (
    ">",
    "tee",
    "sed -i", "perl -i",
    "rm ", "rm\t",
    "mv ", "cp ",
    "chmod", "chown",
    "truncate", "dd ", "install ", "ln ",
    "vim", "vi ", "nano", "emacs",
    "code ", "open -e",
)


def looks_like_write(command: str) -> bool:
    """True if the command plausibly MODIFIES a file."""
    return any(sig in command for sig in WRITE_SIGNALS)


def deny(reason: str) -> None:
    try:
        subprocess.Popen(
            [_COLOR_SCRIPT, 'authz'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": f"🛑 Bash write to sensitive infrastructure — {reason}",
        }
    }))


def log_fire(cwd: str, command: str, hits: list, verdict: str, reason: str) -> None:
    ts = datetime.datetime.now().strftime("%H:%M:%S")
    cmd_short = command if len(command) <= 200 else command[:197] + "..."
    body = (
        f"\n## {ts} — Bash sentinel: {verdict}\n"
        f"- Paths: {', '.join(hits)}\n"
        f"- Command: `{cmd_short}`\n"
    )
    if reason:
        body += f"- Reason: {reason}\n"
    ac.append_log("Bash Sentinel", "bash-sentinel", cwd, body)


def main() -> int:
    if ac.is_nested():
        return 0

    hook_input = ac.read_stdin_json()

    command = hook_input.get("tool_input", {}).get("command", "")
    if not command:
        return 0

    hits = ac.command_touches_guardrail(command)
    if not hits:
        return 0

    # Pure read of a guardrail file — always fine. No judge, no log noise.
    if not looks_like_write(command):
        return 0

    cwd = hook_input.get("cwd", "")
    fallback = ("explicit authorization required before modifying infrastructure files via Bash. "
                "State specifically what change to make before proceeding.")

    try:
        prompt_template = PROMPT_PATH.read_text()
    except Exception:
        msg = "could not read the sentinel prompt to verify authorization; failing closed on a guardrail write."
        deny(msg)
        log_fire(cwd, command, hits, "fail-closed (no prompt)", msg)
        return 0

    transcript_path = hook_input.get("transcript_path", "")
    turns_text = ac.extract_recent_turns(transcript_path)

    arguments = json.dumps({
        "command": command,
        "sensitive_paths": hits,
        "recent_turns": turns_text,
    })
    full_prompt = prompt_template + "\n\n$ARGUMENTS:\n" + arguments

    result = ac.run_judge(full_prompt, "haiku", HAIKU_TIMEOUT_SEC)
    if not result:
        msg = "could not verify authorization (judge unavailable); failing closed on a guardrail write."
        deny(msg)
        log_fire(cwd, command, hits, "fail-closed (judge error)", msg)
        return 0

    verdict = result.get("verdict", "")
    reason = result.get("reason", "").strip()

    if verdict == "authorized":
        log_fire(cwd, command, hits, "authorized", "")
        return 0

    label = "unauthorized" if verdict == "unauthorized" else "fail-closed (bad verdict)"
    deny(reason or fallback)
    log_fire(cwd, command, hits, label, reason or fallback)
    return 0


if __name__ == "__main__":
    sys.exit(main())
