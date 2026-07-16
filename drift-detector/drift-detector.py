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
    drift-detector.py --check               # scan only; report drift, do not sync, no DM
    drift-detector.py --verify-docs LABEL…  # record that the README is accurate for LABEL(s)
    drift-detector.py --verify-docs --all   # …for every hook source (names them in the log)
"""
import argparse
import difflib
import hashlib
import json
import os
import shlex
import shutil
import subprocess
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

# Per-file record of the content MAIN_README was last confirmed accurate against. Defaults
# inside the source tree on purpose: "who verified what, and against which bytes" belongs in
# the repo's history where it can be reviewed, not in a cache. Needs source_root (or an
# explicit docs_verified_path); without either, docs provenance is simply off.
DOCS_VERIFIED = _cfg_path(
    "docs_verified_path",
    (SOURCE_ROOT / "drift-detector" / "docs-verified.json") if SOURCE_ROOT else None,
)
DOCS_VERIFIED_COMMENT = (
    "Per-hook-source record of the content the main README was last confirmed accurate "
    "against. Keyed by manifest label; sha256 is of the SOURCE file at the moment of "
    "verification. how='verified' means a human/agent actually read the doc against that "
    "file; how='seeded' means the entry was carried over from the mtime-based check it "
    "replaced and has never been explicitly checked — seeded entries do not raise a flag, "
    "but they are reported as a count on every scan and convert to 'verified' the first "
    "time the file changes and someone confirms the doc. Written ONLY by "
    "`drift-detector.py --verify-docs`; never by a scan."
)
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


def source_uncommitted(source: Path):
    """True if the source file has uncommitted changes or is untracked. None if git cannot
    answer (not a repo, git missing, path gone) — the caller treats that as unsafe."""
    try:
        r = subprocess.run(
            ["git", "-C", str(source.parent), "status", "--porcelain", "--", str(source)],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:
        return None
    if r.returncode != 0:
        return None
    return bool(r.stdout.strip())


def refuse_sync(source: Path, live: Path) -> str:
    """Reason to REFUSE a source ← live sync, or '' to proceed.

    "Live is truth" is sound only when live is the side that CHANGED. Nothing tested that,
    so an edit made in the repo and not yet deployed was overwritten by the older live copy
    — silently, then reported as a successful sync and DM'd as if it had helped. The one
    guard that existed (live_bytes is None) protected the case where live had VANISHED, not
    the far more ordinary case where live was merely stale.

    Two guards, ordered by how much the mistake costs:
      1. Uncommitted source — overwriting it destroys work git cannot give back. Hard
         guard: if git cannot answer, refuse anyway.
      2. Source newer than live — committed, so recoverable, but still a silent revert of
         real work reported as a sync. mtime is a weak signal for provenance (see
         check_docs_staleness), but between two copies of the SAME file it is precisely the
         question being asked — which one was written last — and every way it can fail here
         lands on 'refuse', which is the safe side.
    A source that does not exist yet is pure creation and destroys nothing: allowed."""
    if not source.exists():
        return ""
    dirty = source_uncommitted(source)
    if dirty is None:
        return "cannot determine the source's git state"
    if dirty:
        return "source has uncommitted changes"
    try:
        if source.stat().st_mtime > live.stat().st_mtime:
            return "source is newer than live — an undeployed source edit, not drift"
    except OSError:
        return "cannot stat source/live"
    return ""


def file_sha256(path: Path):
    """Content hash of a source file, or None if unreadable."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def load_verified() -> dict:
    """The docs-verified record: {label: {sha256, at, how}}. Missing/corrupt reads as
    empty, which makes every hook source stale — fail loud, never silently 'current'."""
    if not DOCS_VERIFIED:
        return {}
    try:
        return json.loads(DOCS_VERIFIED.read_text()).get("entries", {})
    except (OSError, json.JSONDecodeError, AttributeError):
        return {}


def hook_source_pairs(pairs) -> list:
    """[(label, source_path)] for every hook source/prompt the README is expected to cover."""
    out = []
    for pair in pairs:
        src = pair.get("source", "")
        if src.startswith(HOOK_SOURCE_PREFIX):
            out.append((pair.get("label", src), resolve_source_path(src)))
    return out


