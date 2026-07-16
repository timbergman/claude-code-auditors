#!/usr/bin/env python3
"""Session-Note Append-Only Sentinel — PreToolUse on Edit/MultiEdit/Write.

Session notes are an append-only log. This sentinel BLOCKS edits that would
rewrite or delete prior content, and ALLOWS appends, frontmatter-field updates,
and new-note creation.

ALLOW:
  - Edit/MultiEdit where every edit is purely ADDITIVE — old_string is preserved
    verbatim inside new_string (covers append-after-anchor and insert-before-anchor).
  - Edit whose old_string lies entirely within the YAML frontmatter (status,
    related-plan, related-build updates).
  - Edit whose old_string is nothing but a TEMPLATE PLACEHOLDER — a bare `<…>` token
    such as `<entry>` or `<What we set out to figure out today…>`, including the
    multi-line ones. Filling one in completes the template; it does not rewrite a
    record. Without this the rule contradicts the artefact it guards: notes are
    created FROM a template full of `<…>` prompts, and this sentinel takes effect the
    instant the file exists — so no auto-created note could ever be completed, and the
    prompts stayed frozen for the life of the note. A real entry is never a bare `<…>`
    token, so this cannot reach one.
  - Write that CREATES a new session note (path does not yet exist).
  - Any tool / path that is not a session note (no-op).

DENY (PreToolUse permissionDecision: deny):
  - Edit/MultiEdit that alters or removes existing body content.
  - Write that would overwrite an existing session note.

No-ops if SESSION_NOTES_DIR is not configured in audit-config.toml.
FAIL-OPEN: any error exits 0 — append-only is a hygiene rule, not a security
guardrail, so a bug must never block a turn.
RECURSION GUARD: exits 0 if CLAUDE_AUDIT_NESTED=1.
"""

import json
import pathlib
import re
import subprocess
import sys

try:
    import _audit_common as ac
except Exception as _e:
    sys.stderr.write(f"session-note-append-only: _audit_common import failed: {_e}\n")
    sys.exit(0)

_COLOR_SCRIPT = str(ac.HOOKS_DIR / "iterm-session-color.sh")


def is_session_note(path_str: str) -> bool:
    """True iff path is a Session note under SESSION_NOTES_DIR."""
    if not path_str or ac.SESSION_NOTES_DIR is None:
        return False
    try:
        p = pathlib.Path(path_str).expanduser()
        p.relative_to(ac.SESSION_NOTES_DIR)
    except Exception:
        return False
    return p.name.endswith(ac.SESSION_SUFFIX)


def frontmatter(text: str) -> str:
    """The YAML frontmatter block (through the closing '---'), or '' if none."""
    if not text.startswith("---"):
        return ""
    end = text.find("\n---", 3)
    return text[: end + 4] if end != -1 else ""


def in_frontmatter(path_str: str, old: str) -> bool:
    """True if old_string is confined to the note's frontmatter (field update)."""
    try:
        fm = frontmatter(pathlib.Path(path_str).read_text())
    except Exception:
        return False
    return bool(fm) and bool(old) and old in fm


# A bare template placeholder: opens with '<', closes with '>', nothing angled inside.
# DOTALL so a multi-line prompt ("<Summarized entries appended during the session. …>")
# matches as the single token it is.
_PLACEHOLDER = re.compile(r"^<[^<>]+>$", re.DOTALL)


def is_placeholder(old: str) -> bool:
    """True if old_string is nothing but a template placeholder token. Replacing one is
    completing the template, not rewriting the log — see ALLOW in the module docstring.
    Anchored and angle-bracket-free inside, so it can only ever match a placeholder: a
    real entry, heading or prose line is never a bare '<…>'."""
    return bool(_PLACEHOLDER.match(old.strip()))


def deny(reason: str) -> int:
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
    return 0


def main() -> int:
    if ac.is_nested():
        return 0
    data = ac.read_stdin_json()
    tool = data.get("tool_name", "")
    inp = data.get("tool_input") or {}
    if tool not in ("Edit", "MultiEdit", "Write") or not isinstance(inp, dict):
        return 0

    path_str = inp.get("file_path") or ""
    if not is_session_note(path_str):
        return 0
    name = pathlib.Path(path_str).name

    msg = (f"📓 Session notes are append-only — `{name}`. Append a new dated entry "
           "(Bash `>>`, or an Edit whose new_string keeps the old text and only adds to it) "
           "instead of rewriting. Frontmatter fields may be updated in place, and a template "
           "placeholder may be filled by making old_string exactly the `<…>` token; body "
           "entries must be superseded with a new entry, never edited or deleted.")

    if tool == "Write":
        if pathlib.Path(path_str).exists():
            return deny(msg + " (Write would overwrite the entire note.)")
        return 0  # creating a new note is fine

    edits = inp.get("edits") if tool == "MultiEdit" else [
        {"old_string": inp.get("old_string", ""), "new_string": inp.get("new_string", "")}]
    if not isinstance(edits, list):
        return 0

    for e in edits:
        if not isinstance(e, dict):
            continue
        old = e.get("old_string", "")
        new = e.get("new_string", "")
        if old == "":
            continue            # pure insertion
        if old in new:
            continue            # additive: old text preserved, only added to
        if in_frontmatter(path_str, old):
            continue            # frontmatter field update
        if is_placeholder(old):
            continue            # filling a template placeholder — completing, not rewriting
        return deny(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
