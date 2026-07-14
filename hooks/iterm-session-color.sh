#!/bin/sh
# Tint the terminal background to signal Claude Code session state.
#
# PLATFORM-AGNOSTIC — one code path for macOS local, Linux, and over SSH. Colours
# are set with OSC escape sequences written to the session's pty DEVICE PATH, never
# via AppleScript. A hook subprocess has no controlling terminal, so writing an
# escape to its own stdout (or /dev/tty) does nothing — but writing to the pty the
# interactive `claude` is attached to reaches the terminal emulator, which honours
# the escape. Locally that pty is `claude`'s controlling tty (found via `ps`); over
# SSH it is $SSH_TTY (the remote pts), whose bytes travel back through sshd to the
# local emulator. Same mechanism either way; nothing macOS-specific is involved.
#
#   OSC 11 ; #RRGGBB BEL   -> set the default background colour
#   OSC 111 BEL            -> reset the background to the profile default
#
# State machine (arg = first positional):
#   engaged  navy  #06122e — UserPromptSubmit / PostToolUse(AskUserQuestion): working;
#                            also iterm-stop-color on a NOT-waiting stop (see below)
#   working  navy  #06122e — PostToolUse(*): a MAIN-THREAD tool just ran, so the session
#                            is demonstrably working -> clear a stale amber. Guarded and
#                            no-op-fast; see the heartbeat block below.
#   amber    amber #5a3d00 — iterm-stop-color: turn ended waiting on the user
#   authz    amber #5a3d00 — an auditor blocked a tool; explicit authZ needed
#   parked   gray  #444444 — cc-park: manually held for follow-up
#   blocked  amber/navy/   — Notification, routed by notification_type:
#            reset            permission_prompt->amber, auth_success->navy,
#                             idle_prompt->settle to reset (unless amber/parked or a
#                             background subagent is still running; see the guard below)
#   done|    profile bg    — SessionEnd / full stop: OSC 111 drops the override so the
#   reset                    pane reverts to its profile default (no hardcoded colour).
#
# WHY reset is NOT fired on Stop. A turn's first Stop is exactly when a Stop-auditor is
# most likely to block and force a continuation; firing reset there paints "done" onto a
# pane that immediately goes back to work, with no path back to navy (UserPromptSubmit
# doesn't fire on an auditor continuation). So settle-to-calm is driven by the idle_prompt
# Notification instead — it fires 60s after a turn GENUINELY ends with the user not
# responding, and never during a continuation (the session isn't idle then).
#
# WHY Stop DOES fire engaged. Same continuation, opposite direction: an amber painted
# earlier in a turn — by iterm-stop-color on a re-entrant stop, or by a sentinel's `authz`
# deny — had no path back to navy either, because only UserPromptSubmit repaints navy and
# it doesn't fire on a continuation. So a not-waiting stop now paints navy explicitly,
# making Stop total: every turn boundary asserts a colour rather than inheriting one. Navy
# is safe on Stop where reset was not — a finished turn simply settles via idle_prompt.
#
# WHY `working` EXISTS (the heartbeat). Stop reconciles AT a turn boundary — which leaves a
# stale amber standing FOR THE DURATION of a long auditor-forced continuation (measured: 9
# minutes on a pane whose amber was painted 1s before the auditor blocked). Nothing else
# fires in that window: a queued mid-turn user message does not fire UserPromptSubmit, and
# a blocking auditor cannot paint navy itself — it blocks ~5s in while iterm-stop-color's
# Haiku judge is still running, so its navy would land BEFORE the amber and lose. The only
# event available during a continuation is a tool call, so PostToolUse(*) is the heartbeat:
# a tool ran => the model is alive => the pane must not claim "your move". This is the
# state-derived reconciler the edge-driven design was missing, clocked by tool calls
# because nothing else can observe "the main thread is working."
#
# Debounce: multiple events can race to paint the same pane in a burst. A 300ms
# window ensures only the last fire actually writes — eliminates flashing.
# State file (/tmp/cc-colorstate-<tty>): the last state actually painted, so idle_prompt
# can leave amber (your move) / gray (parked) untouched and settle everything else.
# Background marker (/tmp/cc-bgpending-<session_id>): written by iterm-stop-color.py while a
# background subagent is running, so idle_prompt stays working-navy instead of settling.

