#!/usr/bin/env python3
"""
Drift detector — scans live ↔ source-controlled file pairs declared in a
manifest, syncs the source copy when it differs from the live file, optionally
appends a one-line entry to each pair's README, and optionally DMs you via
Slack when anything drifted. Closes the disaster-recovery loop on source-control
discipline: out-of-band edits to live files (a hook tweaked in an editor, a
plist edited in place) get caught and the repo copy is brought back in sync.

Also runs a coverage audit (detection only): any hook wired in
~/.claude/settings.json that is NOT under management — absent from the manifest —
is flagged in the log and the Slack DM so it gets onboarded.

Direction is live → source only. The live file is treated as truth; the source
copy is the recovery snapshot. The reverse (hydrate source → live for new-machine
setup) is a future --hydrate mode.

CONFIGURATION: reads ~/.claude/hooks/audit-config.toml for optional settings:
  drift_manifest_path  — path to manifest JSON (default: ~/.claude/drift-manifest.json)
  main_readme_path     — docs staleness check target (default: disabled)
  slack_bot_token_path — Slack bot token file path (default: DM disabled)
  slack_recipient_id   — Slack user ID to DM (default: DM disabled)
  source_root          — root for resolving relative source paths in manifest

Usage:
    drift-detector.py            # scan + sync + log + Slack DM on drift
    drift-detector.py --check    # scan only; report drift, do not sync, no DM
"""
import argparse
import difflib
import json
import os
import shlex
import shutil
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

# ── Config ───────────────────────────────────────────────────────────────────
_CONFIG_PATH = Path.home() / ".claude" / "hooks" / "audit-config.toml"


def _load_config() -> dict:
    if not _CONFIG_PATH.exists():
        return {}
    try:
        import tomllib
        with open(_CONFIG_PATH, "rb") as f:
            return tomllib.load(f)
    except Exception:
        return {}


_CFG = _load_config()


def _cfg_path(key: str, default=None):
    val = _CFG.get(key)
    if val:
        return Path(val).expanduser()
    return default


MANIFEST_PATH = _cfg_path("drift_manifest_path", Path.home() / ".claude" / "drift-manifest.json")
SOURCE_ROOT = _cfg_path("source_root")
MAIN_README = _cfg_path("main_readme_path")
SLACK_BOT_TOKEN_PATH = _cfg_path("slack_bot_token_path")
SLACK_DM_USER_ID = _CFG.get("slack_recipient_id", "")

# Log location is OS-aware: macOS keeps user logs in ~/Library/Logs; on Linux
# (e.g. an SSH'd VM) there is no such dir, so co-locate with the rest of the
# harness under ~/.claude/logs.
if sys.platform == "darwin":
    LOG_PATH = Path.home() / "Library" / "Logs" / "drift-detector.log"
else:
    LOG_PATH = Path.home() / ".claude" / "logs" / "drift-detector.log"
LIVE_SETTINGS = Path.home() / ".claude" / "settings.json"
DRIFT_LOG_HEADING = "## Drift log"
HOOK_SOURCE_PREFIX = "hooks/"


def log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a") as f:
        f.write(f"{ts} {msg}\n")


def expand(path: str) -> Path:
    return Path(os.path.expanduser(path))


def resolve_source_path(path: str) -> Path:
    """Resolve a manifest source path. Absolute paths are used directly;
    relative paths resolve against SOURCE_ROOT (if configured) or cwd."""
    p = Path(os.path.expanduser(path))
    if p.is_absolute():
        return p
    if SOURCE_ROOT:
        return SOURCE_ROOT / p
    return Path.cwd() / p


