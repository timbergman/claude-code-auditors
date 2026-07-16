#!/usr/bin/env python3
"""Model Change Rebaseline — Stop hook.

Detects mid-session model switches by reading message.model from the transcript
JSONL and diffing against a per-session state file. When a change is detected,
outputs a rebaseline instruction so the new model reviews the full conversation
and tells the user what it would do differently.

Logs to the audit log on a model TRANSITION or an error — not on every stop.
(The `changed=False`-without-error branch of append_to_vault_log is currently
unreachable: the only caller that passes changed=False also passes an error, and
the no-change paths return before logging. Kept for when a no-change record is
wanted; do not read it as evidence that one is written today.) Appends to the
active session note when a rebaseline fires — creating and registering one if
none exists.

STATE FILE: ~/.claude/session-state/<session-id>-model.json
SESSION NOTE LOOKUP: ~/.claude/session-state/<session-id>.json (written by
  session-note-registrar.py)
"""

import datetime
import json
import pathlib
import sys

try:
    import _audit_common as ac
except Exception as _e:
    sys.stderr.write(f"model-change-rebaseline: _audit_common import failed: {_e}\n")
    sys.exit(0)


REBASELINE_INSTRUCTION = """🔄 Model switch detected: {prior_model} → {current_model}.

You've just taken over this conversation from {prior_model}. Review \
everything you've seen so far and tell the user:

1. Anything the prior model under-weighted, hedged, or missed
2. Decisions or recommendations you'd approach differently
3. Any responses you'd change in substance — not style

Be specific: name the exact exchanges where your assessment differs. \
If you agree with everything the prior model did, say so plainly."""


def get_current_model_from_transcript(transcript_path: str):
    """Read the last assistant message from the transcript and extract model."""
    if not transcript_path:
        return None
    try:
        lines = pathlib.Path(transcript_path).read_text().splitlines()
    except Exception:
        return None
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        msg = obj.get("message") or {}
        if isinstance(msg, dict) and msg.get("role") == "assistant":
            model = msg.get("model")
            # Filter out non-real model IDs (e.g., "<synthetic>" inserted by /model
            # slash-command results). Only real Claude model IDs trigger rebaseline.
            if model and model.startswith("claude-"):
                return model
    return None


def read_prior_model(session_id: str):
    """Read the previously stored model for this session. Returns None if not found."""
    state_file = ac.SESSION_STATE_DIR / f"{session_id}-model.json"
    try:
        data = json.loads(state_file.read_text())
        return data.get("model")
    except Exception:
        return None


def write_current_model(session_id: str, model: str):
    """Persist the current model to the session state file."""
    state_file = ac.SESSION_STATE_DIR / f"{session_id}-model.json"
    try:
        ac.SESSION_STATE_DIR.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps({"model": model}))
    except Exception:
        pass


def append_to_session_note(note_path: str, prior_model: str, current_model: str):
    """Append a rebaseline entry to the session note."""
    now_str = datetime.datetime.now().strftime("%H:%M")
    entry = (
        f"\n### {now_str} — Model change rebaseline triggered\n"
        f"{prior_model} → {current_model}. Rebaseline instruction sent; "
        "review follows in conversation.\n"
    )
    ac.append_to_note(note_path, entry)


def append_to_audit_log(session_id: str, cwd: str, prior_model, current_model: str,
                        changed: bool, error: str = None):
    """Append an entry to the audit log."""
    now_str = datetime.datetime.now().strftime("%H:%M:%S")
    if error:
        body = f"\n## {now_str} — 💥 error\n\n- Session: `{session_id}`\n- Error: {error}\n"
    elif changed:
        body = (
            f"\n## {now_str} — 🔄 model-change\n\n"
            f"- Session: `{session_id}`\n"
            f"- Prior model: `{prior_model}`\n"
            f"- Current model: `{current_model}`\n"
            f"- Rebaseline instruction sent\n"
        )
    else:
        body = (
            f"\n## {now_str} — ✅ no-change\n\n"
            f"- Session: `{session_id}`\n"
            f"- Model: `{current_model}`\n"
        )
    ac.append_log("Model Change Rebaseline", "model-change-rebaseline", cwd, body)


def main() -> int:
    if ac.is_nested():
        return 0

    hook_input = ac.read_stdin_json()
    if hook_input.get("stop_hook_active"):
        return 0
    session_id = hook_input.get("session_id", "unknown")
    transcript_path = hook_input.get("transcript_path", "")
    cwd = hook_input.get("cwd", "")

    current_model = get_current_model_from_transcript(transcript_path)
    if not current_model:
        append_to_audit_log(session_id, cwd, None, "unknown", False,
                            error="could not extract model from transcript")
        return 0

    prior_model = read_prior_model(session_id)
    write_current_model(session_id, current_model)

    if prior_model is None:
        return 0

    if prior_model == current_model:
        return 0

    # Model changed — fire rebaseline.
    append_to_audit_log(session_id, cwd, prior_model, current_model, True)

    note_path = ac.get_session_note_path(session_id)
    if not note_path:
        note_path = ac.create_fallback_session_note(session_id, ac.repo_for(cwd))
    if note_path:
        append_to_session_note(note_path, prior_model, current_model)

    instruction = REBASELINE_INSTRUCTION.format(
        prior_model=prior_model,
        current_model=current_model,
    )
    output = {"decision": "block", "reason": instruction}
    print(json.dumps(output))
    return 0


if __name__ == "__main__":
    sys.exit(main())
