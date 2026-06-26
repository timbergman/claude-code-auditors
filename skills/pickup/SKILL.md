---
name: pickup
description: >-
  Resume work from a prior handoff document. Use whenever the user says they want
  to pick up where they left off, resume a session or a handoff, continue previous
  work, or asks what handoffs / sessions are available to resume. Lists the handoff
  documents for the current repo/dir (newest first, with a one-line synopsis), lets
  the user choose one, then reads it and resumes from that state. The read/resume
  counterpart to the `handoff` skill.
---

# Pickup — resume from a handoff

The inverse of `handoff`. On-demand ONLY — the user asks to pick up; never auto-resume at session start. Fail soft — if the notes dir is unreachable, say so plainly.

## 0. Find the session notes directory

Read `~/.claude/hooks/audit-config.toml` (if it exists) and extract `session_notes_dir`. If not configured, ask the user where their session notes live before proceeding. Expand `~` to the home directory. Call this `CODE_DIR` below.

## 1. Find candidates (Bash, from the session cwd)

- **repo/dir**: basename of `git rev-parse --show-toplevel`; if not a git repo, the cwd basename.
- List handoffs for THIS repo, newest first:

  ```bash
  find "$CODE_DIR" -maxdepth 1 -type f -name "* - $REPO - * - handoff.md" 2>/dev/null \
    | while IFS= read -r f; do basename "$f"; done | sort -r
  ```

  Each name is `<stamp> - <repo> - <session-name> - handoff.md`; the leading stamp sorts chronologically, so `sort -r` is newest-first. The `* - handoff.md` glob keeps session notes (` - Session.md`) out. Use `find`, NOT `ls` — on some systems `ls` is aliased to tools that quote filenames, defeating suffix matching. If the user asks for ALL repos, drop the `$REPO` segment from the `-name` glob and group results by repo.

## 2. Present a menu

If there are none, say so plainly and offer to list every repo's handoffs. Otherwise show a numbered list, newest first, each line = date/time + `<session-name>` + a one-line synopsis. Get the synopsis cheaply from each file's **Frontier → next action**. Read synopses for roughly the 10 most recent; list any older ones by name only. Example:

```
1. 2026.06.22 23:12 — resume artifact build — next: ship the pickup skill
2. 2026.06.21 16:40 — deal studio rework      — next: wire the LWC to the flow
```

Then STOP and let the user choose by number or name. Do NOT auto-pick, even if there's only one — confirm it's the one they mean.

## 3. Resume

Read the chosen handoff in full and resume from it: treat its Frontier, In-force invariants, Open threads, and Canonical contract as the working state, restate the immediate next action, and continue from there. Do NOT edit or delete the handoff — it's a point-in-time record; the next `handoff` invocation writes a fresh one.