# ── Recursion guard ──────────────────────────────────────────────────────────
# The auditors spawn `claude -p` judges with CLAUDE_AUDIT_NESTED=1; those judges
# fire their OWN lifecycle hooks (UserPromptSubmit, SessionEnd) which would else
# re-enter here and leak a colour onto the real pane via the inherited pty /
# $SSH_TTY, clobbering the true session colour. A nested judge must be invisible.
[ "$CLAUDE_AUDIT_NESTED" = "1" ] && exit 0

# ── Resolve state -> OSC escape ──────────────────────────────────────────────
navy='\033]11;#06122e\007'
amber='\033]11;#5a3d00\007'
gray='\033]11;#444444\007'
reset='\033]111\007'

# STATE       = semantic state recorded after a successful paint (drives the idle-settle
#               guard below). IDLE_SETTLE = the idle_prompt path: settle the pane to calm
#               UNLESS it is amber (your move) or parked — see the guard.
STATE=""
IDLE_SETTLE=""
HEARTBEAT=""
case "$1" in
  engaged) OSC="$navy";  STATE="engaged" ;;
  parked)  OSC="$gray";  STATE="parked"  ;;
  amber)   OSC="$amber"; STATE="amber"   ;;
  authz)   OSC="$amber"; STATE="amber"   ;;
  working)
    # PostToolUse(*) heartbeat. Same paint as `engaged`, but guarded + no-op-fast: it fires
    # on EVERY tool call, and it must not clobber a LIVE amber (see the heartbeat block).
    STDIN_JSON=$(cat 2>/dev/null)
    OSC="$navy"; STATE="engaged"; HEARTBEAT=1
    ;;
  blocked)
    STDIN_JSON=$(cat 2>/dev/null)
    NOTIF_TYPE=$(printf '%s' "$STDIN_JSON" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('notification_type',''))" 2>/dev/null)
    SID=$(printf '%s' "$STDIN_JSON" | python3 -c "import sys,json; print(json.load(sys.stdin).get('session_id') or '')" 2>/dev/null)
    case "$NOTIF_TYPE" in
      permission_prompt) OSC="$amber"; STATE="amber"   ;;  # amber — waiting for a decision
      auth_success)      OSC="$navy";  STATE="engaged" ;;  # navy  — permission granted, back to work
      idle_prompt)       OSC="$reset"; STATE="reset"; IDLE_SETTLE=1 ;;  # turn genuinely ended + 60s idle
      *)                 exit 0 ;;
    esac
    ;;
  done|reset) OSC="$reset"; STATE="reset" ;;
  *)          exit 0 ;;
esac

# ── Locate the owning pane's pty (single ancestry walk) ──────────────────────
# Walk to the nearest `claude` executable ancestor and do two things at once:
#   1. Pane ownership. Child sessions — Task subagents, Workflow agents, any
#      `claude` spawned as a subprocess — inherit this pane's pty and would else
#      repaint it (each fires `engaged` on start / `reset` on SessionEnd),
#      clobbering the owner's colour within seconds. The owner's `claude` process
#      env has no CLAUDE_CODE_CHILD_SESSION; a child inherits it. Bail if child.
#   2. Local pty discovery: the owner claude's controlling tty IS the pane's pty.
# Match the executable (claude / */claude), NOT any command merely containing
# "claude", so a `.claude`-path shell wrapper is never mistaken for the session.
_anc=$PPID
_hop=0
CLAUDE_TTY=""
while [ "$_hop" -lt 8 ] && [ -n "$_anc" ] && [ "$_anc" != "1" ]; do
  _cmd=$(ps -o command= -p "$_anc" 2>/dev/null)
  case "${_cmd%% *}" in
    claude|*/claude)
      ps eww -p "$_anc" 2>/dev/null | grep -q 'CLAUDE_CODE_CHILD_SESSION' && exit 0
      _tt=$(ps -o tty= -p "$_anc" 2>/dev/null | tr -d ' ')
      case "$_tt" in ""|"?"|"??") ;; *) CLAUDE_TTY="/dev/$_tt" ;; esac
      break ;;
  esac
  _anc=$(ps -o ppid= -p "$_anc" 2>/dev/null | tr -d ' ')
  _hop=$((_hop + 1))