def check_docs_staleness(pairs) -> list:
    """Which hook sources have changed since the README was last CONFIRMED accurate for them.

    Returns [(label, source_path, reason)]; reason is 'changed' or 'never verified'.
    Detection only — never edits anything. Disabled if main_readme_path is not configured.

    Compares each source's CONTENT HASH against the hash recorded in docs-verified.json,
    which is written only by an explicit --verify-docs. This replaces an mtime comparison
    (the README's mtime vs each source's) that was wrong in both directions and silent
    about it:
      - ANY edit to the README cleared EVERY outstanding flag, whether or not the doc had
        been updated for those files — so a real flag could be erased by an unrelated edit
        to a different section, and the gap only found later by hand.
      - A cosmetic code edit landing after a doc edit raised a flag on an accurate doc,
        whose only cure was to touch the README — i.e. the same silencing motion, now as
        routine hygiene. A check you clear by reflex is not a check.
    An mtime cannot express "someone checked this"; a recorded hash can, and it can only be
    written by saying so."""
    if not MAIN_README or not MAIN_README.exists():
        return []
    verified = load_verified()
    stale = []
    for label, source_path in hook_source_pairs(pairs):
        current = file_sha256(source_path)
        if current is None:
            continue
        record = verified.get(label)
        if record is None:
            stale.append((label, source_path, "never verified"))
        elif record.get("sha256") != current:
            stale.append((label, source_path, "changed"))
    return stale


