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
#   engaged  navy  #06122e — UserPromptSubmit / PostToolUse(AskUserQuestion): working
#   amber    amber #5a3d00 — iterm-stop-color: turn ended waiting on the user
#   authz    amber #5a3d00 — an auditor blocked a tool; explicit authZ needed
#   blocked  amber/navy    — Notification: permission_prompt->amber, auth_success->navy
#   parked   gray  #444444 — cc-park: manually held for follow-up
#   reset    profile bg    — SessionEnd / full stop: OSC 111 drops the override so the
#                            pane reverts to its profile default (no hardcoded colour).
#
# Debounce: multiple events can race to paint the same pane in a burst. A 300ms
# window ensures only the last fire actually writes — eliminates flashing.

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

case "$1" in
  engaged) OSC="$navy"  ;;
  parked)  OSC="$gray"  ;;
  amber)   OSC="$amber" ;;
  authz)   OSC="$amber" ;;
  blocked)
    STDIN_JSON=$(cat 2>/dev/null)
    NOTIF_TYPE=$(printf '%s' "$STDIN_JSON" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('notification_type',''))" 2>/dev/null)
    case "$NOTIF_TYPE" in
      permission_prompt) OSC="$amber" ;;  # amber — waiting for a decision
      auth_success)      OSC="$navy"  ;;  # navy  — permission granted, back to work
      *)                 exit 0 ;;
    esac
    ;;
  done|reset) OSC="$reset" ;;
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

# ── Debounce, then paint ─────────────────────────────────────────────────────
SAFE=$(printf '%s' "$TTY" | tr '/' '_')
DEBOUNCE_FILE="/tmp/cc-color-${SAFE}"
STAMP="$$-$1-$(date +%s%N 2>/dev/null || date +%s)"
printf '%s' "$STAMP" > "$DEBOUNCE_FILE" 2>/dev/null
sleep 0.3
[ "$(cat "$DEBOUNCE_FILE" 2>/dev/null)" != "$STAMP" ] && exit 0

printf '%b' "$OSC" > "$TTY"
exit 0