def read_bytes_or_none(path: Path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as e:
        log(f"ERROR reading {path}: {e}")
        return None


def diff_summary(a: bytes, b: bytes, label_a: str, label_b: str):
    """Return (added_lines, removed_lines, unified_diff_str). a='before', b='after'."""
    try:
        a_lines = a.decode("utf-8", errors="replace").splitlines(keepends=True)
        b_lines = b.decode("utf-8", errors="replace").splitlines(keepends=True)
    except Exception as e:
        log(f"ERROR decoding for diff ({label_a} vs {label_b}): {e}")
        return (0, 0, "(diff unavailable)")
    diff = list(difflib.unified_diff(a_lines, b_lines, fromfile=label_a, tofile=label_b))
    added = sum(1 for line in diff if line.startswith("+") and not line.startswith("+++"))
    removed = sum(1 for line in diff if line.startswith("-") and not line.startswith("---"))
    return (added, removed, "".join(diff))


def append_drift_entry_to_readme(readme_path: Path, label: str, added: int, removed: int, ts: str) -> None:
    """Insert a new drift-log entry at the top of the ## Drift log section; create it if missing."""
    entry = f"- **{ts}** — drift in `{label}`: +{added}/-{removed} lines. Source synced from live."
    if not readme_path.exists():
        log(f"ERROR: README {readme_path} does not exist; cannot log drift entry")
        return
    content = readme_path.read_text()
    if DRIFT_LOG_HEADING in content:
        marker = DRIFT_LOG_HEADING + "\n"
        idx = content.index(marker) + len(marker)
        if content[idx:idx + 1] == "\n":
            idx += 1
        new_content = content[:idx] + "\n" + entry + "\n" + content[idx:]
    else:
        sep = "" if content.endswith("\n") else "\n"
        new_content = content + sep + "\n" + DRIFT_LOG_HEADING + "\n\n" + entry + "\n"
    readme_path.write_text(new_content)


def wired_hook_commands(settings_path: Path) -> list:
    """Hook command paths under ~/.claude/hooks/ referenced in settings.json's
    `hooks` block — the authoritative 'what is actually wired' set. Fail-open:
    any read/parse problem logs and returns [] so the audit never blocks a run."""
    try:
        data = json.loads(settings_path.read_text())
    except Exception as e:
        log(f"coverage audit: cannot read/parse {settings_path}: {e}")
        return []
    hooks_dir = expand("~/.claude/hooks")
    found = []
    seen = set()
    for event_entries in (data.get("hooks") or {}).values():
        if not isinstance(event_entries, list):
            continue
        for entry in event_entries:
            if not isinstance(entry, dict):
                continue
            for h in (entry.get("hooks") or []):
                if not isinstance(h, dict):
                    continue
                cmd = h.get("command", "")
                if not cmd:
                    continue
                # Take the executable path only — strip any arguments (e.g.
                # 'iterm-session-color.sh engaged') so the path matches its
                # manifest entry instead of false-flagging every arg variant as
                # an untracked wired hook. shlex also handles quoted/spaced paths
                # that .split() would mangle; a bad/empty command is skipped, not
                # crashed (the loop isn't inside the function's try).
                try:
                    argv = shlex.split(cmd)
                except ValueError:
                    argv = cmd.split()
                if not argv:
                    continue
                p = expand(argv[0])
                try:
                    p.relative_to(hooks_dir)
                except ValueError:
                    continue
                if p not in seen:
                    seen.add(p)
                    found.append(p)
    return found


def check_docs_staleness(pairs) -> list:
    """Compare MAIN_README mtime against hook source files in the manifest.
    Returns list of (label, source_path) pairs newer than MAIN_README.
    Disabled if main_readme_path is not configured."""
    if not MAIN_README or not MAIN_README.exists():
        return []
    try:
        doc_mtime = MAIN_README.stat().st_mtime
    except OSError:
        return []
    stale = []
    for pair in pairs:
        src = pair.get("source", "")
        if not src.startswith(HOOK_SOURCE_PREFIX):
            continue
        source_path = resolve_source_path(src)
        try:
            src_mtime = source_path.stat().st_mtime
        except OSError:
            continue
        if src_mtime > doc_mtime:
            stale.append((pair.get("label", src), source_path))
    return stale


def audit_coverage(pairs) -> list:
    """Wired hooks (settings.json) NOT under management in the manifest."""
    tracked = {expand(p["live"]) for p in pairs if p.get("live")}
    return [c for c in wired_hook_commands(LIVE_SETTINGS) if c not in tracked]


def send_slack_dm(text: str):
    """Post a DM. Returns (ok, detail). Disabled if not configured."""
    if not SLACK_BOT_TOKEN_PATH or not SLACK_DM_USER_ID:
        return False, "Slack not configured (slack_bot_token_path / slack_recipient_id)"
    if not SLACK_BOT_TOKEN_PATH.exists():
        return False, "bot token file absent"
    try:
        token = SLACK_BOT_TOKEN_PATH.read_text().strip()
    except Exception as e:
        return False, f"token read error: {e}"
    if not token.startswith("xoxb-"):
        return False, "token is not a bot token (expected xoxb-)"

    def call(method: str, payload: dict) -> dict:
        req = urllib.request.Request(
            "https://slack.com/api/" + method,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": "Bearer " + token,
                     "Content-type": "application/json; charset=utf-8"},
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r)

    try:
        res = call("chat.postMessage", {"channel": SLACK_DM_USER_ID, "text": text})
        if not res.get("ok") and res.get("error") in ("channel_not_found", "not_in_channel", "user_not_visible"):
            op = call("conversations.open", {"users": SLACK_DM_USER_ID})
            if op.get("ok"):
                res = call("chat.postMessage", {"channel": op["channel"]["id"], "text": text})
        return bool(res.get("ok")), (res.get("error") or "ok")
    except Exception as e:
        return False, f"exception: {e}"


