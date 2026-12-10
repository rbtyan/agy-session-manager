#!/bin/sh
# Switch to AGY Session Manager on a single Left Arrow press ONLY when the agy
# prompt input box is empty. Otherwise, pass Left Arrow straight through to agy.
#
# $1 = pane the key was pressed in (passed by tmux.conf as #{pane_id}). Every tmux
# call targets that pane explicitly, so a second attached client cannot confuse it.

SOCK="${AGYM_TMUX_SOCKET:-agym}"
PANE="${1:-}"

tm() { tmux -L "$SOCK" "$@"; }
if [ -n "$PANE" ]; then
    show() { tm display-message -p -t "$PANE" "$@"; }
    capture() { tm capture-pane -t "$PANE" "$@"; }
    pass_left() { tm send-keys -t "$PANE" Left; }
else
    show() { tm display-message -p "$@"; }
    capture() { tm capture-pane "$@"; }
    pass_left() { tm send-keys Left; }
fi

# 1. Inspect current pane mode and cursor position
INFO=$(show '#{pane_in_mode} #{cursor_x} #{cursor_y}' 2>/dev/null || echo "1 99 0")
set -- $INFO
IN_MODE="${1:-1}"
CX="${2:-99}"
CY="${3:-0}"

# Must not be in copy-mode, and cursor must be at prompt start (col <= 2, right after "> ")
if [ "$IN_MODE" != "0" ] || [ "$CX" -gt 2 ] || [ "$CY" -lt 1 ]; then
    pass_left
    exit 0
fi

# 2. Grab the prompt line and its neighbours in one capture (plain + styled)
PREV_Y=$((CY - 1))
NEXT_Y=$((CY + 1))
BLOCK=$(capture -p -S "$PREV_Y" -E "$NEXT_Y" 2>/dev/null)
ABOVE=$(printf '%s\n' "$BLOCK" | sed -n 1p)
PLAIN=$(printf '%s\n' "$BLOCK" | sed -n 2p)
BELOW=$(printf '%s\n' "$BLOCK" | sed -n 3p)

# Cursor must sit inside a single-line agy prompt box (bounded by "────" above & below)
case "$ABOVE" in
    *"────"*) ;;
    *)
        pass_left
        exit 0
        ;;
esac
case "$BELOW" in
    *"────"*) ;;
    *)
        pass_left
        exit 0
        ;;
esac

# 3. Check whether the prompt line is empty (bare ">" or dimmed/colored placeholder)
TRIMMED=$(printf '%s' "$PLAIN" | sed 's/[[:space:]]*$//')
IS_EMPTY=0

if [ "$TRIMMED" = ">" ]; then
    IS_EMPTY=1
else
    case "$TRIMMED" in
        "> /"*)
            IS_EMPTY=0
            ;;
        "> "*)
            ANSI=$(capture -e -p -S "$CY" -E "$CY" 2>/dev/null)
            AFTER=$(printf '%s' "$ANSI" | sed 's/^[^>]*>[^ ]* //')
            ESC=$(printf '\033')
            case "$AFTER" in
                "${ESC}["*)
                    # Styled placeholder hint (e.g. "Accept-edits mode: ...")
                    IS_EMPTY=1
                    ;;
            esac
            ;;
    esac
fi

if [ "$IS_EMPTY" = "1" ]; then
    tm select-window -t main:manager
else
    pass_left
fi
