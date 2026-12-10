#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/.local/bin"

echo "==> Installing AGY Session Manager (agym) from: $SCRIPT_DIR"

# 1. Check prerequisites
for cmd in python3 tmux; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "Error: '$cmd' is required but not installed." >&2
    exit 1
  fi
done

if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
  echo "Error: Python 3.10+ is required (found $(python3 -V 2>&1))." >&2
  exit 1
fi

TMUX_VER="$(tmux -V 2>/dev/null | sed -n 's/^tmux[^0-9]*\([0-9][0-9]*\)\.\([0-9][0-9]*\).*/\1 \2/p')"
if [ -n "$TMUX_VER" ]; then
  # shellcheck disable=SC2086
  set -- $TMUX_VER
  if [ "$1" -lt 3 ] || { [ "$1" -eq 3 ] && [ "$2" -lt 2 ]; }; then
    echo "Warning: tmux 3.2+ is recommended (found $(tmux -V)); pane tracking and split view may not work." >&2
  fi
fi

if ! command -v agy >/dev/null 2>&1; then
  echo "Warning: 'agy' was not found in PATH. Make sure Antigravity CLI is installed." >&2
fi

# 2. Create / update isolated virtualenv
if [ ! -d "$SCRIPT_DIR/.venv" ]; then
  echo "==> Creating Python virtual environment..."
  python3 -m venv "$SCRIPT_DIR/.venv"
fi

echo "==> Installing Python dependencies..."
"$SCRIPT_DIR/.venv/bin/pip" install --quiet --upgrade pip
"$SCRIPT_DIR/.venv/bin/pip" install --quiet -r "$SCRIPT_DIR/requirements.txt"

# 3. Set executable permissions
chmod +x "$SCRIPT_DIR/agym" "$SCRIPT_DIR/double_left.sh" "$SCRIPT_DIR/tui.py" "$SCRIPT_DIR/install.sh"

# 4. Symlink agym into ~/.local/bin
mkdir -p "$BIN_DIR"
ln -sf "$SCRIPT_DIR/agym" "$BIN_DIR/agym"

echo ""
echo "Installed successfully!"
echo "  Executable: $BIN_DIR/agym -> $SCRIPT_DIR/agym"
if [[ ":$PATH:" != *":$BIN_DIR:"* ]]; then
  echo ""
  echo "Note: $BIN_DIR is not in your PATH. Add this to your ~/.bashrc or ~/.zshrc:"
  echo "  export PATH=\"\$HOME/.local/bin:\$PATH\""
fi
echo ""
echo "Run 'agym' to launch AGY Session Manager."