def scan(check_only: bool) -> int:
    if not MANIFEST_PATH.exists():
        log(f"ERROR: manifest not found at {MANIFEST_PATH}")
        print(f"Manifest not found: {MANIFEST_PATH}", file=sys.stderr)
        print(f"Copy drift-detector/manifest.template.json to {MANIFEST_PATH} and fill it in.", file=sys.stderr)
        return 1
    try:
        manifest = json.loads(MANIFEST_PATH.read_text())
    except json.JSONDecodeError as e:
        log(f"ERROR: failed to parse manifest: {e}")
        return 1
    pairs = manifest.get("pairs", [])
    log(f"--- scan start ({'check-only' if check_only else 'sync'}); {len(pairs)} pairs ---")
    drift_count = 0
    drifted_labels = []
    for pair in pairs:
        label = pair.get("label", pair.get("live", "<unlabeled>"))
        live = expand(pair["live"])
        source = resolve_source_path(pair["source"])
        readme = resolve_source_path(pair["readme"]) if pair.get("readme") else None

        live_bytes = read_bytes_or_none(live)
        source_bytes = read_bytes_or_none(source)

        if live_bytes is None and source_bytes is None:
            log(f"missing both: {label} (live={live}, source={source}); skipping")
            continue
        if live_bytes == source_bytes:
            continue

        drift_count += 1
        drifted_labels.append(label)
        added, removed, full_diff = diff_summary(source_bytes or b"", live_bytes or b"", "source", "live")
        ts = datetime.now().strftime("%Y-%m-%d %H:%M")
        log(f"DRIFT: {label} (+{added}/-{removed} lines)")
        log(f"  live:   {live}")
        log(f"  source: {source}")
        if full_diff.strip():
            for line in full_diff.splitlines():
                log(f"    | {line}")

        if check_only:
            continue

        try:
            source.parent.mkdir(parents=True, exist_ok=True)
            if live_bytes is None:
                log(f"  WARNING: live file is gone; source NOT modified (manual review needed)")
                continue
            shutil.copy2(str(live), str(source))
            log(f"  synced source ← live")
        except OSError as e:
            log(f"  ERROR syncing {label}: {e}")
            continue

        if readme is not None:
            append_drift_entry_to_readme(readme, label, added, removed, ts)
            log(f"  logged drift entry in {readme}")

    untracked = audit_coverage(pairs)
    for p in untracked:
        log(f"UNTRACKED WIRED HOOK: {p} — wired in settings.json, not in manifest (needs onboarding)")

    stale_docs = check_docs_staleness(pairs)
    for label, path in stale_docs:
        log(f"DOCS STALE: README may need updating — {label} changed since it was last written")

    log(f"--- scan end; {drift_count} drifted pair(s) {'reported' if check_only else 'synced'}; "
        f"{len(untracked)} untracked wired hook(s); "
        f"{len(stale_docs)} hook file(s) newer than README ---")

    if check_only:
        if drift_count > 0:
            print(f"{drift_count} pair(s) drifted — run without --check to sync, or see {LOG_PATH}")
        if untracked:
            print(f"{len(untracked)} wired hook(s) untracked: "
                  f"{', '.join(p.name for p in untracked)} — onboard them (scripts/ + manifest + README)")
        if stale_docs:
            print(f"README may be stale — {len(stale_docs)} hook file(s) changed since last update: "
                  f"{', '.join(label for label, _ in stale_docs)}")
        return 0

    if drift_count > 0 or untracked or stale_docs:
        lines = []
        if drift_count > 0:
            lines.append(f"🔄 *Drift detector*: {drift_count} pair(s) drifted & synced "
                         f"[{', '.join(drifted_labels)}]")
        if untracked:
            lines.append(f"🆕 *New hook — needs onboarding*: {', '.join(p.name for p in untracked)} "
                         f"— wired in settings.json but not under management.")
        if stale_docs:
            stale_labels = ', '.join(label for label, _ in stale_docs)
            lines.append(f"📝 *README may be stale*: {stale_labels} changed since it was last updated.")
        lines.append(f"_Log: {LOG_PATH.name}_")
        ok, detail = send_slack_dm("\n".join(lines))
        log(f"  slack DM: {'sent' if ok else 'NOT sent — ' + detail}")

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Scan live ↔ source-controlled pairs and sync drift.")
    parser.add_argument("--check", action="store_true", help="dry-run: report drift without syncing (no DM)")
    args = parser.parse_args()
    try:
        return scan(check_only=args.check)
    except Exception as e:
        log(f"FATAL: unhandled exception: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
