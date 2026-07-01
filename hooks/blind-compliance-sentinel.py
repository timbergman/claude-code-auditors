#!/usr/bin/env python3
"""Blind-Compliance Sentinel — PreToolUse hook on Write/Edit/NotebookEdit.

  1. WHITELIST fast-path in Python — no model call, zero latency. Session notes
     dir, the automation repo (if configured), auto-memory files, and /tmp scratch
     pass instantly.
  2. Subagent (sidechain) writes are SKIPPED — a sidechain transcript never
     contains a real user turn (only the orchestrator's task assignment), so the
     authorization judgment cannot function there. The real gate is on the main
     thread, where the user authorizes the run that fans out.
  3. Everything else — any path NOT in a whitelisted safe zone (typically Plan
     notes, code-repo files, deliverables, and the guardrails: settings.json,
     hook scripts, CLAUDE.md) — gets an authorization check against the user's
     MOST RECENT INSTRUCTION (the anchor, always surfaced however far back) plus
     recent context. Model is tiered by target: Haiku for ordinary paths,
     Sonnet for guardrails (rare, high-stakes, fail-closed).
  4. The SAME invocation returns the permissionDecision AND logs the decision
     + reasoning + model_id to the audit log — one prompt, one decision, so the
     live behavior and the logged record can never diverge.

GATING: settings.json, ~/.claude/hooks/**, and CLAUDE.md are deliberately
NOT whitelisted — they are the guardrails, so they get committed-artifact
treatment and require an explicit go-signal. Bash writes to the same files
are gated separately by bash-sentinel.py.

FAILURE MODEL (tiered by target):
  - Judgment failure (claude unavailable, timeout, unparseable verdict):
    * GUARDRAIL target (settings.json, ~/.claude/hooks/**, CLAUDE.md) -> DENY.
      Fail closed: a missed gate here could weaken the harness itself, and
      these files are edited rarely enough that the friction costs nothing.
    * Any other non-whitelisted path (code, Plan notes, deliverables) -> ALLOW
      + loud audit log. Fail open: a missed gate is git-reversible and low
      stakes, and blanket fail-closed would block every write when Haiku flakes.
  - Missing/unreadable PROMPT file -> ALLOW + loud audit log.

RECURSION GUARD: exits immediately if CLAUDE_AUDIT_NESTED=1.
"""

import datetime
import json
import pathlib
import subprocess
import sys

try:
    import _audit_common as ac
except Exception as _e:
    sys.stderr.write(f"blind-compliance-sentinel: _audit_common import failed: {_e}\n")
    sys.exit(0)


PROMPT_PATH = ac.PROMPTS_DIR / "blind-compliance-sentinel.md"
HAIKU_TIMEOUT_SEC = 25
SONNET_TIMEOUT_SEC = 45  # guardrail targets use the stronger judge; rare enough
                         # that the extra latency is irrelevant.
_COLOR_SCRIPT = str(ac.HOOKS_DIR / "iterm-session-color.sh")


def is_whitelisted(path_str: str):
    """Return a short reason if the path is whitelisted, else None.

    Whitelisted = session notes dir (working notes), auto-memory, the configured
    automation repo, and /tmp scratch — places where the blind-compliance habit
    does not apply. settings.json, hook scripts, and CLAUDE.md are intentionally
    absent and are gated everywhere via is_guardrail().
    """
    if not path_str:
        return None
    # Guardrails are NEVER whitelisted — always route them to the gate.
    if ac.is_guardrail(path_str):
        return None
    try:
        p = pathlib.Path(path_str).expanduser()
    except Exception:
        return None

    if p.name == "CLAUDE.md":
        return None

    if ac.SESSION_NOTES_DIR is not None:
        try:
            p.relative_to(ac.SESSION_NOTES_DIR)
            return "session notes dir"
        except ValueError:
            pass

    if ac.AUTOMATION_REPO is not None:
        try:
            p.relative_to(ac.AUTOMATION_REPO)
            return "automation repo"
        except ValueError:
            pass

    parts = p.parts
    if ".claude" in parts and "projects" in parts and "memory" in parts:
        return "auto-memory file"

    sp = str(p)
    if sp.startswith("/tmp/") or sp.startswith("/private/tmp/"):
        return "tmp scratch"

    return None


