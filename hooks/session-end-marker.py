#!/usr/bin/env python3
"""Session-End Marker — SessionEnd hook.

Appends a "Paused at HH:MM" marker to every session note touched during the
current Claude Code session.

Triggered by SessionEnd events (no matcher; fires on all reasons:
prompt_input_exit, clear, logout, other). Reads JSON from stdin: session_id,
transcript_path, cwd, reason.

Behavior:
- If PROJECT_PREFIX is configured, skips when cwd is not under that prefix.
- Scans the transcript JSONL for Write/Edit/MultiEdit/NotebookEdit tool_use entries.
- Filters to file_paths under SESSION_NOTES_DIR ending in ' - Session.md'.
  (Plan and Build notes are intentionally NOT marked.)
- Appends a one-line marker to each touched session note. When multiple notes
  were touched, each marker lists the siblings as Obsidian wikilinks.

No-ops if SESSION_NOTES_DIR is not configured in audit-config.toml.

Run with --dry-run to print what would be appended without writing.
"""
import json
import sys
from datetime import datetime
from pathlib import Path

try:
    import _audit_common as ac
except Exception as _e:
    sys.stderr.write(f"session-end-marker: _audit_common import failed: {_e}\n")
    sys.exit(0)

LOG_PATH = ac.HOOKS_DIR / "session-end-marker.log"
SESSION_SUFFIX = ac.SESSION_SUFFIX
TOUCH_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}

# Derived from config — None means session-notes feature is not enabled.
_SESSION_NOTES_PREFIX = (str(ac.SESSION_NOTES_DIR) + "/") if ac.SESSION_NOTES_DIR else None


def log(msg: str) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with LOG_PATH.open("a") as f:
        f.write(f"{ts} {msg}\n")


def find_touched_session_notes(transcript_path: str) -> list:
    """Scan transcript JSONL for Write/Edit-style tool_use targeting session notes."""
    if _SESSION_NOTES_PREFIX is None:
        return []
    touched = set()
    with open(transcript_path) as f:
        for line in f:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            msg = entry.get("message") or {}
            content = msg.get("content") or []
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") != "tool_use":
                    continue
                if block.get("name") not in TOUCH_TOOLS:
                    continue
                inp = block.get("input") or {}
                fp = inp.get("file_path") or inp.get("notebook_path") or ""
                if fp.startswith(_SESSION_NOTES_PREFIX) and fp.endswith(SESSION_SUFFIX):
                    touched.add(fp)
    return sorted(touched)


def build_marker(reason: str, self_path: str, all_touched: list) -> str:
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    siblings = [p for p in all_touched if p != self_path]
    sibling_links = ", ".join(f"[[{Path(p).stem}]]" for p in siblings)
    if not siblings:
        body = f"*Paused {now} (`{reason}`).*"
    elif len(siblings) == 1:
        body = f"*Paused {now} (`{reason}`). Other note paused in same session: {sibling_links}.*"
    else:
        body = f"*Paused {now} (`{reason}`). Other notes paused in same session: {sibling_links}.*"
    return f"\n---\n\n{body}\n"


def main() -> int:
    if ac.is_nested():
        return 0

    if _SESSION_NOTES_PREFIX is None:
        return 0

    dry_run = "--dry-run" in sys.argv

    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError as e:
        log(f"ERROR: failed to parse stdin JSON: {e}")
        return 0

    cwd = payload.get("cwd", "")
    transcript_path = payload.get("transcript_path", "")
    reason = payload.get("reason", "unknown")

    # If a project prefix is configured, only fire when cwd is under it.
    if ac.PROJECT_PREFIX and not cwd.startswith(ac.PROJECT_PREFIX):
        log(f"skip: cwd {cwd!r} not under project_prefix {ac.PROJECT_PREFIX!r}")
        return 0

    if not transcript_path or not Path(transcript_path).exists():
        log(f"skip: transcript_path {transcript_path!r} missing or unreadable")
        return 0

    try:
        touched_raw = find_touched_session_notes(transcript_path)
    except OSError as e:
        log(f"ERROR: reading transcript {transcript_path!r}: {e}")
        return 0

    touched = [fp for fp in touched_raw if Path(fp).exists()]
    skipped = [fp for fp in touched_raw if not Path(fp).exists()]
    for fp in skipped:
        log(f"skip: {fp!r} from transcript but not on disk (rejected or deleted write?)")

    if not touched:
        log(f"no extant session notes touched; reason={reason}; nothing to mark")
        return 0

    marked = 0
    for fp in touched:
        marker = build_marker(reason, fp, touched)
        if dry_run:
            print(f"DRY-RUN would append to {fp}:\n{marker}")
            continue
        try:
            with open(fp, "a") as f:
                f.write(marker)
            marked += 1
        except OSError as e:
            log(f"ERROR: writing to {fp!r}: {e}")

    if not dry_run:
        log(f"marked {marked}/{len(touched)} notes; reason={reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
