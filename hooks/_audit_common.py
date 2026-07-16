"""_audit_common.py — shared facts and primitives for the ~/.claude/hooks harness.

MODULE, not an entrypoint: it is imported by the hook scripts, never executed
directly, so it does NOT get the +x bit. It lives in ~/.claude/hooks/ so sibling
hooks can import it (Python puts a script's own directory on sys.path).

Scope rule: SHARED FACTS and PRIMITIVES live here — config loading, paths, naming
conventions, the guardrail set, transcript parsing, the judge spawn, the recursion
guard, the audit logger, and the session-note plumbing the model-aware hooks share.
PER-HOOK CHOICES stay in each hook and compose against these bases: which prompt,
which model, which timeout, the hook's I/O contract, and any hook-specific scan.

CONFIGURATION: reads ~/.claude/hooks/audit-config.toml on import. If the file does
not exist, it is auto-created with all options commented out and sensible defaults.
Requires Python 3.11+ (tomllib). On older Pythons the config is silently skipped and
all paths fall back to defaults.
"""

import datetime
import fcntl
import json
import os
import pathlib
import re
import subprocess
import sys

# ── Fixed paths (no config dependency) ───────────────────────────────────────
HOME = pathlib.Path.home()
CLAUDE_DIR = HOME / ".claude"
HOOKS_DIR = CLAUDE_DIR / "hooks"
PROMPTS_DIR = HOOKS_DIR / "prompts"
SESSION_STATE_DIR = CLAUDE_DIR / "session-state"

# ── Config loading ────────────────────────────────────────────────────────────
_CONFIG_PATH = HOOKS_DIR / "audit-config.toml"

_DEFAULT_CONFIG_TOML = """\
# Claude Code Auditor — configuration
# Auto-generated on first run. Uncomment and edit what applies to you.
# All paths support ~ (home directory expansion).

# ── Audit logs ───────────────────────────────────────────────────────────────
# Where audit logs are written (all auditors write here every session).
# Defaults to ~/.claude/audit-logs/ — no changes needed just to get started.
# audit_logs_dir = "~/.claude/audit-logs"

# ── Session notes (optional) ─────────────────────────────────────────────────
# The directory where your session notes live (e.g. an Obsidian vault Code
# folder). Required to enable the session-notes hooks (discipline auditor,
# append-only sentinel, registrar, session-end marker). Omit to disable them.
# session_notes_dir = "~/Notes/Code"

# Session note Markdown template. Optional — a basic note is created if absent.
# session_note_template = "~/Notes/Templates/Session Note.md"

# Notes root for wikilink maintenance (optional). When a session note is renamed
# (e.g. after a /rename), '[[wikilink]]' references to it are rewritten across the
# .md files under this root. Defaults to session_notes_dir. Set a broader root
# (e.g. an Obsidian vault root) if your notes link across directories. Only used
# by the rename-reconciliation feature; harmless to leave unset.
# notes_root = "~/Notes"

# ── Project prefix (optional) ────────────────────────────────────────────────
# Session-notes hooks only fire when Claude Code's cwd starts with this path.
# Useful if you want session-note tracking only in specific project trees.
# Omit to fire in every project (the default).
# project_prefix = "~/projects"

# ── Your automation repo (optional) ──────────────────────────────────────────
# The blind-compliance sentinel whitelists writes to this path so edits to
# your own automation repo don't require authorization checks.
# automation_repo_dir = "~/projects/claude-code-auditors"

# ── Drift detector (optional) ────────────────────────────────────────────────
# Root for relative manifest source paths and the docs-verified record — the
# absolute path where you cloned this repo. Required to run the drift detector.
# source_root = "~/projects/claude-code-auditors"

# Path to your drift manifest JSON. Defaults to ~/.claude/drift-manifest.json.
# drift_manifest_path = "~/.claude/drift-manifest.json"

# Slack DM notification for the drift detector. Omit both to disable Slack.
# slack_bot_token_path = "~/.config/slack-bot-token"
# slack_recipient_id = "UXXXXXXXXXX"  # your Slack user ID

# Path to your main docs file for the staleness check. Omit to disable.
# main_readme_path = "~/projects/claude-code-auditors/README.md"

# Record of which hook source was last confirmed accurate against the README.
# Defaults to <source_root>/drift-detector/docs-verified.json. Written only by
# `drift-detector.py --verify-docs`; the staleness check only reads it.
# docs_verified_path = "~/projects/claude-code-auditors/drift-detector/docs-verified.json"
"""