def append_to_audit_log(file_path: str, decision: str, reasoning: str,
                        model_id: str, cwd: str, session_id: str) -> None:
    ts = datetime.datetime.now().strftime("%H:%M:%S")
    icon = {"deny": "🛑 deny", "allow": "✅ allow"}.get(decision, f"⚠️ {decision}")
    body = (
        f"\n## {ts} — {icon}\n\n"
        f"- Session: `{session_id}`\n"
        f"- Target: `{file_path}`\n"
        f"- Decision: **{decision}**\n"
        f"- Auditor (`{model_id}`): {reasoning}\n"
    )
    ac.append_log("Blind-Compliance Sentinel", "blind-compliance-sentinel", cwd, body)


def _deny(reason: str) -> None:
    try:
        subprocess.Popen(
            [_COLOR_SCRIPT, 'authz'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}))


def _tiered_fail(file_path: str, cwd: str, session_id: str, why: str) -> None:
    """Judgment could not be trusted. Guardrails fail CLOSED; others fail OPEN."""
    if ac.is_guardrail(file_path):
        append_to_audit_log(file_path, "deny", f"{why}; fail-closed (guardrail)",
                            "(no verdict)", cwd, session_id)
        _deny("🛑 Blind-compliance check could not complete a valid judgment, and guardrail "
              "writes (settings.json, hooks, CLAUDE.md) fail closed. Re-state explicit "
              "authorization, or retry once the auditor is reachable.")
        return
    append_to_audit_log(file_path, "allow", f"{why}; fail-open (non-guardrail)",
                        "(no verdict)", cwd, session_id)


def main() -> int:
    if ac.is_nested():
        return 0

    hook_input = ac.read_stdin_json()

    tool_input = hook_input.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return 0
    file_path = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
    if not file_path:
        return 0

    cwd = hook_input.get("cwd", "")
    session_id = hook_input.get("session_id", "")
    transcript_path = hook_input.get("transcript_path", "")

    # STEP 1 — subagent writes skip the gate: no real user turn on the sidechain.
    if ac.is_subagent(hook_input):
        append_to_audit_log(file_path, "allow",
                            "subagent/sidechain write — gate is main-thread only; skipped",
                            "(no model)", cwd, session_id)
        return 0

    # STEP 2 — whitelist fast-path, no model call.
    if is_whitelisted(file_path):
        return 0

    # STEP 3 — authorization judgment for non-whitelisted paths.

    try:
        prompt_template = PROMPT_PATH.read_text()
    except Exception:
        append_to_audit_log(file_path, "allow", "PROMPT FILE MISSING/UNREADABLE — sentinel "
                            "degraded to allow; restore blind-compliance-sentinel.md.",
                            "(no model)", cwd, session_id)
        return 0

    anchored = ac.extract_anchored_context(transcript_path, 8)
    arguments = json.dumps({
        "tool_name": hook_input.get("tool_name", ""),
        "file_path": file_path,
        "user_most_recent_instruction_and_context": anchored,
    })
    # Guardrails get Sonnet; everything else gets fast Haiku.
    is_guard = ac.is_guardrail(file_path)
    model = "sonnet" if is_guard else "haiku"
    timeout = SONNET_TIMEOUT_SEC if is_guard else HAIKU_TIMEOUT_SEC
    result = ac.run_judge(prompt_template + "\n\n$ARGUMENTS:\n" + arguments,
                          model, timeout)

    if not result:
        _tiered_fail(file_path, cwd, session_id, "judgment unavailable")
        return 0

    hso = result.get("hookSpecificOutput") or {}
    decision = hso.get("permissionDecision", "")
    if decision not in ("allow", "deny"):
        _tiered_fail(file_path, cwd, session_id, "unrecognized verdict")
        return 0

    reasoning = (result.get("reasoning") or "").replace("\n", " ").strip()
    model_id = result.get("model_id", "?")
    append_to_audit_log(file_path, decision, reasoning, model_id, cwd, session_id)

    if decision == "deny":
        _deny(hso.get("permissionDecisionReason",
                      "🛑 Blind-compliance check — present the proposed contents in "
                      "conversation and wait for explicit go-ahead before writing."))
    return 0


if __name__ == "__main__":
    sys.exit(main())
