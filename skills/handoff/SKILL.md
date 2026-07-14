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

**NEVER `cd` anywhere while running this skill** — not even to check something, and not in the final verification. The Bash tool's working directory persists for the REST OF THE SESSION, and Claude Code propagates it as the hook `cwd`, which drives session-note naming: a stray `cd` refiles the note under whatever directory you landed in (observed live — one run refiled a note after its own verification step `cd`'d into the notes directory). Use `git -C <path>`, absolute paths, and `find <abs-path>` instead. This rule outranks convenience everywhere below.

## 0. Find the session notes directory

Read `~/.claude/hooks/audit-config.toml` (if it exists) and extract `session_notes_dir`. If not configured, ask the user where their session notes live before proceeding. Expand `~` to the home directory.

## 1. Resolve repo/dir, session name, and timestamp

Resolve the session from `$CLAUDE_CODE_SESSION_ID`, never by guessing at "the newest transcript". Two traps this avoids, both hit live:

- **`ls -t` is not a reliable time sort.** `ls` is commonly aliased (e.g. to `eza`, where `-t` selects a *time field* rather than a sort order), in which case it silently returns an unsorted first match. With several sessions open on the same project it then resolves a DIFFERENT session's title. Never use `ls -t` here; use `find`.
- **`pwd` is not stable.** A Bash `cd` earlier in the session persists, so a `pwd`-derived project dir can point at the wrong project entirely — or at no project at all.

```bash
SID="$CLAUDE_CODE_SESSION_ID"                                  # exact; set in every Bash call
TX=$(find "$HOME/.claude/projects" -maxdepth 2 -name "$SID.jsonl" 2>/dev/null | head -1)
# Fallback ONLY if the env var is unavailable: newest by mtime via find (never `ls -t`).
# GNU coreutils: use `-printf '%T@ %p\n'` in place of the BSD/macOS `stat -f` below.
[ -z "$TX" ] && TX=$(find "$HOME/.claude/projects" -maxdepth 2 -name '*.jsonl' -exec stat -f '%m %N' {} + 2>/dev/null | sort -rn | head -1 | cut -d' ' -f2-)
NAME=$(grep -hoE '"customTitle":"[^"]*"' "$TX" 2>/dev/null | tail -1 | sed -E 's/.*:"(.*)"/\1/')
[ -z "$NAME" ] && NAME=$(grep -hoE '"aiTitle":"[^"]*"' "$TX" 2>/dev/null | tail -1 | sed -E 's/.*:"(.*)"/\1/')
STAMP=$(date +%Y.%m.%d.%H%M)
DIR=$(git rev-parse --show-toplevel 2>/dev/null || pwd); REPO=$(basename "$DIR")
```

- **session name**: `$NAME` — the EFFECTIVE title. `customTitle` is the user's `/rename`; `aiTitle` is the auto name (derived from the first prompt — can be junk if that prompt was vague). If the user named the handoff explicitly in their request, use that instead.
- **repo/dir**: `$REPO` — basename of the git toplevel, else the cwd basename. Capture it ONCE, here, and reuse that value verbatim in every later step; do not re-derive it after any other Bash call.
- **stamp**: `$STAMP`.

Replace any `/` in each part with `-`. Sanity-check the resolved name against what you know of this session before using it: if `$NAME` doesn't describe the conversation you just had, the resolution is wrong — stop and say so rather than filing a handoff under another session's title.

## 2. Session document (append-only)

Append a brief current-state entry to THIS session's Session note in the configured `session_notes_dir` — the ` - Session.md` you've maintained this session. If none exists, create one as `<stamp> - <repo-or-dir> - <session-name> - Session.md` (same `<repo-or-dir> - <session-name>` as the handoff in §3, just the ` - Session.md` suffix).

**Reconcile the name first (backstop for a late `/rename`, and for a drifted repo).** The session-note discipline auditor auto-renames the note when the user renames the session mid-flight, but if they renamed it at the very end (no turn followed to fire the hook) the file may still carry the old title. Separately, the note's REPO component can be wrong: it is assigned from the live hook `cwd`, so a note created (or auto-renamed) while the session's cwd was momentarily elsewhere gets filed under that directory — including scratch dirs that no longer exist. Locate the note by session id rather than by guessing at the name:

```bash
cat "$HOME/.claude/session-state/$CLAUDE_CODE_SESSION_ID.json"   # {session_note_path, stamp, repo, title}
```

Before appending: if EITHER the repo or the title component differs from `$REPO` / `$NAME` as resolved in §1, rename the file to `<stamp> - <repo-or-dir> - <session-name> - Session.md` — preserve the ORIGINAL `<stamp>`, swap only the wrong components — and best-effort rewrite any `[[wikilinks]]` to it elsewhere under `session_notes_dir`. A bare `mv` does NOT update the registrar state, and a stale state re-triggers the auto-rename on the next stop, so write the state back after renaming:

```bash
python3 -c "import sys; sys.path.insert(0,'$HOME/.claude/hooks'); import _audit_common as ac; ac.set_session_note_state('$CLAUDE_CODE_SESSION_ID', note_path='<new abs path>', stamp='<stamp>', repo='$REPO', title='$NAME')"
```

Then append.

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
