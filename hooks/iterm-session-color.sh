#!/bin/sh
# Tint the iTerm2 session background to signal Claude Code session state.
# Uses AppleScript (osascript) to target the session by ITERM_SESSION_ID.
# OSC escape sequences don't work from hook subprocesses (no controlling
# terminal); AppleScript bypasses that entirely.
#
# AppleScript color format: {R, G, B} with 0-65535 per channel (value × 257).
#
# State machine:
#   engaged  navy  #06122e  — UserPromptSubmit / PostToolUse(AskUserQuestion): working
#   amber    amber #5a3d00  — iterm-stop-color: turn ended waiting on the user
#   authz    amber #5a3d00  — auditor blocked a tool, explicit authZ needed
#   blocked  amber #5a3d00  — Notification(permission_prompt): built-in permission dialog
#   parked   gray  #444444  — manually parked via cc-park (held for follow-up)
#   reset    profile bg     — SessionEnd: profile background
#
# Pane-ownership guard: only the top-level interactive session that OWNS the
# pane paints it; child/subagent sessions that merely inherit ITERM_SESSION_ID
# are filtered out below (they would otherwise clobber the owner's color).
#
# Debounce: multiple sessions sharing the same ITERM_SESSION_ID race to update
# the same pane. A 300ms window ensures only the last fire in a burst calls
# AppleScript — eliminates flashing without affecting solo fires.

SESSION_UUID=$(printf '%s' "$ITERM_SESSION_ID" | cut -d: -f2)
[ -z "$SESSION_UUID" ] && exit 0

# Pane-ownership guard. Only the top-level interactive session that OWNS this
# pane may paint it. Child sessions — subagents, background/spawned agents, any
# `claude` started as a subprocess — inherit ITERM_SESSION_ID and would else
# repaint the pane (each fires `engaged` on start and `reset` on SessionEnd),
# clobbering the owner's amber/navy within seconds. The owner's claude PROCESS
# env has no CLAUDE_CODE_CHILD_SESSION; a child claude (spawned as the owner's
# subprocess) inherits it. Walk to the nearest `claude` executable ancestor and
# bail if it is a child. Hooks run as a direct child of the session's claude
# process, so this matches on the first hop in practice; the walk is a safety
# net. Match the executable (claude / */claude), NOT any command merely
# containing "claude", so a `.claude`-path shell wrapper is never mistaken for
# the session and made to silence the owner.
_anc=$PPID
_hop=0
while [ "$_hop" -lt 6 ] && [ -n "$_anc" ]; do
  _cmd=$(ps -o command= -p "$_anc" 2>/dev/null)
  case "${_cmd%% *}" in
    claude|*/claude)
      ps eww -p "$_anc" 2>/dev/null | grep -q 'CLAUDE_CODE_CHILD_SESSION' && exit 0
      break ;;
  esac
  _anc=$(ps -o ppid= -p "$_anc" 2>/dev/null | tr -d ' ')
  _hop=$((_hop + 1))
done

case "$1" in
  engaged) COLOR="{1542, 4626, 11822}"   ;;  # navy  #06122e
  parked)  COLOR="{17476, 17476, 17476}" ;;  # gray  #444444 — manually parked
  amber)   COLOR="{23130, 15677, 0}"     ;;  # amber #5a3d00
  authz)   COLOR="{23130, 15677, 0}"     ;;  # amber #5a3d00 — auditor block
  blocked)
    STDIN_JSON=$(cat 2>/dev/null)
    NOTIF_TYPE=$(printf '%s' "$STDIN_JSON" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('notification_type',''))" 2>/dev/null)
    case "$NOTIF_TYPE" in
      permission_prompt) COLOR="{23130, 15677, 0}"   ;;  # amber — waiting for decision
      auth_success)      COLOR="{1542, 4626, 11822}" ;;  # navy  — permission granted
      *)                 exit 0 ;;
    esac
    ;;
  done)    COLOR="{5140, 7453, 11051}"   ;;  # profile background
  reset)   COLOR="{5140, 7453, 11051}"   ;;  # profile background
  *)       exit 0 ;;
esac

# Debounce: write intent, sleep 300ms, confirm we're still the latest writer
DEBOUNCE_FILE="/tmp/iterm-color-${SESSION_UUID}"
STAMP="$$-$1-$(date +%s%N 2>/dev/null || date +%s)"
printf '%s' "$STAMP" > "$DEBOUNCE_FILE"
sleep 0.3
CURRENT=$(cat "$DEBOUNCE_FILE" 2>/dev/null)
[ "$CURRENT" != "$STAMP" ] && exit 0

osascript << ASEOF 2>/dev/null
tell application "iTerm2"
  repeat with w in every window
    repeat with t in every tab of w
      repeat with s in every session of t
        if unique id of s is "$SESSION_UUID" then
          set background color of s to $COLOR
        end if
      end repeat
    end repeat
  end repeat
end tell
ASEOF
exit 0