def verify_docs(labels, all_labels: bool) -> int:
    """Record that the README is accurate for the named hook sources, at their current
    content. This is an ASSERTION, not a scan: run it only after actually reading the doc
    against the code. Names every label it records, so a blanket --all is visible in the
    log rather than a quiet reset."""
    # Run BY HAND, so it reports to the terminal as well as the log — log() is file-only
    # (right for the scheduled scan, useless for an interactive assertion).
    def say(msg: str, err: bool = False) -> None:
        log(msg)
        print(msg, file=sys.stderr if err else sys.stdout)

    if not DOCS_VERIFIED:
        say("ERROR: docs provenance needs source_root (or docs_verified_path) configured "
            "in audit-config.toml", err=True)
        return 1
    if not MANIFEST_PATH.exists():
        say(f"ERROR: manifest not found at {MANIFEST_PATH}", err=True)
        return 1
    try:
        pairs = json.loads(MANIFEST_PATH.read_text()).get("pairs", [])
    except json.JSONDecodeError as e:
        say(f"ERROR: failed to parse manifest: {e}", err=True)
        return 1

    known = dict(hook_source_pairs(pairs))
    if all_labels:
        targets = sorted(known)
    else:
        unknown = [l for l in labels if l not in known]
        if unknown:
            say(f"ERROR: not hook-source labels in the manifest: {', '.join(unknown)}", err=True)
            say(f"  known labels: {', '.join(sorted(known))}", err=True)
            return 1
        targets = list(labels)
    if not targets:
        say("ERROR: nothing to verify — pass one or more labels, or --all", err=True)
        return 1

    try:
        doc = json.loads(DOCS_VERIFIED.read_text())
    except (OSError, json.JSONDecodeError):
        doc = {}
    doc.setdefault("_comment", DOCS_VERIFIED_COMMENT)
    doc["doc"] = MAIN_README.name if MAIN_README else ""
    entries = doc.setdefault("entries", {})

    today = datetime.now().strftime("%Y-%m-%d")
    say(f"--- verify-docs; {len(targets)} label(s) — asserting the README is accurate for each ---")
    recorded = 0
    for label in targets:
        current = file_sha256(known[label])
        if current is None:
            say(f"  SKIP {label} — unreadable", err=True)
            continue
        prev = entries.get(label, {})
        entries[label] = {"sha256": current, "at": today, "how": "verified"}
        recorded += 1
        if prev.get("sha256") == current and prev.get("how") == "verified":
            note = "re-confirmed, unchanged"
        elif prev.get("how") == "seeded":
            note = "was seeded, now verified"
        elif not prev:
            note = "first verification"
        else:
            note = "content changed since last verification"
        say(f"  verified {label} ({note})")
    DOCS_VERIFIED.parent.mkdir(parents=True, exist_ok=True)
    DOCS_VERIFIED.write_text(json.dumps(doc, indent=2) + "\n")
    say(f"--- verify-docs end; {recorded} recorded in {DOCS_VERIFIED} ---")
    return 0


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
    synced_labels = []          # actually copied — NOT the same as drifted (see refuse_sync)
    conflicts = []              # (label, why) — drifted, but syncing would destroy source work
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

        if live_bytes is None:
            log(f"  WARNING: live file is gone; source NOT modified (manual review needed)")
            continue

        # Sync only when live is the side that changed — otherwise this reverts undeployed
        # source work and calls it a success. See refuse_sync().
        why = refuse_sync(source, live)
        if why:
            conflicts.append((label, why))
            log(f"  CONFLICT: {why}; source NOT modified — resolve by hand "
                f"(deploy source → live, or discard the source edit)")
            continue

        try:
            source.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(live), str(source))
            log(f"  synced source ← live")
            synced_labels.append(label)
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
    for label, _path, reason in stale_docs:
        log(f"DOCS STALE: README may need updating — {label} {reason} "
            f"(clear with: drift-detector.py --verify-docs {label})")

    # Seeded entries are not flagged (day-one noise), but are never silently counted as
    # verified either — the count is the standing reminder that they are unexamined.
    seeded = sorted(l for l, r in load_verified().items() if r.get("how") == "seeded")
    if seeded:
        log(f"DOCS UNVERIFIED (seeded, not flagged): {len(seeded)} — {', '.join(seeded)}")

    for label, why in conflicts:
        log(f"CONFLICT: {label} — {why}")

    log(f"--- scan end; {drift_count} drifted pair(s) "
        f"{'reported' if check_only else f'({len(synced_labels)} synced, {len(conflicts)} conflicted)'}; "
        f"{len(untracked)} untracked wired hook(s); "
        f"{len(stale_docs)} hook file(s) unverified against README; "
        f"{len(seeded)} seeded ---")

    if check_only:
        if drift_count > 0:
            print(f"{drift_count} pair(s) drifted — run without --check to sync, or see {LOG_PATH}")
        if untracked:
            print(f"{len(untracked)} wired hook(s) untracked: "
                  f"{', '.join(p.name for p in untracked)} — onboard them (scripts/ + manifest + README)")
        if stale_docs:
            print(f"README unverified against {len(stale_docs)} hook file(s): "
                  f"{', '.join(f'{l} ({r})' for l, _, r in stale_docs)} "
                  f"— review the doc, then: drift-detector.py --verify-docs <label>…")
        return 0

    if synced_labels or conflicts or untracked or stale_docs:
        lines = []
        if synced_labels:
            lines.append(f"🔄 *Drift detector*: {len(synced_labels)} pair(s) drifted & synced "
                         f"[{', '.join(synced_labels)}]")
        if conflicts:
            lines.append("⛔ *Drift NOT synced — source would be clobbered*: "
                         + "; ".join(f"{l} ({w})" for l, w in conflicts)
                         + " — deploy source → live, or discard the source edit.")
        if untracked:
            lines.append(f"🆕 *New hook — needs onboarding*: {', '.join(p.name for p in untracked)} "
                         f"— wired in settings.json but not under management.")
        if stale_docs:
            stale_labels = ', '.join(f"{label} ({reason})" for label, _, reason in stale_docs)
            lines.append(f"📝 *README unverified*: {stale_labels} — review the doc against "
                         f"the code, then `drift-detector.py --verify-docs <label>…` to record it.")
        lines.append(f"_Log: {LOG_PATH.name}_")
        ok, detail = send_slack_dm("\n".join(lines))
        log(f"  slack DM: {'sent' if ok else 'NOT sent — ' + detail}")

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Scan live ↔ source-controlled pairs and sync drift.")
    parser.add_argument("--check", action="store_true", help="dry-run: report drift without syncing (no DM)")
    parser.add_argument("--verify-docs", nargs="*", metavar="LABEL",
                        help="record that the README is accurate for these hook-source labels, "
                             "at their current content. An assertion — run it only after actually "
                             "reading the doc against the code. Scans never write this record.")
    parser.add_argument("--all", action="store_true",
                        help="with --verify-docs: every hook source (each one named in the log)")
    args = parser.parse_args()
    try:
        if args.verify_docs is not None:
            return verify_docs(args.verify_docs, args.all)
        return scan(check_only=args.check)
    except Exception as e:
        log(f"FATAL: unhandled exception: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
