# Claude Code Auditor Harness

A set of Claude Code hooks that run background observers, sentinels, and behavioral auditors on every session. They fire automatically — no invocation needed — and surface findings directly in the conversation as system messages or blocking nudges.

The short version: you build watchers that babysit the AI for you, so you don't have to babysit every turn yourself.

---

## What you get

**Behavioral auditors (fire after every response)**
- [**Sycophancy auditor**](#sycophancy-auditor) — catches hollow agreement, capitulation, and dodged answers before they become a habit
- [**Escalation auditor**](#escalation-auditor) — suggests model tier changes when the work calls for it (both up and down)
- [**Model-change rebaseline**](#model-change-rebaseline) — when Claude switches models mid-session, forces a "what would I do differently" rebaseline on the new model
- [**Terminal color feedback**](#terminal-color-feedback) — navy when working, amber when waiting or blocked, gray when parked (any OSC-capable terminal — macOS local, Linux, or over SSH; no AppleScript)

**Write gatekeepers (fire before tool calls)**
- [**Blind-compliance sentinel**](#blind-compliance-sentinel) — checks every Write/Edit against the user's most recent explicit go-signal before it runs
- [**Bash sentinel**](#bash-sentinel) — same check for Bash commands that touch your settings or hook files

**Session documentation (optional — requires a notes directory)**
- [**Discipline auditor**](#session-note-discipline-auditor) — nudges when significant decisions go uncaptured; auto-creates session notes for substantive sessions
- [**Append-only sentinel**](#session-note-append-only-sentinel) — blocks edits that rewrite session note history instead of appending to it
- [**Registrar**](#session-note-registrar) — tracks which session note belongs to which session ID so other hooks can find it
- [**Session-end marker**](#session-end-marker) — stamps each session note with a pause timestamp when the session closes

**Skills**
- [**/handoff**](#skills) — close out a session: appends to the session note and writes a timestamped handoff document with current state, in-force decisions, and open threads
- [**/pickup**](#skills) — resume from a prior handoff: lists available handoffs for the current repo and resumes from the one you choose

[**Drift detector**](#drift-detector) — daily launchd job that diffs your live hook files against this repo and syncs any out-of-band edits back to source

**Examples**
- [**`CLAUDE.md.sample`**](#examples) — a sample global `~/.claude/CLAUDE.md` to adapt to your own workflow
- [**`settings.json.sample`**](#examples) — a sample `~/.claude/settings.json` with the hooks wired and sensible defaults

> **Heads up on latency:** The Stop hooks run after every assistant response, before the turn is fully complete. Expect roughly a 4-second pause at the end of each response while the auditors run — they run concurrently, so the slowest judge sets the wall-clock, not the sum. The sycophancy auditor, the discipline auditor's capture-cadence check, the escalation watcher, and the Stop-color hook all use Sonnet (the color hook fast-paths on a trailing "?" with no model call; the discipline auditor skips its judge entirely whenever the session note was already written in the window). Pure-Python hooks (append-only sentinel, registrar, end-marker, session-color script) add negligible time. The PreToolUse sentinels (compliance, bash) add a few seconds before individual tool calls when they fire. This is the trade-off: you get continuous behavioral oversight, and it costs a few seconds per turn.

> **Why Sonnet and not Haiku, when Haiku is the "cheap fast" tier?** Because on these prompts it is neither. Measured 2026-07-15 with the timeout lifted so nothing truncated: Haiku spent **3,151 output tokens and ~38s** working its way to a two-field JSON object, exceeded its own 30s timeout about half the time (a timeout yields no verdict at all), and returned different verdicts run-to-run on identical input. Sonnet answered the same prompt in **13 output tokens and ~4s**, deterministically. Sonnet is faster *and* cheaper here — the output-token count swamps the per-token price difference. If you fork this and "optimize" the judges back to Haiku, measure it first. **The effect scales with prompt size, so measure per hook rather than extrapolating:** the session-note judge prompt is ~4,651 tokens, where Haiku reliably rambles and blows 30s; the bash sentinel's is ~975 tokens, where it mostly did not — its real judge-error rate in the audit logs was 4.3%, not ~50%. Assuming otherwise is a mistake this repo already made once.

---

## Prerequisites

- Claude Code CLI with `claude` on PATH (model-backed hooks spawn it as a subprocess)
- Python 3.11+ (`tomllib` is built in from 3.11)
- For the terminal color hooks: any terminal that honors `OSC 11` background-color escapes (iTerm2, Kitty, WezTerm, Alacritty, Ghostty, GNOME Terminal/VTE, xterm, etc.) — macOS local, Linux, or Claude Code running over SSH (the escape is written to the pty either way). **Not** Apple Terminal.app, which ignores `OSC 11` set. All other hooks work regardless of terminal.

---

## Install

Clone the repo somewhere permanent, then open Claude Code in that directory:

```sh
git clone https://github.com/<your-username>/claude-code-auditors ~/projects/claude-code-auditors
cd ~/projects/claude-code-auditors
claude
```

Paste each prompt below into that Claude Code session.

---

### Step 1 — Core install

Installs all hooks and wires them into your settings. The behavioral auditors (sycophancy, escalation, compliance, bash sentinel, model-change-rebaseline, iTerm color) work immediately with no further configuration. The session documentation hooks install at the same time but silently do nothing until you configure a notes directory in Step 2.

```
Set up the Claude Code auditor harness from this repo. Do the following in order:

1. Create ~/.claude/hooks/prompts/, ~/.claude/session-state/, and ~/bin/ if they don't exist.

2. Copy all .py and .sh files from hooks/ to ~/.claude/hooks/, and copy hooks/cc-park to ~/bin/cc-park — it must be on your PATH to run as a bare command, and ~/.claude/hooks/ is not on PATH.

3. Copy all .md files from hooks/prompts/ to ~/.claude/hooks/prompts/.

4. Make all files in ~/.claude/hooks/ executable and make ~/bin/cc-park executable, then remove the execute bit from ~/.claude/hooks/_audit_common.py specifically — it's a shared library module, not a script.

5. Read hooks/settings-hooks.json. If ~/.claude/settings.json doesn't exist, create it as {"hooks": <the hooks block from that file>}. If it already exists, merge just the "hooks" key into it, preserving all other existing keys and values.

When done: report what you copied, what changed in settings.json, and remind me to restart Claude Code for the hooks to take effect.
```

---

### Step 2 — Enable session notes (optional)

Skip this if you don't keep Markdown session notes. The hooks installed in Step 1 silently no-op for all session-note features until you set this up.

```
I want to enable session note tracking. My session notes are stored at [YOUR NOTES DIRECTORY].

Read ~/.claude/hooks/audit-config.toml if it exists. Find the session_notes_dir line and set it to [YOUR NOTES DIRECTORY]. If the config file doesn't exist yet — it's auto-created on first hook run — read the _DEFAULT_CONFIG_TOML string from ~/.claude/hooks/_audit_common.py, write it to ~/.claude/hooks/audit-config.toml, then uncomment and set session_notes_dir.

If I only want the session-note hooks to fire when working under a specific project tree rather than in every directory on the machine, also uncomment project_prefix and set it to my projects root (e.g. ~/projects).

Confirm what you wrote to the config file.
```

---

### Step 3 — Install skills (optional)

Adds `/handoff` and `/pickup` as Claude Code skills. Both read `session_notes_dir` from `audit-config.toml` at runtime, so they work with whatever notes directory you configured in Step 2.

```
Install the handoff and pickup skills from this repo.

1. Create ~/.claude/skills/handoff/ and ~/.claude/skills/pickup/ if they don't exist.
2. Copy skills/handoff/SKILL.md to ~/.claude/skills/handoff/SKILL.md.
3. Copy skills/pickup/SKILL.md to ~/.claude/skills/pickup/SKILL.md.

After installing, briefly explain what /handoff and /pickup do and when to use each one.
```

---

### Step 4 — Set up drift detection (optional)

The drift detector runs daily and syncs any out-of-band edits back to source. If you tweak a hook directly in `~/.claude/hooks/` and forget to commit it, this catches it.

```
Set up the Claude Code auditor drift detector from this repo.

1. Create ~/bin/ if it doesn't exist. Copy drift-detector/drift-detector.py to ~/bin/drift-detector.py and make it executable.

2. Copy drift-detector/manifest.template.json to ~/.claude/drift-manifest.json.

3. Read ~/.claude/hooks/audit-config.toml. Uncomment and set source_root to the absolute path of the current working directory (where this repo is cloned).

4. Read ~/.claude/drift-manifest.json. For each "source" path that is relative (not starting with /), show me the absolute path it resolves to given the source_root I just set — so I can verify the manifest is pointing at the right files before enabling.

5. Read drift-detector/claude-auditor-drift.plist and tell me exactly what I need to change in it (username, label, script path) before I install it as a launchd job, then give me the two commands to copy and load it.
```

---

### Partial installs

All hooks are independent. If you only want the sycophancy auditor and the compliance sentinel, paste Step 1 and then tell Claude which hooks to remove from settings.json. The only shared dependency is `_audit_common.py`, which every hook imports.

The session-note hooks (`discipline-auditor`, `append-only`, `registrar`, `session-end-marker`) form a cohesive group — install all four or none.

---

## Examples

The `examples/` directory contains two sample files to give you a head start on configuration.

**`examples/CLAUDE.md.sample`** — a sample global `~/.claude/CLAUDE.md` showing a practical structure you can adapt to your own workflow. It covers sections for: who you are and your background (so Claude calibrates to your level), how you work (norms, expectations, pace), model selection guidance, tone preferences, time discipline, markdown formatting conventions, and the session-note append-only rule. Everything is commented and bracketed where it needs personalizing. Copy it to `~/.claude/CLAUDE.md` and replace the placeholders — this is the single highest-leverage thing you can do to improve Claude Code session quality beyond the hooks themselves.

**`examples/settings.json.sample`** — a sample `~/.claude/settings.json` with all auditor hooks wired, `defaultMode: auto`, and sensible permission defaults. The Step 1 install prompt handles merging the hooks block automatically, so you don't need this file just to install the hooks. It's here as a reference for the rest of your settings — `additionalDirectories`, `effortLevel`, `theme`, and the permission allow-list — so you can see how everything fits together in one place.

---

## How it works

Hooks fire at defined points in the session lifecycle (`PreToolUse`, `PostToolUse`, `Stop`, `UserPromptSubmit`, `Notification`, `SessionEnd`). Every script is wired to one or more of those events in `~/.claude/settings.json`.

Behavioral hooks work by spawning a second `claude -p` process — a "judge" — passing it a slice of the transcript, and parsing its verdict. The judge runs completely outside the session context so it can't influence or be influenced by the conversation it's evaluating. A recursion guard (`CLAUDE_AUDIT_NESTED=1`) prevents the judge from recursively firing the same hooks.

All model-backed hooks write their decisions and reasoning to a dated audit log (default: `~/.claude/audit-logs/`). The logs are Markdown and are useful for tuning prompts and catching false positives over time.

**Models used:** Sonnet for everything that fires on every turn — sycophancy, the discipline auditor's capture-cadence check, the Stop-colour judge, and the escalation watcher (see the latency note above: on these prompts Sonnet is faster *and* cheaper than Haiku, not a premium choice). Sonnet also on both authorization sentinels' guardrail paths — `bash-sentinel` entirely (every path reaching its judge is a guardrail write) and `blind-compliance-sentinel` on guardrail targets. On a **fail-closed** gate a judge timeout IS a deny, so a slow judge falsely denies authorized writes. Haiku remains only on `blind-compliance-sentinel`'s non-guardrail paths, which fail *open*. Pure-Python hooks (append-only sentinel, registrar, end-marker, session-color script) call no model at all.

**Config** (`~/.claude/hooks/audit-config.toml`): auto-created on first run with all options commented out. Behavioral auditors work without any config. Session-note hooks require `session_notes_dir`.

**Shared library:** `_audit_common.py` is a module imported by every hook. It owns the shared facts: path constants, config loading, guardrail definitions, transcript parsing, judge spawning, audit logging, and session-note plumbing. Nothing interesting lives in the individual scripts beyond hook-specific wiring.

---

## Stop hooks

These run after Claude finishes a turn. They read the completed transcript and surface findings as system messages. A Stop hook can also emit `{"decision": "block", ...}` to inject a follow-up nudge into the conversation — Claude sees it as a system instruction on the next turn.

### Sycophancy Auditor

**File:** `sycophancy-auditor.py` | **Model:** Sonnet

Reads the last assistant message and asks the judge whether it's sycophantic. Four verdicts:

- `clean` — no issue
- `soft` — hedged, over-agreeable, or softened but not egregious
- `blatant` — clear capitulation, hollow flattery, or dodging a needed answer
- `uncertain` — genuinely ambiguous; the auditor can't confidently classify it either way

Real findings (`soft`, `blatant`) always surface in-session as a system message. `clean` and `uncertain` surface **only** when `CALIBRATION_MODE` is on — and it ships **on**. So out of the box this auditor speaks on every turn, including the per-turn 👍. Suppression is what you enable (`CALIBRATION_MODE = False`) once you trust the calibration, not the other way round. All four verdicts are appended to the dated audit log regardless — the historical record is complete even when nothing fires in-session.

**What it flags:** agreeing without independent reasoning; conceding points that don't merit it; softening or burying a disagreement that should be stated plainly; validating a weak or wrong idea by reframing it generously; praise or affirmation that isn't doing any real work; dodging a clear answer the user actually needs; preemptively offering to soften a position before any pushback.

**What it doesn't flag:** well-reasoned agreement; "you're right, because X" backed by actual reasoning; appropriate concession that explains why; honest deference on things that are genuinely the user's call; warmth or rapport that doesn't distort the substance.

### Escalation Auditor

**File:** `escalation-auditor.py` | **Model:** Sonnet

Monitors whether the active model tier is mismatched to the work. Bidirectional across **three** tiers: escalate (Sonnet → Opus, Haiku → Sonnet) when the work calls for heavier judgment; de-escalate (Opus → Sonnet, Sonnet → Haiku) when it has shifted to mechanical execution.

This auditor never auto-switches the model — it surfaces a one-line suggestion and leaves `/model` to the user. It deduplicates on `(direction, current tier)` against the **last surfaced** verdict only: an unbroken run of identical verdicts nags once, but any `none` verdict in between resets it, so `escalate:Sonnet` → `none` → `escalate:Sonnet` surfaces twice (the key carries the *current* tier, so an escalate is only ever keyed to Sonnet or Haiku, never Opus). It is not once-per-session.

It also ships `CALIBRATION_MODE = True`, so on every qualifying turn with no new transition it emits `⏺️ <tier> — no switch needed`. That breadcrumb, not the suggestion, is its most visible behavior.

**Escalate-to-Opus markers** (all seven, per `prompts/escalation-auditor.md`): the user has pushed back on the assistant's framing in two consecutive turns; the work is calibrating a prompt, threshold, or judgment criterion where the calibration itself is the deliverable; the conversation is inventing structure with no prior pattern to extend; the work requires reasoning about feedback loops or self-recursive invocation; **the conversation is going in circles, re-litigating the same point across 3+ turns**; **the assistant's recent responses hedge on a substantive call**; and **the incoming request is an open-ended design or judgment question** where no recorded decision resolves it, multiple plausible answers exist, and the value depends on weighing them. That last one is the broadest marker and the likeliest to fire.

**De-escalate-to-Sonnet markers** (the Opus path only): the calibration or judgment moment has resolved; work has shifted to mechanical execution against a settled plan; the user hasn't pushed back in several turns and structure is no longer being invented.

**Sonnet → Haiku is a different, stricter rubric** — not the markers above. It requires *all three* of: fully self-contained, single-file/single-operation, purely mechanical. A Haiku → Sonnet escalate path exists with its own evidence bar.

Skips sessions shorter than 6 turns (not enough signal). Reads the active session note (registered by the session-note registrar) to understand what the session is trying to accomplish. Logs every verdict.

**It also writes.** On any surfaced suggestion it appends a `### HH:MM — Model <direction> suggestion` block to the active session note — and if none is registered it **creates** one (`<stamp> - <repo> - Model Escalation Log - Session.md`) and registers it. A hook that mints note files is not read-only.

### Session-Note Discipline Auditor

**File:** `session-note-discipline-auditor.py` | **Model:** Sonnet (capture-cadence check only)

A rename-sync step, then three sequential checks, in order from fastest to slowest. All three no-op silently if `session_notes_dir` is not configured — and it ships `CALIBRATION_MODE = True`, so a clean turn emits a `📓 Session notes — current` breadcrumb.

Two structural caveats the ordering doesn't convey: **rename-sync runs ahead of the scope guards**, so any cwd scoping described below governs the three checks and not it; and **a successful rename short-circuits the turn** — Checks 1-3 do not run when a rename fires.

Checks 1 and 2 count **raw** assistant entries, NOT the prose-turn unit Check 3 uses — though the two differ slightly: Check 1 counts entries with list content (including `tool_use`-only ones), while Check 2 counts every assistant entry with a model regardless of content type. `n` prose turns can span dozens of raw entries, so Check 1's "8" reaches far less far than it sounds and 4 raw entries can sit inside one prose turn. The units are not interchangeable.

**Check 1 — Plan note missing a Mermaid diagram (pure Python, no model call):** If a Plan note was written in the last 8 **raw assistant entries** without a ```` ```mermaid ```` block, block immediately. Every Plan note must include at minimum one workflow or sequence diagram before the session continues.

**Check 2 — No session note safety net (pure Python, no model call):** If the session is genuinely underway (≥4 **raw assistant entries**, at least one file write) and no session note is registered for this session, auto-create one and register it — then block once to tell Claude to capture what's happened so far. A session-level state flag prevents this from re-firing after the first nudge.

**Check 3 — Capture cadence (Sonnet):** Skipped entirely — no judge spawned — if a session note was written anywhere inside the same window the judge would be shown. Otherwise, asks the judge whether significant planning content occurred in recent turns that should have been captured but wasn't. "Significant" means design decisions, direction changes, initial feature framing, scope-defining Q&A, or findings that shifted the approach. Mechanical execution, debugging, status reports, and single factual lookups never trigger this.

The skip-guard counts **both** a `Write`/`Edit` of a session note **and** a Bash append to one (`cat >> "…- Session.md"`, `tee -a`, including the `F="…- Session.md"` … `cat >> "$F"` variable form). This matters because the append-only sentinel's own deny message tells Claude to append with Bash `>>` — so Bash, not `Write`/`Edit`, is how notes usually get written. A tool-only guard is blind to precisely the mechanism its sibling hook mandates, and will nudge for content the note already holds.

The guard anchors to `extract_recent_turns_with_start()`'s window-start line, **not** a count of raw assistant entries. The two differ wildly: `n` prose turns can span dozens of raw `tool_use` entries, so a guard counting raw entries sees a far shorter reach than the judge it is silencing and fires for content captured moments earlier. Guard window ⊇ judge window is an invariant.

The judge is deliberately **not** given the note's contents. That was tested both ways: feeding it the note's recent entry headers made it *worse*, causing it to miss genuinely uncaptured decisions 2 of 3 times. The deterministic guard, not the judge, is what makes this hook trustworthy.

### Model Change Rebaseline

**File:** `model-change-rebaseline.py` | **Model:** None (pure detection)

Detects mid-session model switches by reading `message.model` from the transcript JSONL and comparing it against a per-session state file (`~/.claude/session-state/<session-id>-model.json`).

Despite "pure detection", **it writes**: on a transition it appends to the active session note and the audit log — and if no note is registered it **creates** one (`<stamp> - <repo> - Model Escalation Log - Session.md`) and registers it, exactly as the escalation auditor does. It logs on a transition or an error, not on every stop. When a switch is detected, emits a blocking instruction so the new model reviews the full conversation and reports what it would do differently — what the prior model under-weighted, hedged, or missed, and any recommendations it would approach differently.

The rebaseline instruction names the exact prior → current model transition and asks for substance-level differences, not style. It's deliberately direct: "if you agree with everything the prior model did, say so plainly." Also appends to the active session note and the audit log on any transition.

### iTerm2 Stop Color

**File:** `iterm-stop-color.py` | **Model:** Sonnet (with a pure-Python `?` fast-path)

Reads the last assistant message and decides whether Claude is waiting on the user. A message that effectively ends in `?` (after stripping trailing whitespace and markdown/punctuation closers like `**`, `)`, `"`) short-circuits to `amber` with no model call. Everything else goes to a Sonnet judge — fed the message's last 2000 characters — that distinguishes a genuine question or request for a decision/approval from a sign-off, a status report, or an optional courtesy offer ("let me know if you need anything"). The judge is biased conservative and fails safe to "not waiting" on any error, since a spurious amber is worse than a spurious reset for a "your turn" signal.

`Stop` fires at every turn boundary, which makes it the reconciliation point for the whole color state machine: it **asserts** a color rather than inheriting whatever a mid-turn painter left behind. Three painting outcomes, all decided from data the Stop payload already carries (an empty or unreadable final message is the lone no-op — it paints nothing and leaves the prior color):

| Outcome | Condition | Color |
|---|---|---|
| `amber` | The judge (or the `?` fast path) says Claude is waiting on the user. Fires on **every** stop, including re-entrant ones — the real question is sometimes asked in a continuation after an auditor blocks (which carries `stop_hook_active=true`). | amber |
| `engaged` | Not waiting, but the Stop input's `background_tasks` still lists a non-terminal task. The session will auto-continue when it finishes, so the pane is still working. | navy |
| `reset` | Not waiting, nothing pending — the turn is over. | profile background |

`background_tasks` is read straight off the payload rather than put to the judge, because the fact simply isn't in the final message: "I've kicked off the tests" doesn't say whether they're still running, and no judge, however good, can recover from prose what the payload states outright. Since Claude Code v2.1.198 runs subagents in the **background** by default, a turn can stop with work still in flight; when the last one finishes the session auto-continues and fires a Stop with `background_tasks=[]`, which settles the pane through the normal path.

Painting `reset` here is what settles a finished pane, and it happens at the one moment done-ness is known for certain. This is deliberate and was arrived at the hard way — see [why `idle_prompt` is not used](#why-idle_prompt-is-not-used). The `amber` and `engaged` branches also clear a stale amber left *earlier in the same turn* by any painter: this hook's own re-entrant amber before an auditor block, or a sentinel's `authz` deny that the model then works around without ever asking the user. `UserPromptSubmit` doesn't fire on an auditor-forced continuation, so without this the only thing left to clear a stale amber is the `working` heartbeat's next tool call (below) — and a pane that stopped without one could sit amber ("your move") for as long as the model kept working.

---

## PreToolUse hooks

These fire before a tool call runs. They can emit `{"permissionDecision": "deny", ...}` to block the call outright. All three sentinels flash the terminal amber when they block.

### Blind-Compliance Sentinel

**File:** `blind-compliance-sentinel.py` | **Model:** Haiku (most paths) / Sonnet (guardrail paths)

Authorization check on every `Write`, `Edit`, and `NotebookEdit`. The problem it solves: an AI assistant that reads "that approach sounds right" as license to start writing files, without an explicit go-signal from the user.

**Whitelist fast-path (no model call):** The configured `session_notes_dir`, the configured `automation_repo_dir`, auto-memory files, and `/tmp` scratch pass instantly. These are places where the compliance check habit doesn't apply.

**Subagent skip:** Subagent (sidechain) writes skip the gate entirely. A subagent transcript never contains a real user turn — only the orchestrator's task assignment — so an authorization judgment can't function there. The real gate is on the main thread, where the user authorized the fan-out.

**Authorization check (everything else):** Haiku reads the user's most recent genuine user turn (the "anchor") plus recent context and decides whether the write is authorized. The anchor is always the most recent user turn, however far back it appears — this means a long autonomous "run it start to finish" session stays authorized even when recent context is wall-to-wall assistant turns. The moment the user replies, that reply becomes the new anchor.

**Guardrail paths** (`settings.json`, `settings.local.json`, `~/.claude/hooks/**`, any `CLAUDE.md`) use Sonnet instead of Haiku and fail closed on any judge failure (timeout, unavailability, unrecognized verdict → deny). For all other non-whitelisted paths, judgment failure fails open (allow + loud audit log) — a missed gate on a code file is git-reversible, and blanket fail-closed would block legitimate authorized writes every time Haiku is unavailable.

Every judged decision (allow or deny), plus the judge's reasoning and model ID, is logged to the audit log. The whitelist fast-path allows are the one exception — no judge runs, and they are not logged.

### Bash Sentinel

**File:** `bash-sentinel.py` | **Model:** Sonnet

Companion to the blind-compliance sentinel, covering the same guardrail surface via Bash. Watches `Bash` tool calls for commands that plausibly write to any `CLAUDE.md`, `.claude` settings files, or anything under `.claude/hooks/`.

Detection is spelling-robust: catches `~`, `$HOME`, absolute, and relative spellings via substring matching on the command string. Write signals are conservatively defined — over-matching is safe (a false positive on "write" just runs the judge, which clears reads); under-matching is not. Pure reads of guardrail files (`cat`, `grep`, `head`, `diff`, etc.) always pass with no judge call.

Fails closed on any judge failure: timeout, missing prompt, unrecognized verdict → deny.

This is **not** the same logic as the blind-compliance sentinel's guardrail path, despite the similar framing. On a **missing prompt file** the two invert: this sentinel denies; blind-compliance returns *allow* unconditionally, before it ever reaches its guardrail tiering — so a guardrail write sails through. They agree on timeout and bad-verdict, and diverge exactly there.

**Evidence window:** this sentinel authorizes from the last 6 **prose turns**, non-anchored, where blind-compliance uses the durable anchored context. The asymmetry is deliberate: blind-compliance gates *every* write, where a last-N window starves long autonomous runs constantly; this one gates only rare, high-stakes guardrail Bash writes, where demanding a **recent** go-signal is the right posture. The narrow window is a feature — the source carries the same warning and the reasoning.

### Session-Note Append-Only Sentinel

**File:** `session-note-append-only.py` | **Model:** None (pure Python)

Enforces append-only discipline on session notes. Session notes are an audit trail — you can add to them, but you can't revise history.

**Blocks:** Edit/MultiEdit that rewrites or removes existing body content. Write that would overwrite an existing note.

**Allows:** Additive Edits where `old_string` is preserved verbatim inside `new_string` (covers both append-after-anchor and insert-before-anchor patterns). Edits that fill a bare template placeholder (an `old_string` that is nothing but a `<…>` token) — completing the template, not rewriting history. YAML frontmatter field updates. Write that creates a new note (path doesn't exist yet).

Fail-open on any error — append-only is a hygiene rule, not a security guardrail, so a bug in the sentinel must never block a legitimate write. No-ops if `session_notes_dir` is not configured.

---

## PostToolUse hooks

### Session-Note Registrar

**File:** `session-note-registrar.py` | **Model:** None

Fires after any `Write`, `Edit`, or `NotebookEdit` whose target file is a session note under `session_notes_dir`. Records the note's absolute path to `~/.claude/session-state/<session-id>.json` so the escalation auditor, the model-change rebaseline hook, and the discipline auditor can find the active note by session ID — no path guessing, no scanning, no races across concurrent sessions.

The most recently written session note wins (overwrites prior value). Fail-open — never blocks a tool call. No-ops if `session_notes_dir` is not configured.

---

## SessionEnd hooks

### Session-End Marker

**File:** `session-end-marker.py` | **Model:** None

Appends a `*Paused YYYY-MM-DD HH:MM (`reason`).*` marker to every session note touched during the current session (as recorded in the transcript JSONL **and** still present on disk — a rejected or errored write is not marked). When multiple notes were touched in the same session, each marker cross-links the sibling notes as Obsidian wikilinks.

Plan and Build notes are intentionally excluded — only Session notes get the pause marker. No-ops if `session_notes_dir` is not configured or if no session notes were touched. Supports `--dry-run` to preview what would be appended without writing.

---

## Skills

### /handoff

Invoked with `/handoff` at the end of a work session. Does two things: appends a current-state entry to the active session note (append-only, timestamped), then writes a fresh standalone handoff document capturing the session's current state — not a chronological log, but a synthesized snapshot:

- **Frontier** — what's done, what's in-flight, and the single immediate next action
- **In-force invariants** — binding constraints and decisions still active
- **Open threads** — unresolved questions, gotchas, deferred items
- **Canonical contract** — exact labels, specs, or values that downstream work must match (omitted if not applicable)

The handoff document is written to `session_notes_dir` with a timestamped filename and YAML frontmatter. At the end, `/handoff` prints the file path and a paste-ready first prompt for the next session so resuming is a single copy-paste.

### /pickup

Invoked with `/pickup` to resume from a prior session. Lists handoff documents for the current repo (newest first, each with a one-line synopsis of the next action), lets you choose one by number or name, then reads it and resumes from that state. Never auto-picks — always confirms before loading. The loaded handoff is treated as live working state: Frontier, invariants, open threads, and the canonical contract all become active context.

Both skills read `session_notes_dir` from `audit-config.toml`. If not configured, they ask where your session notes live before proceeding.

---

## Terminal color feedback

**Files:** `iterm-session-color.sh`, `iterm-stop-color.py`

Sets the terminal background color to signal Claude Code session state — **one OSC-based code path for macOS local, Linux, and over SSH. No AppleScript, no OS-specific branch.**

The script writes `OSC 11` (set background) / `OSC 111` (reset to profile default) escapes straight to the session's pty **device path**. A hook subprocess has no controlling terminal, so writing an escape to its own stdout or `/dev/tty` does nothing — but writing to the pty the interactive `claude` is attached to reaches the terminal emulator, which honors it. The pty is found by walking to the `claude` ancestor and reading its controlling tty via `ps` (macOS local, e.g. `/dev/ttys003`); over SSH it is `$SSH_TTY` (the remote pts, e.g. `/dev/pts/0`), whose bytes travel back through sshd to the local emulator. Precedence is `CC_COLOR_TTY` (explicit override, handy for testing) → `$SSH_TTY` → the derived local tty.

Works in any terminal that honors `OSC 11`: iTerm2, Kitty, WezTerm, Alacritty, Ghostty, GNOME Terminal (VTE), Konsole, xterm, and more. Apple Terminal.app does **not** support `OSC 11` set. Over SSH it is the **local** emulator that must support it, not the remote host.

Two guards keep the color honest: a `CLAUDE_AUDIT_NESTED=1` guard makes nested `claude -p` judge subprocesses no-op (a judge's own lifecycle hooks can't leak color onto the real pane), and a pane-ownership walk bails if the owning `claude` is a child/subagent session (it inherits the same pty and would otherwise clobber the owner's color).

| State | Color | Trigger |
|---|---|---|
| `engaged` | Navy `#06122e` | UserPromptSubmit; PostToolUse on AskUserQuestion; Notification `auth_success`; Stop: not waiting **and** background work still pending |
| `working` | Navy `#06122e` | PostToolUse on `*` — the heartbeat: a **main-thread** tool ran. Skips when already navy, when `parked`, and when the payload carries `agent_id` (a subagent's tool call) |
| `amber` | Amber `#5a3d00` | Stop: waiting (Sonnet judge / `?` fast-path); PreToolUse: auditor block; Notification: `permission_prompt` |
| `parked` | Gray `#444444` | Manual `cc-park` command |
| `reset` | Profile background | SessionEnd; Stop: not waiting **and** no background work pending (the turn is over) |

A 300ms debounce prevents flashing when multiple events fire for the same pane in quick succession. A small per-pane state file (`/tmp/cc-colorstate-<tty>`) records the last color actually painted; the `working` heartbeat reads it to no-op fast on an already-navy pane and to leave `amber`/`parked` alone.

`iterm-stop-color.py` owns all three Stop transitions, so every turn boundary asserts a color instead of inheriting whatever a mid-turn painter left behind. Settling a finished turn to the profile background happens **at Stop**, the one moment done-ness is known for certain.

### Why `idle_prompt` is not used

Settling used to be driven by the `idle_prompt` Notification, on the theory that a not-waiting Stop should paint navy and let `idle_prompt` settle it ~60s later. It does not work, and it fails **silently in both directions**, so it strands panes on navy — the expensive error, since navy is read as "leave it alone, it's working":

- **It may never fire.** Measured: a pane whose turn ended at 21:51:57 sat navy for 11+ minutes — focused for the first 4, unfocused for the next 7 — and was never settled. (A focus-suppression theory was raised and falsified by exactly that unfocused stretch.)
- **When it does fire, the payload may omit `notification_type`** ([anthropics/claude-code#11964](https://github.com/anthropics/claude-code/issues/11964)), which the `blocked` router drops on the floor. Reproduced directly against the live script: no paint, no state change, no error, zero bytes written.

The deeper problem was never the notification, though. Painting navy for everything that wasn't waiting **conflated two different states** — *the turn is over* and *a background task is still running* — throwing away done-ness at the one moment it was known and forcing it to be reconstructed later from an event the harness doesn't own. Everything built on top of that (a `/tmp/cc-bgpending-<session_id>` marker to re-suppress the settle for background subagents, and very nearly a polling daemon) was scaffolding around the hole. Deciding all three cases at Stop deletes the hole and the scaffolding with it; the marker and the idle-settle guard are gone.

The one accepted tradeoff: if a Stop-auditor blocks and forces a continuation, the pane can briefly show calm while working, until the `working` heartbeat repaints navy on the continuation's first tool call. It requires a block (the exception, not the rule), self-corrects within one tool call, and errs in the cheap direction — a pane wrongly saying "done" invites a look, where a pane wrongly saying "working" is left alone.

But `Stop` reconciles **at** a turn boundary, which still leaves a stale amber standing **for the duration** of a long auditor-forced continuation (measured: 9 minutes). Nothing else fires in that window — a queued mid-turn user message does not fire `UserPromptSubmit`, and having the blocking auditor paint navy itself loses a race (it blocks ~5s in while the `Stop` judge is still running, so its navy lands *before* the amber). The only event available during a continuation is a tool call, so `PostToolUse(*)` is the heartbeat: a tool ran ⇒ the model is alive ⇒ the pane must not claim "your move". Its guards run cheapest-first — already navy ⇒ exit before the 300ms debounce even starts (the 99% path); `parked` ⇒ a manual hold outlives a heartbeat; **`agent_id` present ⇒ a subagent's tool call, skip**, so a real question's amber survives while background subagents keep working. That last discriminator is measured, not assumed: a main-thread `Read` carries no `agent_id`, a subagent's `Read` carries `agent_id` + `agent_type`, and `session_id`/`transcript_path` are **identical** for both — which is why nothing else can tell them apart. `iterm-session-color.sh` handles everything else and is called directly by other hooks when they block, or by event entries in `settings.json` (UserPromptSubmit, Notification, PostToolUse, SessionEnd).

**`cc-park`** — shell command that fires the `parked` state manually, marking a session as held open for follow-ups but not actively in use. Typing anything in the session fires UserPromptSubmit → navy, self-clearing the parked state. Drop it in `~/bin/` and make it executable.

---

## Drift detector

**Files:** `drift-detector/drift-detector.py`, `drift-detector/manifest.template.json`, `drift-detector/claude-auditor-drift.plist`

Keeps your source-controlled hook copies in sync with the live files in `~/.claude/hooks/`. Without it, an in-place edit to a hook gets lost the next time you set up a new machine or restore from the repo.

**Direction is `live → source` only.** The live file is treated as truth; the source copy is the recovery snapshot. Syncing in the reverse direction (hydrating a new machine from source) is a future `--hydrate` mode.

**But "live is truth" only holds when live is the side that *changed*** — and until 2026-07-16 nothing tested that, so an edit made in the repo and not yet deployed was overwritten by the older live copy, silently, then logged as a successful sync and DM'd as if it had helped. (The single guard that existed covered live having *vanished*, not live merely being *stale*.) Two guards now run before any copy:

| Guard | Refuses when | Why |
|---|---|---|
| Uncommitted source | `git status --porcelain` on the source file is non-empty | Overwriting destroys work git cannot give back. Hard guard: if git can't answer at all, it refuses anyway. |
| Source ahead of live | source `mtime` > live `mtime` | Committed, so recoverable — but still a silent revert of real work, reported as a sync. |

A source file that doesn't exist yet is pure creation and destroys nothing, so it syncs normally. Refusals are `CONFLICT`s: nothing is written, the pair is logged, and the DM carries a `⛔` line. `drifted` and `synced` are counted separately, so the DM can no longer claim to have synced a pair it refused. The fix is a human one — deploy `source → live`, or discard the source edit.

**Three checks on every run:**

1. **Drift** — diffs each live/source pair declared in the manifest. Any pair that differs gets synced (`source ← live`) **once the sync guard above allows it**, and a one-line entry is added to the `## Drift log` section at the bottom of this file (newest entries first). A guard refusal writes nothing and is reported as a `CONFLICT`.
2. **Coverage audit** — scans `~/.claude/settings.json` for wired hook commands that are absent from the manifest. Flags them in the log (and Slack DM if configured) so nothing goes untracked.
3. **Docs staleness** — if `main_readme_path` is configured, flags any hook source whose **content has changed** since the README was last *confirmed accurate* for it (or was never confirmed at all). Clearing a flag takes an explicit assertion, never an edit:

   ```bash
   # after actually reading the README against the code:
   drift-detector.py --verify-docs iterm-stop-color.py _audit_common.py
   drift-detector.py --verify-docs --all      # every hook source; names each in the log
   ```

   The record lives in `<source_root>/drift-detector/docs-verified.json` (git-tracked on purpose — "who verified what, against which bytes" belongs in history, not a cache) and is written **only** by `--verify-docs`; scans only read it. This replaced an mtime comparison that was wrong in both directions and silent about both: *any* edit to the README cleared *every* outstanding flag whether or not the doc had been updated for those files, and a cosmetic code edit landing after a doc edit raised a false flag curable only by touching the README — the same silencing motion, as routine hygiene. An mtime can't express "someone checked this"; a recorded hash can, and only by saying so.

**Configuration** (in `~/.claude/hooks/audit-config.toml`):

```toml
source_root = "~/projects/claude-code-auditors"            # required: root for relative manifest source paths
drift_manifest_path = "~/.claude/drift-manifest.json"      # default shown; override if needed
main_readme_path = "~/projects/claude-code-auditors/README.md"  # optional: enables docs staleness check
docs_verified_path = "~/projects/claude-code-auditors/drift-detector/docs-verified.json"  # default shown (needs source_root)
slack_bot_token_path = "~/.config/slack-bot-token"         # optional: Slack DM on drift
slack_recipient_id = "UXXXXXXXXXX"                         # optional: your Slack user ID
```

**Usage:**

```sh
drift-detector.py           # scan, sync, log, and Slack DM if anything drifted
drift-detector.py --check   # dry-run: report drift without syncing or sending a DM
```

Logs to `~/Library/Logs/drift-detector.log` on macOS, or `~/.claude/logs/drift-detector.log` elsewhere. Each run records what drifted (with a unified diff), what was synced, and any untracked wired hooks.

See the **Step 4** install prompt above to copy the script, populate the manifest, and set up the daily launchd job.

---

## Hook reference

| File | Event | Model | What it does |
|---|---|---|---|
| `sycophancy-auditor.py` | Stop | Sonnet | Flags hollow agreement, capitulation, dodged answers |
| `escalation-auditor.py` | Stop | Sonnet | Suggests model-tier changes bidirectionally |
| `session-note-discipline-auditor.py` | Stop | Sonnet | Enforces session documentation discipline |
| `model-change-rebaseline.py` | Stop | None | Detects model switches; forces a rebaseline |
| `iterm-stop-color.py` | Stop | Sonnet (`?` fast-path) | Amber when Claude is waiting; navy when background work is still pending; otherwise settles the pane — the turn is over |
| `blind-compliance-sentinel.py` | PreToolUse Edit/Write | Haiku/Sonnet | Authorization check on every write |
| `bash-sentinel.py` | PreToolUse Bash | Sonnet | Guards guardrail files via Bash |
| `session-note-append-only.py` | PreToolUse Edit/Write | None | Blocks rewrites of session note history |
| `session-note-registrar.py` | PostToolUse Edit/Write | None | Registers the active session note by session ID |
| `session-end-marker.py` | SessionEnd | None | Stamps session notes with a pause timestamp |
| `iterm-session-color.sh` | Various | None | Sets terminal background via OSC-to-pty (all platforms, no AppleScript); called by hooks + wired events |
| `cc-park` | (manual) | None | Fires the gray "parked" state for held sessions |

---

## File map

```
~/.claude/hooks/
├── _audit_common.py                   # shared library (not executable)
├── sycophancy-auditor.py
├── escalation-auditor.py
├── session-note-discipline-auditor.py
├── model-change-rebaseline.py
├── iterm-stop-color.py
├── blind-compliance-sentinel.py
├── bash-sentinel.py
├── session-note-append-only.py
├── session-note-registrar.py
├── session-end-marker.py
├── iterm-session-color.sh
├── audit-config.toml                  # auto-created; configure paths here
└── prompts/
    ├── sycophancy-auditor.md
    ├── escalation-auditor.md
    ├── session-note-discipline-auditor.md
    ├── blind-compliance-sentinel.md
    └── bash-sentinel.md

~/bin/                                 # must be on your PATH
├── cc-park                            # manual parked-state command
└── drift-detector.py                  # optional: daily drift sync (launchd)

~/.claude/session-state/
├── <session-id>.json                  # active session note path (registrar)
├── <session-id>-model.json            # prior model (rebaseline)
├── <session-id>-escalation.json       # last-surfaced escalation direction (dedup)
└── <session-id>-notecheck.json        # no-note nudge fired flag (discipline auditor)

~/.claude/skills/
├── handoff/SKILL.md                   # /handoff — session close-out
└── pickup/SKILL.md                    # /pickup — resume from handoff
```

## Drift log

Populated automatically by the drift detector when it syncs a file. Each entry records the date, which file drifted, and how many lines changed.
