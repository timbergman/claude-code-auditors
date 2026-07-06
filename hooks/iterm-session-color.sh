#!/bin/sh
# Tint the terminal background to signal Claude Code session state.
#
# CROSS-PLATFORM:
#  - macOS + iTerm2: uses AppleScript (osascript) to set the session background,
#    targeting the pane by ITERM_SESSION_ID.
#  - Linux / over SSH: osascript does not exist, and a hook subprocess has no
#    controlling terminal (so stdout and /dev/tty are useless). Instead we write
#    OSC escape sequences directly to the SSH pty DEVICE PATH ($SSH_TTY, e.g.
#    /dev/pts/0). Those bytes travel back through sshd to the local iTerm2, which
#    honours them. Targeting the device path is what makes this work without a
#    controlling tty — this is the whole reason the macOS original used AppleScript.
#
#    OSC 11 ; #RRGGBB BEL  -> set the default background color
#    OSC 111 BEL           -> reset the background to the profile default
#
# State machine:
#   engaged  navy  #06122e  — UserPromptSubmit / AskUserQuestion: Claude is working
#   authz    amber #5a3d00  — an auditor blocked a tool, explicit authZ needed
#   amber    amber #5a3d00
#   blocked  (Notification stdin JSON) permission_prompt -> amber, auth_success -> navy
#   parked   gray  #444444  — manually parked via cc-park (held for follow-up)
#   reset    profile bg     — SessionEnd
#
# Debounce: multiple events can fire for the same pane in a burst. A 300ms window
# ensures only the last fire actually paints — eliminates flashing.

# Recursion guard. The auditors spawn `claude -p` judges with CLAUDE_AUDIT_NESTED=1;
# those judges fire their OWN lifecycle hooks (UserPromptSubmit, SessionEnd), which
# would otherwise re-enter this script and leak a navy/reset onto the real terminal
# via the inherited $SSH_TTY — clobbering the true session colour. A nested judge
# must be invisible, so bail immediately. (iterm-stop-color.py already guards this.)
[ "$CLAUDE_AUDIT_NESTED" = "1" ] && exit 0

# Resolve state -> an OSC escape (for the SSH path) and a {R,G,B} 0-65535 triple
# (for the AppleScript path). Both describe the same colour.
navy_osc='\033]11;#06122e\007';  navy_as='{1542, 4626, 11822}'
amber_osc='\033]11;#5a3d00\007'; amber_as='{23130, 15677, 0}'
gray_osc='\033]11;#444444\007';  gray_as='{17476, 17476, 17476}'
reset_osc='\033]111\007';        reset_as='{5140, 7453, 11051}'

OSC=""
ASCOLOR=""
case "$1" in
  engaged) OSC="$navy_osc";  ASCOLOR="$navy_as"  ;;
  parked)  OSC="$gray_osc";  ASCOLOR="$gray_as"  ;;
  amber)   OSC="$amber_osc"; ASCOLOR="$amber_as" ;;
  authz)   OSC="$amber_osc"; ASCOLOR="$amber_as" ;;
  blocked)
    STDIN_JSON=$(cat 2>/dev/null)
    NOTIF_TYPE=$(printf '%s' "$STDIN_JSON" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('notification_type',''))" 2>/dev/null)
    case "$NOTIF_TYPE" in
      permission_prompt) OSC="$amber_osc"; ASCOLOR="$amber_as" ;;  # amber — waiting
      auth_success)      OSC="$navy_osc";  ASCOLOR="$navy_as"  ;;  # navy  — granted
      *)                 exit 0 ;;
    esac
    ;;
  done|reset) OSC="$reset_osc"; ASCOLOR="$reset_as" ;;
  *)          exit 0 ;;
esac

# ── macOS / iTerm2 path: AppleScript by session UUID ─────────────────────────
if command -v osascript >/dev/null 2>&1; then
  SESSION_UUID=$(printf '%s' "$ITERM_SESSION_ID" | cut -d: -f2)
  [ -z "$SESSION_UUID" ] && exit 0
  DEBOUNCE_FILE="/tmp/cc-color-${SESSION_UUID}"
  STAMP="$$-$1-$(date +%s%N 2>/dev/null || date +%s)"
  printf '%s' "$STAMP" > "$DEBOUNCE_FILE"
  sleep 0.3
  [ "$(cat "$DEBOUNCE_FILE" 2>/dev/null)" != "$STAMP" ] && exit 0
  osascript << ASEOF 2>/dev/null
tell application "iTerm2"
  repeat with w in every window
    repeat with t in every tab of w
      repeat with s in every session of t
        if unique id of s is "$SESSION_UUID" then
          set background color of s to $ASCOLOR
        end if
      end repeat
    end repeat
  end repeat
end tell
ASEOF
  exit 0
fi

# ── Linux / SSH path: OSC escape written to the pty device ───────────────────
TTY="${CC_COLOR_TTY:-$SSH_TTY}"
[ -n "$TTY" ] && [ -w "$TTY" ] || exit 0
SAFE=$(printf '%s' "$TTY" | tr '/' '_')
DEBOUNCE_FILE="/tmp/cc-color-${SAFE}"
STAMP="$$-$1-$(date +%s%N 2>/dev/null || date +%s)"
printf '%s' "$STAMP" > "$DEBOUNCE_FILE" 2>/dev/null
sleep 0.3
[ "$(cat "$DEBOUNCE_FILE" 2>/dev/null)" != "$STAMP" ] && exit 0
printf '%b' "$OSC" > "$TTY"
exit 0
