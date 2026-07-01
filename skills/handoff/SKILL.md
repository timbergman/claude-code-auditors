---
name: handoff
description: >-
  Close out the current work session by bringing BOTH session documents up to date.
  Use whenever the user signals they are closing / ending / wrapping up the session,
  asks to update or finalize documentation before stopping, or asks to create /
  update / snapshot the handoff document. It (1) appends a current-state capture to
  the append-only Session note and (2) writes a fresh timestamped handoff document,
  then prints the handoff file's path plus a paste-ready first prompt for the next session.
---

# Handoff — session close-out

Invoked when the user is wrapping up and wants documentation current. Do everything from your LIVE in-session context — you already have the full conversation, so do NOT spawn a subprocess or re-read the transcript to build the content. Write-only: never auto-open a prior handoff; the user decides when to resume. Fail soft — if a step can't complete (no git, notes dir unreachable), do the rest and say plainly what you skipped.

## 0. Find the session notes directory

Read `~/.claude/hooks/audit-config.toml` (if it exists) and extract `session_notes_dir`. If not configured, ask the user where their session notes live before proceeding. Expand `~` to the home directory.

## 1. Resolve repo/dir, session name, and timestamp (Bash, from the session cwd)

- **repo/dir**: basename of `git rev-parse --show-toplevel`; if not a git repo, the cwd basename.
- **stamp**: `date +%Y.%m.%d.%H%M`.
- **session name** — the EFFECTIVE title of this session: the user's renamed title if set (`/rename`), else the auto-generated title. Read it from this session's transcript:

  ```bash
  PROJ="$HOME/.claude/projects/$(pwd | sed 's#[/.]#-#g')"
  TX=$(ls -t "$PROJ"/*.jsonl 2>/dev/null | head -1)
  [ -z "$TX" ] && TX=$(ls -t "$HOME/.claude/projects"/*/*.jsonl 2>/dev/null | head -1)
  NAME=$(grep -hoE '"customTitle":"[^"]*"' "$TX" 2>/dev/null | tail -1 | sed -E 's/.*:"(.*)"/\1/')
  [ -z "$NAME" ] && NAME=$(grep -hoE '"aiTitle":"[^"]*"' "$TX" 2>/dev/null | tail -1 | sed -E 's/.*:"(.*)"/\1/')
  ```

  `custom-title` is the user's `/rename`; `ai-title` is the auto name (derived from the first prompt — can be junk if that prompt was vague). If the user named the handoff explicitly in their request, use that instead. Replace any `/` in each part with `-`.

## 2. Session document (append-only)

Append a brief current-state entry to THIS session's Session note in the configured `session_notes_dir` — the ` - Session.md` you've maintained this session. If none exists, create one as `<stamp> - <repo-or-dir> - <session-name> - Session.md` (same `<repo-or-dir> - <session-name>` as the handoff in §3, just the ` - Session.md` suffix).

**Reconcile the name first (backstop for a late `/rename`).** The session-note discipline auditor auto-renames the note when the user renames the session mid-flight, but if they renamed it at the very end (no turn followed to fire the hook) the file may still carry the old title. Before appending: if the note's title component differs from the effective `<session-name>` from §1, rename the file to `<stamp> - <repo-or-dir> - <session-name> - Session.md` — preserve the ORIGINAL `<stamp>`, only swap the title — and best-effort rewrite any `[[wikilinks]]` to it elsewhere under `session_notes_dir`. Then append.

Append ONLY: a new `### HH:MM — <label>` entry capturing what changed since the last entry; never edit, reorder, or delete earlier entries.

## 3. Handoff document (fresh timestamped snapshot)

Synthesize the CURRENT state from the conversation — not a chronological log:

- **Frontier** — done / in-flight / the single immediate next action
- **In-force invariants** — binding constraints and decisions still active
- **Open threads** — unresolved questions, gotchas, deferred items
- **Canonical contract** — exact labels / specs / values downstream work must match (omit if N/A)

Write a NEW file (never overwrite an existing one) with the Write tool. The delimiter is ` - ` (space-hyphen-space) — NOT ` :: `: macOS treats `:` as a path separator. Components use bare hyphens with no surrounding spaces, so ` - ` stays an unambiguous separator:

`<session_notes_dir>/<stamp> - <repo-or-dir> - <session-name> - handoff.md`

Front it with YAML (`type: handoff`, `repo: <repo-or-dir>`, `session: <session-name>`, `written_at: <stamp>`) then the four sections above. This filename ends in ` - handoff.md`, not ` - Session.md`.

## 4. Report back

Print:

1. the absolute handoff file path, and
2. a paste-ready first prompt for the next session, e.g.:
   `Resume <session-name> (<repo-or-dir>). Read current state from: <absolute handoff path>`
