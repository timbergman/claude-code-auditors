#!/usr/bin/env python3
"""Escalation Auditor — Stop hook.

After each assistant turn, a Sonnet "watcher" reads the recent transcript and
the active session note and judges whether the CURRENT model is mismatched to
the work — too light for the difficulty (escalate) or too heavy for trivial work
(de-escalate). Bidirectional, calibrated against the rubric in the prompt.

Surfaces a one-line systemMessage suggestion (never auto-switches — use /model).
Dedups on (direction, current tier): a new transition surfaces, but a sustained
mismatch at the same tier nags once, not every turn.

CALIBRATION_MODE: when True, also emits a quiet "no switch needed" line so you
can see the watcher is alive and calibrate its judgment. Flip to False once trusted.

STATE FILE: ~/.claude/session-state/<session-id>-escalation.json
SESSION NOTE LOOKUP: ~/.claude/session-state/<session-id>.json (registrar)
RECURSION GUARD: exits immediately if CLAUDE_AUDIT_NESTED=1.
FAIL-OPEN: any error exits 0 with no output.
"""

import datetime
import json
import pathlib
import sys

try:
    import _audit_common as ac
except Exception as _e:
    sys.stderr.write(f"escalation-auditor: _audit_common import failed: {_e}\n")
    sys.exit(0)


PROMPT_PATH = ac.PROMPTS_DIR / "escalation-auditor.md"
TRANSCRIPT_WINDOW_PAIRS = 12
MIN_TURN_COUNT = 6
WATCHER_TIMEOUT_SEC = 30
CALIBRATION_MODE = True

VALID_DIRECTIONS = ("escalate", "de-escalate")


def model_label(model_id: str) -> str:
    """Human-friendly tier label from a model id. Falls back to the raw id."""
    if not model_id:
        return "?"
    m = model_id.lower()
    if "opus" in m:
        return "Opus"
    if "sonnet" in m:
        return "Sonnet"
    if "haiku" in m:
        return "Haiku"
    return model_id


def extract_recent_turns(transcript_path: str, n_pairs: int):
    """Return (formatted_turns, current_model, total_turn_count, last_user_message).

    formatted_turns: last n_pairs*2 user/assistant turns as '## ROLE\\n<text>'.
    current_model:   model id of the most recent genuine assistant turn.
    total_turn_count: total user+assistant turns in the transcript.
    last_user_message: text of the most recent user turn.
    """
    if not transcript_path:
        return ("", None, 0, "")
    try:
        lines = pathlib.Path(transcript_path).read_text().splitlines()
    except Exception:
        return ("", None, 0, "")

    entries = []
    current_model = None
    for line in lines:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        msg = obj.get("message") or {}
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role not in ("user", "assistant"):
            continue
        if role == "assistant":
            model = msg.get("model")
            if model and not model.startswith("claude-"):
                continue
            if model:
                current_model = model
        text = ac.flatten_content(msg).strip()
        if text:
            entries.append((role, text))

    total = len(entries)
    tail = entries[-(n_pairs * 2):]
    formatted = "\n\n".join(f"## {role.upper()}\n{text}" for role, text in tail)
    last_user = ""
    for role, text in reversed(entries):
        if role == "user":
            last_user = text
            break
    return (formatted, current_model, total, last_user)


def read_session_note_text(session_id: str) -> str:
    path = ac.get_session_note_path(session_id)
    if not path:
        return ""
    try:
        return pathlib.Path(path).read_text()
    except Exception:
        return ""


def direction_labels(direction: str, current_model: str):
    """Return (icon, from_label, to_label, target_model_keyword) for a direction."""
    current_label = model_label(current_model)
    if direction == "escalate":
        if "opus" in (current_model or "").lower():
            return ("⏫", current_label, "Opus", "opus")
        if "sonnet" in (current_model or "").lower():
            return ("⏫", current_label, "Opus", "opus")
        return ("⏫", current_label, "Sonnet", "sonnet")
    # de-escalate
    if "opus" in (current_model or "").lower():
        return ("⏬", current_label, "Sonnet", "sonnet")
    if "sonnet" in (current_model or "").lower():
        return ("⏬", current_label, "Haiku", "haiku")
    return ("⏬", current_label, "Haiku", "haiku")


def read_last_surfaced(session_id: str):
    """The last surfaced transition key ('<direction>:<TierLabel>'), or None."""
    state_file = ac.SESSION_STATE_DIR / f"{session_id}-escalation.json"
    try:
        return json.loads(state_file.read_text()).get("last_surfaced")
    except Exception:
        return None


def write_last_surfaced(session_id: str, key) -> None:
    state_file = ac.SESSION_STATE_DIR / f"{session_id}-escalation.json"
    try:
        ac.SESSION_STATE_DIR.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps({"last_surfaced": key}))
    except Exception:
        pass