done

# Target pty precedence: explicit override (testing) > SSH pts > local claude tty.
TTY="${CC_COLOR_TTY:-${SSH_TTY:-$CLAUDE_TTY}}"
[ -n "$TTY" ] && [ -w "$TTY" ] || exit 0

SAFE=$(printf '%s' "$TTY" | tr '/' '_')
STATE_FILE="/tmp/cc-colorstate-${SAFE}"

# ── idle-settle guard ────────────────────────────────────────────────────────
# idle_prompt fires ~60s after the MAIN thread goes idle. Settle the pane to the calm
# profile default — UNLESS:
#   1. Background work is still running. A v2.1.198+ background subagent does NOT suppress
#      idle_prompt (it fires while the subagent runs), so a naive settle would paint "done"
#      onto a still-working pane. iterm-stop-color.py maintains a per-session marker from the
#      Stop input's background_tasks (idle_prompt's own payload has no background field); we
#      key on session_id, carried by both events. Marker present -> stay working-navy.
#   2. The pane is amber (your move) or gray/parked (manually held) — those must survive
#      going idle. Suppress ONLY the preserve-set; everything else (incl. a pane with no
#      state file yet) settles, so a pane predating this state-tracking still calms down.
# ── working heartbeat guard ──────────────────────────────────────────────────
# Fires on EVERY tool call, so the checks are ordered cheapest-first and the common case
# (pane already navy) exits before the ancestry walk's cost is compounded by the debounce
# sleep and any JSON parse.
#   1. Already `engaged` -> nothing to reconcile. The 99% path: no parse, no sleep, no write.
#   2. `parked` -> a deliberate manual hold outlives a heartbeat; only a real user action
#      (UserPromptSubmit) clears gray.
#   3. A SUBAGENT's tool call is NOT the main thread working. `agent_id` is present in the
#      payload ONLY inside a subagent call — measured directly (main-thread Read: absent;
#      subagent Read: agent_id=<id>, agent_type=general-purpose; session_id and
#      transcript_path are IDENTICAL for both, so neither discriminates). Skipping here is
#      what lets a real question's amber survive while background subagents keep working —
#      the whole point of amber. A malformed payload falls through to painting navy, which
#      matches this hook's standing bias (never leave a working pane claiming "your move").
# Only reached when the pane is NOT already navy, so the parse cost is paid ~once per turn.
if [ -n "$HEARTBEAT" ]; then
  case "$(cat "$STATE_FILE" 2>/dev/null)" in
    engaged|parked) exit 0 ;;
  esac
  if printf '%s' "$STDIN_JSON" | python3 -c "import sys,json; sys.exit(0 if 'agent_id' in json.load(sys.stdin) else 1)" 2>/dev/null; then
    exit 0
  fi
fi

if [ -n "$IDLE_SETTLE" ]; then
  [ -n "$SID" ] && [ -f "/tmp/cc-bgpending-$SID" ] && exit 0   # subagents still running
  case "$(cat "$STATE_FILE" 2>/dev/null)" in
    amber|parked) exit 0 ;;   # your move / manually parked -> leave the pane as-is
  esac
fi

# ── Debounce, then paint ─────────────────────────────────────────────────────
DEBOUNCE_FILE="/tmp/cc-color-${SAFE}"
STAMP="$$-$1-$(date +%s%N 2>/dev/null || date +%s)"
printf '%s' "$STAMP" > "$DEBOUNCE_FILE" 2>/dev/null
sleep 0.3
[ "$(cat "$DEBOUNCE_FILE" 2>/dev/null)" != "$STAMP" ] && exit 0

printf '%b' "$OSC" > "$TTY"
printf '%s' "$STATE" > "$STATE_FILE" 2>/dev/null
exit 0
