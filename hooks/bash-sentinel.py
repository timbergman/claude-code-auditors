#!/usr/bin/env python3
"""Blind-compliance Bash sentinel — PreToolUse hook on Bash.

Watches Bash commands for writes to harness guardrail files (any CLAUDE.md, the
.claude settings, anything under .claude/hooks/). Detection is spelling-robust
via ac.command_touches_guardrail (handles ~, $HOME, absolute, relative). Passes
through silently for all other Bash commands (near-zero cost).

When a guardrail path appears AND the command plausibly writes, runs the judge to
check whether the write was explicitly authorized. Pure reads of a guardrail file
(cat/grep/…) are always allowed without a judge call.

JUDGE: Sonnet. Every path that reaches the judge here is a guardrail write — the
same tier blind-compliance-sentinel already escalates to Sonnet — so Haiku was
never the right call by the harness's own policy. It was also harmful: fail-closed
means a judge timeout IS a deny, so judge latency alone silently refuses
authorized writes. Measured against one machine's audit logs (all bash-sentinel
verdicts ever logged, 2026-07-15): 233 authorized / 36 unauthorized / **12
fail-closed (judge error)** — a **4.3% judge-error rate**, each one an automatic
deny regardless of the true answer. Sonnet answers in ~4s and 13 output tokens.

CALIBRATION NOTE — do not repeat this mistake: the first version of this comment
claimed ~50%, extrapolated from Haiku's timeout rate on the SESSION-NOTE AUDITOR's
prompt (~4,651 tokens, where Haiku genuinely does blow 30s about half the time).
This hook's prompt is ~975 tokens, so Haiku rambled far less and timed out far
less. The logs put the real rate at 4.3%, ~10x lower. Measure the hook you are
actually changing.

EVIDENCE WINDOW — deliberately NOT anchored. This hook builds authorization
evidence from extract_recent_turns() (last 6 prose turns), NOT the durable
extract_anchored_context() that blind-compliance-sentinel uses. That asymmetry is
intentional and was re-examined on 2026-07-15 and KEPT. blind-compliance gates
EVERY write, where a last-N window starves a long autonomous run constantly; this
hook gates only guardrail Bash writes — rare and high-stakes — so a narrow window
that demands a RECENT go-signal is the correct posture, not a bug. The audit logs
back this: of 36 'unauthorized' denies, nearly all are correct catches of real
blind compliance or scope drift (e.g. a `cp` that deployed to ~/.claude/hooks/
right after the user said "without deploying"), and one is literally the sentinel
catching the assistant claiming an authorization "not present in the visible
context" — the exact habit this gate exists to guard. A durable anchor would make
it easier for a long run to keep writing guardrails off a stale go-signal. Only
~2 of 36 denies show anchor-loss shape. Do not "fix" this without new evidence.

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
# Generous ON PURPOSE, and NOT a "make it fast" knob. This gate fails CLOSED, so
# a judge timeout is a false DENY of an authorized write — the expensive error.
# Measured 2026-07-15 via the real hook: 14.2 / 15.1 / 19.2 / 20.4s. Unlike the
# Stop judges (~4s), this one is always a COLD spawn — the sentinel fires rarely,
# so it never benefits from a warm prompt cache — and its prompt asks for more
# reasoning. An earlier 25s left only ~5s of headroom and produced two live false
# denies inside one session. 45s matches blind-compliance-sentinel's guardrail
# tier ("rare enough" to afford the stronger judge).
#
# MUST stay under this hook's timeout in settings.json (60s), because a harness-
# killed hook emits NOTHING — which on a fail-CLOSED gate silently degrades to
# ALLOW, inverting the whole point. Judge timeout < hook timeout is an invariant:
# the deny has to be printable while the hook is still alive.
JUDGE_TIMEOUT_SEC = 45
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

    result = ac.run_judge(full_prompt, "sonnet", JUDGE_TIMEOUT_SEC)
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