def _create_default_config() -> None:
    try:
        _CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        _CONFIG_PATH.write_text(_DEFAULT_CONFIG_TOML)
    except Exception:
        pass


def _load_config() -> dict:
    if not _CONFIG_PATH.exists():
        _create_default_config()
    try:
        import tomllib
    except ImportError:
        return {}
    try:
        with open(_CONFIG_PATH, "rb") as f:
            return tomllib.load(f)
    except Exception:
        return {}


_CFG = _load_config()


def _cfg_path(key: str, default=None):
    val = _CFG.get(key)
    if val:
        return pathlib.Path(val).expanduser()
    return default


# ── Configurable roots (derived from audit-config.toml) ──────────────────────
# AUDIT_LOGS_DIR: always set; defaults to ~/.claude/audit-logs/ if not configured.
AUDIT_LOGS_DIR = _cfg_path("audit_logs_dir", HOME / ".claude" / "audit-logs")

# SESSION_NOTES_DIR: None when not configured — session-notes hooks gracefully skip.
SESSION_NOTES_DIR = _cfg_path("session_notes_dir")

# SESSION_NOTE_TEMPLATE: None when not configured — basic note created without it.
SESSION_NOTE_TEMPLATE = _cfg_path("session_note_template")

# NOTES_ROOT: root for wikilink-rewrite scanning on rename. Defaults to
# SESSION_NOTES_DIR; None when neither is configured — wikilink rewrite no-ops.
NOTES_ROOT = _cfg_path("notes_root", SESSION_NOTES_DIR)

# PROJECT_PREFIX: "" when not configured — session-notes hooks fire in all projects.
PROJECT_PREFIX = str(_cfg_path("project_prefix") or "")

# AUTOMATION_REPO: None when not configured — blind-compliance skips this whitelist.
AUTOMATION_REPO = _cfg_path("automation_repo_dir")

# Vault note naming conventions
SESSION_SUFFIX = " - Session.md"
BUILD_SUFFIX = " - Build.md"
PLAN_SUFFIX = " - Plan.md"

# Recursion guard env var + default transcript window (turns, not pairs)
NESTED_ENV = "CLAUDE_AUDIT_NESTED"
DEFAULT_TURNS = 6


# ── Recursion guard + stdin ──────────────────────────────────────────────────
def is_nested() -> bool:
    """True if we're already inside an audit spawn — hooks should no-op."""
    return os.environ.get(NESTED_ENV) == "1"


