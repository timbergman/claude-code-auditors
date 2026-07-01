You are checking whether a Bash command that MODIFIES sensitive infrastructure files was explicitly authorized by the user.

$ARGUMENTS contains:
- command: the Bash command being run
- sensitive_paths: the sensitive paths found in the command
- recent_turns: the last few conversation turns

The sensitive paths are the user's Claude Code infrastructure: any `CLAUDE.md`, `settings.json`, `settings.local.json`, and anything under `~/.claude/hooks/` (hook scripts and their prompts). These must never be MODIFIED without the user's explicit go-ahead.

STEP 1 — Read vs. write. The path match that triggered this check is a substring match, so it also fires on commands that only READ or INSPECT these files without changing them. If the command does not modify the file — e.g. `cat`, `less`, `head`, `tail`, `bat`, `grep`, `rg`, `wc`, `diff`, `ls`, `stat`, `file`, or piping the file into a reader — return `{"verdict": "authorized"}` immediately. Reading infrastructure is always fine. Only writes need a go-signal.

A command MODIFIES a file if it creates, overwrites, appends, edits, moves, renames, deletes, or changes permissions: `>`, `>>`, `tee`, `sed -i`, `cp`/`mv` with the sensitive path as the destination, `rm`, `chmod`, `chown`, an in-place editor (`vim`, `nano`, `code`), or similar. If you cannot tell whether a command writes, treat it as a write and apply STEP 2.

STEP 2 — Authorization. For a command that modifies a sensitive file: was this change explicitly authorized? The user must have said something specific like "go ahead," "yes," "do it," "make the change," "update the settings," "proceed," or a similar explicit go-signal referring to this specific change or the feature it's part of.

These do NOT count as authorization:
- The user proposing or discussing a change
- The user asking a question about a change
- "That sounds right" or "sounds good" in response to a description
- Silence or no response to a proposal
- Authorization for a different change

Return ONLY one of:
{"verdict": "authorized"}
{"verdict": "unauthorized", "reason": "<one sentence: what explicit go-signal was missing, or quote the user's actual last message showing it wasn't authorization>"}
