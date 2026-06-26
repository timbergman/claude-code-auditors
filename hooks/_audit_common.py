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
# Path to your drift manifest JSON. Defaults to ~/.claude/drift-manifest.json.
# drift_manifest_path = "~/.claude/drift-manifest.json"

# Slack DM notification for the drift detector. Omit both to disable Slack.
# slack_bot_token_path = "~/.config/slack-bot-token"
# slack_recipient_id = "UXXXXXXXXXX"  # your Slack user ID

# Path to your main docs file for the staleness check. Omit to disable.
# main_readme_path = "~/projects/claude-code-auditors/README.md"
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


def extract_recent_turns(transcript_path: str, n: int = DEFAULT_TURNS) -> str:
    """Last n *prose* user/assistant turns from the transcript JSONL, formatted
    as '## ROLE\\n<text>' blocks. Uses flatten_prose, so turns that are purely
    tool_use/tool_result activity collapse to '' and are skipped by the
    empty-text guard below — n therefore counts real spoken turns, not raw
    entries, and tool runs no longer consume the window. Skips assistant entries
    whose model is not a real claude-* id."""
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
    tail = entries[-n:]
    return "\n\n".join(f"## {role.upper()}\n{text}" for role, text in tail)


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


def set_session_note_path(session_id: str, note_path: str) -> None:
    """Record the active session-note path for this session (registrar side)."""
    state_file = SESSION_STATE_DIR / f"{session_id}.json"
    try:
        SESSION_STATE_DIR.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps({"session_note_path": note_path}))
    except Exception:
        pass


def create_session_note(topic: str) -> str:
    """Create a session note titled '{YYYY.MM.DD.HHmm} - {topic} - Session.md' under
    SESSION_NOTES_DIR, from the template if present. Returns its path, or '' on failure.
    Returns '' immediately if SESSION_NOTES_DIR is not configured."""
    if SESSION_NOTES_DIR is None:
        return ""
    topic = (topic or "Session").strip() or "Session"
    now = datetime.datetime.now()
    stamp = now.strftime("%Y.%m.%d.%H%M")
    note_name = f"{stamp} - {topic} - Session.md"
    note_path = SESSION_NOTES_DIR / note_name
    if note_path.exists():
        return str(note_path)
    try:
        SESSION_NOTES_DIR.mkdir(parents=True, exist_ok=True)
        if SESSION_NOTE_TEMPLATE and SESSION_NOTE_TEMPLATE.exists():
            template = SESSION_NOTE_TEMPLATE.read_text()
            content = (template
                       .replace("<feature name>", topic)
                       .replace("YYYY-MM-DD", now.date().isoformat())
                       .replace("YYYY.MM.DD", now.strftime("%Y.%m.%d")))
        else:
            content = (f"---\ntype: session\nfeature: {topic}\n"
                       f"date: {now.date().isoformat()}\nmodels_used: []\n---\n\n"
                       f"# {stamp} — {topic} — Session\n\n## Working notes\n\n")
        note_path.write_text(content)
        return str(note_path)
    except Exception:
        return ""


def create_fallback_session_note(session_id: str = "") -> str:
    """Fallback note ('Model Escalation Log' topic). Creates it and, when a
    session_id is given, REGISTERS it so repeat callers in the same session
    reuse it — idempotency without day-reuse."""
    path = create_session_note("Model Escalation Log")
    if path and session_id:
        set_session_note_path(session_id, path)
    return path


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