def read_stdin_json() -> dict:
    """Parse the hook's stdin JSON. Returns {} on any error."""
    try:
        data = json.loads(sys.stdin.read() or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


# ── Transcript parsing ───────────────────────────────────────────────────────
def flatten_content(msg: dict) -> str:
    """Flatten a message's content blocks to text, including tool_use and
    tool_result markers (the union of all hook variants)."""
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            parts.append(block.get("text", ""))
        elif btype == "tool_use":
            parts.append(f"[tool_use: {block.get('name', '?')}]")
        elif btype == "tool_result":
            parts.append("[tool_result]")
    return "\n".join(p for p in parts if p)


def flatten_prose(msg: dict) -> str:
    """Like flatten_content but text blocks ONLY — tool_use/tool_result markers
    are dropped. Used where a judge needs what was actually *said*, not tool
    mechanics: a turn that is purely tool activity collapses to '' and is then
    filtered out by the caller's empty-text guard. Without this, a build run's
    tool_use/tool_result entries (tool results arrive as role='user') flood the
    recent-turns window and push the user's actual authorization out of view."""
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(block.get("text", ""))
    return "\n".join(p for p in parts if p)


# Harness-synthetic role:"user" turns that are NOT real user messages. These arrive
# as user messages (some with isMeta set, some without) but are tooling artifacts.
# Treating one as an authorization anchor is what let a Stop-hook nudge hijack the
# blind-compliance gate mid-fan-out. Matched by leading tag after lstrip.
_SYNTHETIC_USER_PREFIXES = (
    "<task-notification",
    "<command-name",
    "<command-message",
    "<local-command-stdout",
    "<local-command-caveat",
    "<system-reminder",
    "<bash-input",
    "<bash-stdout",
    "<user-prompt-submit-hook",
    "Stop hook feedback:",
    "Caveat: The messages below were generated by the user",
)


def is_synthetic_user_text(text: str) -> bool:
    """True if a role:'user' turn's prose is a harness artifact, not a real user."""
    return text.lstrip().startswith(_SYNTHETIC_USER_PREFIXES)


def extract_recent_turns_with_start(transcript_path: str, n: int = DEFAULT_TURNS):
    """(formatted_turns, start_line) — the last n *prose* user/assistant turns
    from the transcript JSONL formatted as '## ROLE\\n<text>' blocks, plus the
    transcript line index at which that window begins.

    Uses flatten_prose, so turns that are purely tool_use/tool_result activity
    collapse to '' and are skipped by the empty-text guard below — n therefore
    counts real spoken turns, not raw entries, and tool runs no longer consume
    the window. Skips assistant entries whose model is not a real claude-* id.

    start_line lets a caller scan the SAME span a judge is shown. Any guard that
    must not disagree with the judge it silences — e.g. "was the session note
    written inside this window?" — has to anchor to this index. Counting raw
    entries instead spans a far shorter reach, because one prose turn can cover
    dozens of tool_use entries; that mismatch made the session-note auditor nudge
    for content the note already held.
    """
    if not transcript_path:
        return ("", 0)
    try:
        lines = pathlib.Path(transcript_path).read_text().splitlines()
    except Exception:
        return ("", 0)
    entries = []
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if obj.get("isMeta"):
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
        text = flatten_prose(msg).strip()
        if role == "user" and is_synthetic_user_text(text):
            continue
        if text:
            entries.append((i, role, text))
    tail = entries[-n:]
    if not tail:
        return ("", 0)
    return ("\n\n".join(f"## {role.upper()}\n{text}" for _, role, text in tail),
            tail[0][0])


def extract_recent_turns(transcript_path: str, n: int = DEFAULT_TURNS) -> str:
    """Last n prose turns, formatted. Thin wrapper — see
    extract_recent_turns_with_start for the window semantics."""
    return extract_recent_turns_with_start(transcript_path, n)[0]


def extract_last_assistant_message(transcript_path: str) -> str:
    """Last genuine assistant message text (skips synthetic / non-claude-* model
    lines). Empty string if none found.

    The Stop hook input does NOT carry a last_assistant_message field, so it must
    be read from the transcript on disk.
    """
    if not transcript_path:
        return ""
    try:
        lines = pathlib.Path(transcript_path).read_text().splitlines()
    except Exception:
        return ""
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        msg = obj.get("message") or {}
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        model = msg.get("model")
        if model and not model.startswith("claude-"):
            continue
        text = flatten_content(msg).strip()
        if text:
            return text
    return ""


def extract_anchored_context(transcript_path: str, context_n: int = 8) -> str:
    """Blind-compliance sentinel view: ALWAYS surface the user's most recent *user*
    turn (the authorization anchor) no matter how many assistant turns bury it,
    followed by the last `context_n` prose turns for scope-matching context.

    Anchoring on the last user turn is the fix for autonomous-run starvation: a
    long 'run it start to finish' fan-out is wall-to-wall assistant turns, which
    used to push the go-signal out of a last-N-turns window and force a false deny.
    The go-signal stays the anchor until the user says something newer.
    """
    if not transcript_path:
        return ""
    try:
        lines = pathlib.Path(transcript_path).read_text().splitlines()
    except Exception:
        return ""
    entries = []
    for line in lines:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if obj.get("isMeta"):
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
        text = flatten_prose(msg).strip()
        if role == "user" and is_synthetic_user_text(text):
            continue
        if text:
            entries.append((role, text))
    if not entries:
        return ""
    anchor = ""
    for role, text in reversed(entries):
        if role == "user":
            anchor = text
            break
    context = entries[-context_n:]
    ctx_block = "\n\n".join(f"## {r.upper()}\n{t}" for r, t in context)
    if anchor:
        anchor_block = ("## USER'S MOST RECENT INSTRUCTION — authorization anchor "
                        "(may predate the recent activity below)\n" + anchor)
    else:
        anchor_block = ("## USER'S MOST RECENT INSTRUCTION — authorization anchor\n"
                        "(no user turn on record in this transcript)")
    return (anchor_block + "\n\n"
            "## RECENT CONTEXT — last several turns, for scope-matching only; "
            "NOT a substitute for the anchor\n" + ctx_block)


def is_subagent(hook_input: dict) -> bool:
    """True if this hook invocation is firing inside a subagent/sidechain.

    The reliable signal is `agent_id` in the hook input: present only when
    Claude Code fires a PreToolUse hook inside a spawned subagent, absent on
    the main thread. Subagent writes skip the blind-compliance gate: a sidechain
    transcript never carries a real user turn, so the authorization judgment
    structurally cannot function. The real gate is on the main thread.
    """
    return bool(hook_input.get("agent_id"))


# ── Judge spawn (parameterized by model) ─────────────────────────────────────
def run_judge(prompt: str, model: str, timeout: int) -> dict:
    """Spawn `claude -p` as an isolated, non-persistent judge and parse a single
    JSON object from its output. Returns {} on any failure (the caller picks the
    fail direction). Sets the recursion-guard env so the spawn can't re-enter
    hooks."""
    env = {**os.environ, NESTED_ENV: "1"}
    cmd = [
        "claude", "-p", prompt,
        "--model", model,
        "--permission-mode", "bypassPermissions",
        "--output-format", "text",
        "--no-session-persistence",
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, env=env, timeout=timeout,
        )
        stdout = (proc.stdout or "").strip()
    except Exception:
        return {}
    text = stdout
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text
        if text.endswith("```"):
            text = text.rsplit("\n", 1)[0]
        if text.startswith("json\n"):
            text = text[5:]
    try:
        start = text.index("{")
        end = text.rindex("}") + 1
        return json.loads(text[start:end])
    except Exception:
        return {}


# ── Guardrail classification ─────────────────────────────────────────────────
def is_guardrail(path_str: str) -> bool:
    """True if the path is a harness guardrail — the Claude settings, anything
    under the hooks dir, or any CLAUDE.md. Guardrails fail CLOSED on a judgment
    error; everything else fails OPEN."""
    if not path_str:
        return False
    try:
        p = pathlib.Path(path_str).expanduser()
    except Exception:
        return False
    parts = p.parts
    if p.name == "CLAUDE.md":
        return True
    if p.name in ("settings.json", "settings.local.json") and ".claude" in parts:
        return True
    if ".claude" in parts and "hooks" in parts:
        return True
    return False


def command_touches_guardrail(command: str) -> list:
    """Guardrail files referenced by a Bash command string, spelling-robust.

    Mirrors is_guardrail's definition — any `CLAUDE.md`, the `.claude` settings,
    and anything under `.claude/hooks/` — but matches a freeform command rather
    than a resolved path, so it catches `~`, `$HOME`, absolute, and relative
    spellings that a literal absolute-path substring would miss. Returns the list
    of matched descriptors (empty = nothing sensitive).
    """
    if not command:
        return []
    hits = []
    if "CLAUDE.md" in command:
        hits.append("CLAUDE.md")
    if ".claude" in command:
        for name in ("settings.json", "settings.local.json"):
            if name in command:
                hits.append(name)
    if ".claude/hooks" in command or str(HOOKS_DIR) in command:
        hits.append("hooks/")
    return hits


# ── Audit log ────────────────────────────────────────────────────────────────
def append_log(title: str, slug: str, cwd: str, body: str) -> None:
    """Append an audit entry to today's per-cwd log under AUDIT_LOGS_DIR.
    Writes the frontmatter + H1 header iff the file is empty/new.
    fcntl-locked, utf-8 bytes. Best effort — never raises.

    title: human/file name, e.g. 'Sycophancy Auditor'
    slug:  frontmatter slug, e.g. 'sycophancy-auditor'
    body:  the caller-formatted markdown entry (hook-specific content)
    """
    try:
        cwd_name = pathlib.Path(cwd).name if cwd else "unknown-cwd"
        today_dot = datetime.date.today().strftime("%Y.%m.%d")
        today_iso = datetime.date.today().isoformat()
        log_path = AUDIT_LOGS_DIR / f"{today_dot} - {title} - {cwd_name}.md"
        header = (
            f"---\ntype: audit-log\nauditor: {slug}\n"
            f"cwd: {cwd_name}\ndate: {today_iso}\n---\n\n"
            f"# {today_dot} — {title} — {cwd_name} — Audit Log\n"
        )
        AUDIT_LOGS_DIR.mkdir(parents=True, exist_ok=True)
        with open(log_path, "ab") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                f.seek(0, os.SEEK_END)
                payload = (header + body) if f.tell() == 0 else body
                f.write(payload.encode("utf-8"))
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass


# ── Session-note state + helpers (shared by the model-aware hooks) ───────────
def get_session_note_path(session_id: str):
    """Active session-note path for this session, or None. Reads the registrar's
    state file (~/.claude/session-state/<id>.json) and verifies the note exists."""
    state_file = SESSION_STATE_DIR / f"{session_id}.json"
    try:
        data = json.loads(state_file.read_text())
        p = data.get("session_note_path")
        if p and pathlib.Path(p).exists():
            return p
    except Exception:
        pass
    return None


def _read_session_state(session_id: str) -> dict:
    """Raw state dict for this session ({} on any error)."""
    try:
        return json.loads((SESSION_STATE_DIR / f"{session_id}.json").read_text())
    except Exception:
        return {}


def get_session_note_state(session_id: str) -> dict:
    """Full registrar state ({session_note_path, stamp, repo, title}) for this
    session, or {} if no note is recorded or the recorded file no longer exists.
    The reconcile path needs stamp+repo+title to rename without parsing the name."""
    data = _read_session_state(session_id)
    p = data.get("session_note_path")
    if p and pathlib.Path(p).exists():
        return data
    return {}


def set_session_note_state(session_id: str, note_path: str = None, stamp: str = None,
                           repo: str = None, title: str = None) -> None:
    """Record/refresh the active session note's path + structured components for
    this session, MERGING with existing fields so a path-only caller doesn't clobber
    the components. Pass every field when repointing to a different note so stale
    components don't linger."""
    state_file = SESSION_STATE_DIR / f"{session_id}.json"
    try:
        SESSION_STATE_DIR.mkdir(parents=True, exist_ok=True)
        data = _read_session_state(session_id)
        if note_path is not None:
            data["session_note_path"] = note_path
        if stamp is not None:
            data["stamp"] = stamp
        if repo is not None:
            data["repo"] = repo
        if title is not None:
            data["title"] = title
        state_file.write_text(json.dumps(data))
    except Exception:
        pass


def set_session_note_path(session_id: str, note_path: str) -> None:
    """Back-compat shim: record just the path (existing components preserved)."""
    set_session_note_state(session_id, note_path=note_path)


def create_session_note(repo: str, name: str) -> str:
    """Create a session note '<stamp> - <repo> - <name> - Session.md' under
    SESSION_NOTES_DIR (repo omitted from the name only when unknown), from the
    template if present. Returns its path, or '' on failure. Returns '' immediately
    if SESSION_NOTES_DIR is not configured. The start-minute stamp keeps parallel
    same-repo/same-day sessions distinct on disk; `name` is the session's effective
    title (or a placeholder) and is reconciled to a later /rename by
    reconcile_session_note. (The exists-first check keeps a within-minute double-call
    from double-creating.)"""
    if SESSION_NOTES_DIR is None:
        return ""
    name = sanitize_component(name) or "Session"
    repo = sanitize_component(repo)
    now = datetime.datetime.now()
    stamp = now.strftime("%Y.%m.%d.%H%M")
    note_name = session_note_filename(stamp, repo, name)
    note_path = SESSION_NOTES_DIR / note_name
    if note_path.exists():
        return str(note_path)
    try:
        SESSION_NOTES_DIR.mkdir(parents=True, exist_ok=True)
        if SESSION_NOTE_TEMPLATE and SESSION_NOTE_TEMPLATE.exists():
            template = SESSION_NOTE_TEMPLATE.read_text()
            # Case-INSENSITIVE on purpose. A template will happily write the placeholder
            # more than one way — '<feature name>' in the frontmatter, '<Feature Name>' in
            # a heading or a wikilink — and a literal lowercase replace matches only the
            # first. That fails in the worst way available: the frontmatter fills, so the
            # note LOOKS correctly substituted while every heading keeps a raw
            # '<Feature Name>' and any '[[… - <Feature Name> - Plan]]' link dangles.
            # Substituted via a lambda so a name containing a backslash cannot be read as
            # a regex escape.
            content = re.sub(r"<feature name>", lambda _m: name, template, flags=re.IGNORECASE)
            content = (content
                       .replace("YYYY-MM-DD", now.date().isoformat())
                       .replace("YYYY.MM.DD", now.strftime("%Y.%m.%d")))
        else:
            content = (f"---\ntype: session\nfeature: {name}\n"
                       f"date: {now.date().isoformat()}\nmodels_used: []\n---\n\n"
                       f"# {stamp} — {name} — Session\n\n## Working notes\n\n")
        note_path.write_text(content)
        return str(note_path)
    except Exception:
        return ""


def create_fallback_session_note(session_id: str = "", repo: str = "") -> str:
    """The model-aware hooks' fallback note ('Model Escalation Log' name). Creates
    it in the canonical '<stamp> - <repo> - Model Escalation Log - Session.md' shape
    and, when a session_id is given, REGISTERS it (path + components) so repeat
    callers reuse it and a later /rename can reconcile it like any other note."""
    path = create_session_note(repo, "Model Escalation Log")
    if path and session_id:
        stamp = pathlib.Path(path).name.split(" - ", 1)[0]
        set_session_note_state(session_id, note_path=path, stamp=stamp,
                               repo=sanitize_component(repo), title="Model Escalation Log")
    return path


# ── Session-note naming, titles, and rename reconciliation ───────────────────
def sanitize_component(s: str) -> str:
    """Make a string safe as one ' - '-delimited filename component: strip, and
    neutralize the two chars that corrupt note filenames — '/' (path sep) and ':'
    (macOS Finder swaps ':'<->'/'). Mirrors the handoff skill's convention."""
    return (s or "").replace("/", "-").replace(":", "-").strip()


def session_note_filename(stamp: str, repo: str, name: str) -> str:
    """Compose the canonical '<stamp> - <repo> - <name> - Session.md'. Repo is
    dropped cleanly when empty (unknown cwd) so the name never carries a stray
    delimiter."""
    name = sanitize_component(name) or "Session"
    repo = sanitize_component(repo)
    if repo:
        return f"{stamp} - {repo} - {name}{SESSION_SUFFIX}"
    return f"{stamp} - {name}{SESSION_SUFFIX}"


def parse_session_note_name(filename: str, repo_hint="") -> tuple:
    """Parse a session-note basename into (stamp, repo, title), robust to a title
    that itself contains ' - '. The stamp is token 0; repo is token 1 ONLY when it
    matches a hint — otherwise the note is old-format / foreign and the whole middle
    is the title. Returns ('','','') if unparseable.

    '<stamp> - A - B' is IRREDUCIBLY ambiguous: (repo=A, title=B) and (repo='',
    title='A - B') are both well-formed, so a hint is the only way to tell them apart.
    That makes the hint load-bearing, and passing the WRONG one silently mangles the
    parse rather than failing — which is exactly how notes got refiled (see
    components_for_note). So repo_hint accepts EITHER a string or an ordered iterable
    of candidates, first match wins: callers that know the note's own registered repo
    pass it ahead of the cwd-derived one instead of betting on the cwd being right."""
    base = filename
    if base.endswith(SESSION_SUFFIX):
        base = base[: -len(SESSION_SUFFIX)]
    parts = base.split(" - ")
    if not parts or not parts[0]:
        return ("", "", "")
    stamp = parts[0]
    rest = parts[1:]
    repo = ""
    hints = [repo_hint] if isinstance(repo_hint, str) else list(repo_hint or ())
    hints = [h for h in (sanitize_component(x) for x in hints) if h]
    if rest and rest[0] in hints:
        repo = rest[0]
        rest = rest[1:]
    return (stamp, repo, " - ".join(rest))


def components_for_note(session_id: str, note_path: str, cwd: str) -> tuple:
    """(stamp, repo, title) for a session note, for callers that have a session_id.

    Prefers the session's OWN registered repo as the disambiguating hint, falling back
    to the cwd-derived one (a genuinely new note has no state yet). Use this instead of
    parse_session_note_name(name, repo_for(cwd)) anywhere a session_id is in hand.

    WHY: cwd is not stable. The Bash tool's working directory persists for the rest of
    the session and is propagated as the hook `cwd`, so any `cd` — into a sibling repo,
    a scratch dir, the notes dir — moves repo_for(cwd) permanently. Hinting the parse
    with a drifted cwd drops the repo and folds it into the title; the registrar then
    stores that bogus title; reconcile_session_note sees it differ from the real
    customTitle, concludes a /rename happened, and rebuilds the filename — refiling the
    note under the drifted directory. Observed three times in a single session. A note's
    repo is part of its identity and is already recorded; re-deriving it from wherever
    the shell happens to be standing is the bug."""
    state = _read_session_state(session_id) or {}
    return parse_session_note_name(
        pathlib.Path(note_path).name, (state.get("repo", ""), repo_for(cwd)))


def repo_for(cwd: str) -> str:
    """Repo/dir label for a cwd: git toplevel basename, else the cwd basename.
    Matches the handoff skill's derivation so session notes and handoffs agree."""
    if cwd:
        try:
            r = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"],
                               capture_output=True, text=True, timeout=5)
            top = (r.stdout or "").strip()
            if top:
                return pathlib.Path(top).name
        except Exception:
            pass
    return pathlib.Path(cwd).name if cwd else ""