def append_to_session_note(note_path: str, direction: str, marker: str,
                           reasoning: str, current_model: str) -> None:
    now_str = datetime.datetime.now().strftime("%H:%M")
    icon, from_lbl, to_lbl, _ = direction_labels(direction, current_model)
    entry = (
        f"\n### {now_str} — Model {direction} suggestion\n"
        f"{icon} {from_lbl} → {to_lbl}. Marker: {marker}\n"
        f"- Reasoning: {reasoning}\n"
    )
    ac.append_to_note(note_path, entry)


def append_to_audit_log(session_id: str, cwd: str, current_model: str, result: dict,
                        direction: str, marker: str, note_filename: str,
                        surfaced: bool = True) -> None:
    now_str = datetime.datetime.now().strftime("%H:%M:%S")
    reasoning = (result.get("reasoning") or "").replace("\n", " ").strip()
    model_id = result.get("model_id", "?")
    watcher_line = f"- Sonnet watcher (`{model_id}`): **{direction}** — {reasoning}"
    if direction in VALID_DIRECTIONS:
        icon, _, _, _ = direction_labels(direction, current_model)
        surfaced_str = "yes" if surfaced else "no (dedup — direction unchanged)"
        body = (
            f"\n## {now_str} — {icon} {direction}\n\n"
            f"- Session: `{session_id}`\n"
            f"- Current model: `{current_model}`\n"
            f"- Direction: **{direction}**\n"
            f"- Marker: {marker}\n"
            f"- Surfaced: {surfaced_str}\n"
            f"{watcher_line}\n"
            f"- Session note: `{note_filename or '(none)'}`\n"
        )
    else:
        body = (
            f"\n## {now_str} — ⏺️ no-suggestion\n\n"
            f"- Session: `{session_id}`\n"
            f"- Current model: `{current_model}`\n"
            f"{watcher_line}\n"
        )
    ac.append_log("Escalation Auditor", "escalation-auditor", cwd, body)


def main() -> int:
    if ac.is_nested():
        return 0

    hook_input = ac.read_stdin_json()
    session_id = hook_input.get("session_id", "unknown")
    transcript_path = hook_input.get("transcript_path", "")
    cwd = hook_input.get("cwd", "")

    formatted_turns, current_model, total_turns, last_user_message = extract_recent_turns(
        transcript_path, TRANSCRIPT_WINDOW_PAIRS)

    if not current_model:
        return 0
    if total_turns < MIN_TURN_COUNT:
        return 0

    session_note_text = read_session_note_text(session_id)
    if not session_note_text:
        session_note_text = "(no session note registered for this session)"

    try:
        prompt_template = PROMPT_PATH.read_text()
    except Exception:
        return 0

    args_payload = {
        "current_model": current_model,
        "recent_turns": formatted_turns,
        "last_user_message": last_user_message,
        "session_note": session_note_text,
    }
    prompt_text = prompt_template.replace("$ARGUMENTS", json.dumps(args_payload))

    result = ac.run_judge(prompt_text, "sonnet", WATCHER_TIMEOUT_SEC)
    direction = result.get("direction", "error")
    if direction == "error":
        return 0

    marker = result.get("marker", "") if direction in VALID_DIRECTIONS else ""
    reasoning = result.get("reasoning", "")

    surfaced_key = (f"{direction}:{model_label(current_model)}"
                    if direction in VALID_DIRECTIONS else None)
    last_surfaced = read_last_surfaced(session_id)
    should_surface = (surfaced_key is not None) and (surfaced_key != last_surfaced)

    write_last_surfaced(session_id, surfaced_key)

    note_filename = ""
    if should_surface:
        note_path = ac.get_session_note_path(session_id) or ac.create_fallback_session_note(session_id, ac.repo_for(cwd))
        if note_path:
            note_filename = pathlib.Path(note_path).name
            append_to_session_note(note_path, direction, marker, reasoning, current_model)

    append_to_audit_log(session_id, cwd, current_model, result, direction, marker,
                        note_filename, surfaced=should_surface)

    current_label = model_label(current_model)
    if should_surface:
        icon, _, target_label, target = direction_labels(direction, current_model)
        msg = (f"{icon} {current_label} → {target_label} — {marker}. "
               f"Consider /model {target}. Logged to: {note_filename or '(no session note)'}.")
        print(json.dumps({"systemMessage": msg}))
    elif CALIBRATION_MODE:
        print(json.dumps({"systemMessage": f"⏺️ {current_label} — no switch needed"}))

    return 0


if __name__ == "__main__":
    sys.exit(main())
