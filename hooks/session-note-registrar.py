#!/usr/bin/env python3
"""Session Note Registrar — PostToolUse hook.

Fires after any Write/Edit/NotebookEdit whose target file is a session note
under the configured SESSION_NOTES_DIR. Writes the absolute path of that note —
plus its parsed stamp/repo/title components — to
~/.claude/session-state/<session-id>.json so other hooks (the escalation-auditor,
model-change-rebaseline, and the discipline auditor's rename-sync) can find the
active session note by session ID — no guessing, no scanning, no races across
concurrent sessions.

The most recently written session note wins: each fire overwrites the prior value.

No-ops silently if SESSION_NOTES_DIR is not configured in audit-config.toml.
FAIL-OPEN: any error exits 0 silently. This hook NEVER blocks a tool call.
"""

import fnmatch
import pathlib
import sys

try:
    import _audit_common as ac
except Exception as _e:
    sys.stderr.write(f"session-note-registrar: _audit_common import failed: {_e}\n")
    sys.exit(0)


def extract_file_path(hook_input: dict) -> str:
    tool_input = hook_input.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return ""
    return tool_input.get("file_path") or tool_input.get("notebook_path") or ""


def is_session_note(path_str: str) -> bool:
    if not path_str or ac.SESSION_NOTES_DIR is None:
        return False
    try:
        p = pathlib.Path(path_str).expanduser().resolve()
    except Exception:
        return False
    try:
        p.relative_to(ac.SESSION_NOTES_DIR.resolve())
    except (ValueError, FileNotFoundError):
        return False
    return fnmatch.fnmatch(p.name, "*Session*.md")


def main() -> int:
    if ac.is_nested():
        return 0
    try:
        hook_input = ac.read_stdin_json()
        session_id = hook_input.get("session_id")
        if not session_id:
            return 0
        file_path = extract_file_path(hook_input)
        if not is_session_note(file_path):
            return 0
        resolved = str(pathlib.Path(file_path).expanduser().resolve())
        cwd = hook_input.get("cwd", "")
        # Prefer THIS session's already-registered repo over repo_for(cwd) when
        # disambiguating the name. The hook `cwd` follows the Bash tool's working
        # directory, which any `cd` moves for the rest of the session — hinting the
        # parse with a drifted cwd drops the repo, folds it into the title, and the
        # bogus title then drives reconcile_session_note to refile the note under
        # whatever directory the shell wandered into. See ac.components_for_note.
        stamp, repo, title = ac.components_for_note(session_id, resolved, cwd)
        ac.set_session_note_state(
            session_id, note_path=resolved, stamp=stamp, repo=repo, title=title)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