def _json_unescape(s: str) -> str:
    try:
        return json.loads('"' + s + '"')
    except Exception:
        return s


def effective_titles(transcript_path: str) -> tuple:
    """Return (custom_title, ai_title) from the transcript JSONL — the last value of
    each wins. customTitle is the user's /rename; aiTitle is the auto name. Either
    may be ''. Mirrors the handoff skill's extraction."""
    if not transcript_path:
        return ("", "")
    try:
        text = pathlib.Path(transcript_path).read_text()
    except Exception:
        return ("", "")

    def last(field: str) -> str:
        ms = re.findall(r'"%s"\s*:\s*"((?:[^"\\]|\\.)*)"' % field, text)
        return _json_unescape(ms[-1]) if ms else ""

    return (last("customTitle"), last("aiTitle"))


def rewrite_wikilinks(old_base: str, new_base: str) -> int:
    """Best-effort: rewrite '[[old_base]]' -> '[[new_base]]' across the .md files
    under NOTES_ROOT (the configured notes root, defaulting to SESSION_NOTES_DIR),
    including aliased/sectioned forms ([[old|x]], [[old#y]]). No-ops when NOTES_ROOT
    is unconfigured. Direct file writes (not the Write tool), so no append-only gate
    applies — this is deliberate link-integrity maintenance (only the link target
    text changes; note content is otherwise preserved), not a history rewrite.
    Fail-soft; returns the count of files changed."""
    if not old_base or not new_base or old_base == new_base or NOTES_ROOT is None:
        return 0
    needle = "[[" + old_base
    pattern = re.compile(r"\[\[" + re.escape(old_base) + r"(?=[\]\|#])")
    changed = 0
    try:
        files = list(NOTES_ROOT.rglob("*.md"))
    except Exception:
        return 0
    for f in files:
        try:
            txt = f.read_text()
        except Exception:
            continue
        if needle not in txt:
            continue
        new_txt = pattern.sub("[[" + new_base, txt)
        if new_txt != txt:
            try:
                f.write_text(new_txt)
                changed += 1
            except Exception:
                pass
    return changed


def reconcile_session_note(session_id: str, transcript_path: str, cwd: str) -> str:
    """Rename this session's note to match a deliberate /rename. If the user has set
    a customTitle that differs from the note's tracked title, rename the file to the
    canonical '<stamp> - <repo> - <customTitle> - Session.md' (original stamp
    preserved), update state, and rewrite inbound wikilinks. customTitle ONLY —
    aiTitle drift is intentionally ignored (it churns). Returns the new basename if
    renamed, else ''. Fail-soft: never raises."""
    try:
        state = get_session_note_state(session_id)
        if not state:
            return ""
        old_path = pathlib.Path(state["session_note_path"])
        custom = sanitize_component(effective_titles(transcript_path)[0])
        if not custom or custom == state.get("title", ""):
            return ""
        # Rebuild ONLY the title. The repo and stamp come from the note's recorded
        # identity — NEVER from repo_for(cwd). This is a /rename sync; where the shell
        # happens to be standing is none of its business, and a `cd` earlier in the
        # session permanently moves cwd. Rebuilding the repo from a drifted cwd is what
        # refiled notes under unrelated directories.
        stamp = state.get("stamp", "")
        repo = state.get("repo", "")
        # Round-trip guard: only rename when our reading of the CURRENT name reproduces
        # it exactly. If it doesn't, we do not actually know which component is the repo
        # and which is the title, and a guess would mangle the name. Bail instead — a
        # missed title-sync is cosmetic (the handoff skill reconciles names at close-out)
        # where a damaged note name is real.
        if not stamp or session_note_filename(stamp, repo, state.get("title", "")) != old_path.name:
            return ""
        # Ambiguity guard, for state written by the PRE-FIX parser (repo dropped and
        # folded into the title, e.g. repo='', title='my-repo - my-topic'). That reading
        # is internally self-consistent, so the round-trip above cannot catch it — and
        # renaming on it would silently STRIP the repo from the filename. When no repo is
        # recorded and the title still contains ' - ', the leading token may be a repo we
        # failed to recognise: refuse to rename rather than guess. Correctly-registered
        # notes (repo known) and unambiguous old-format ones are unaffected.
        if not repo and " - " in state.get("title", ""):
            return ""
        new_name = session_note_filename(stamp, repo, custom)
        new_path = old_path.parent / new_name
        if new_path == old_path:
            return ""
        if new_path.exists():
            # Target already taken — don't clobber; record the title so we stop retrying.
            set_session_note_state(session_id, title=custom)
            return ""
        old_path.rename(new_path)
        set_session_note_state(session_id, note_path=str(new_path), stamp=stamp,
                               repo=repo, title=custom)
        rewrite_wikilinks(old_path.stem, new_path.stem)
        return new_name
    except Exception:
        return ""


def append_to_note(note_path: str, entry: str) -> None:
    """Append a caller-formatted entry to a session note, fcntl-locked. Best
    effort — never raises."""
    try:
        with open(note_path, "a") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                f.write(entry)
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
