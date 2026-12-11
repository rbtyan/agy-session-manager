# AGY Session Manager (`agym`)

[English](README.md) | [繁體中文](README.zh-TW.md)

An interactive terminal Session Manager for **Google Antigravity CLI (`agy`)**, inspired by Claude Code's workflow. Monitor live session animations, switch instantly between background sessions, broadcast prompts, hand over context across sessions, view side-by-side splits, and search or batch-manage conversation history.

---

## Key Features

- **Instant Return to Manager**: Press **`←`** on an empty input line (or **`Alt+←`** anytime) inside any `agy` session window to jump back to the Session Manager while your session continues running in the background.
- **Live Status Animations & Permission Alerts**: Integrates read-only with `agy`'s `conversation_summaries.db`, `presence/*.lock`, and live tmux pane inspection:
  - `⚠` (flashing red/amber + `WAITING`): Waiting for user permission/confirmation (pinned to top; press **`w`** to jump through all waiting sessions)
  - `⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏` (cyan spinner): `RUNNING`
  - `◐◓◑◒` (amber spinner): Background task / subagent running (`not_fully_idle`)
  - `●` (green): Active in background tmux window (press `Enter` to switch instantly)
  - `◉` (purple): Open in another terminal
  - `○` (dim): History (press `Enter` to `cd` into the original workspace and resume with `agy --conversation <id>`)
- **Cross-Session Collaboration (Message / Broadcast / Handover)**:
  - Press **`m`** to send a prompt to one or multiple selected sessions (delivered via safe bracketed paste to live tmux windows, or background `agy --print=...` for history sessions).
  - Press **`c`** to summarize a source session's recent conversation & artifacts in an editable modal and hand it over to another session (`Ctrl+S`).
- **Side-by-Side Split View (`v`)**: Multi-select 2 sessions and press **`v`** (or press **`v`** on a single session to pick a second one) to place them side-by-side in a single tmux window without restarting active sessions. Supports unsplitting back to standalone windows.
- **Workspace Grouping & Instant Directory Launch (`g`, `n`/`N`, `i`)**:
  - Sessions are grouped by working directory by default (`g` toggles flat view; persisted in `meta.json`). Collapse/expand groups with `Enter` / `←` / `→`, pin favorite directories with `p` (even when empty), and select whole workspaces with `Space`.
  - Contextual quick-launch follows the highlighted workspace: press **`N`** (`Shift+N`) to immediately start a new session in that directory, **`i`** to send a first prompt via the bottom quick-chat bar targeting that directory, or **`n`** to open the New Session dialog pre-filled with that directory plus a filterable list of known/pinned workspaces and `Tab` path completion.
- **Fork / Subagent Tree View (`t`)**: Toggle parent-child tree hierarchy (`├─` / `└─`) with subagent labels (composable with workspace grouping `g`).
- **Two-Pane Live Preview & Full-Text Search (`/`)**: Parses `transcript.jsonl` on the right pane (or captures live tmux output for unsaved/waiting panes) and searches titles, workspaces, and SQLite FTS5 full-text content.
- **Single & Batch Deletion (`d`)**: Multi-select with `Space` / `a` and confirm with a second `d` to cleanly remove DB rows, FTS index, `jetbox_summaries_proto.pb` entries, `conversations/`, `brain/`, `annotations/`, `presence/`, cache, and sidecar metadata.
- **Bilingual UI (English / Traditional Chinese)**: Automatically detects system locale (`LC_ALL` / `LC_MESSAGES` / `LANG`), supports `AGYM_LANG=en|zh`, and lets you toggle live inside the TUI with **`l`** (persisted in `~/.config/agy-session-manager/meta.json`).
- **Isolated & Non-Intrusive**: Uses a dedicated tmux socket (`-L agym`) with status bar hidden, so it never interferes with your own tmux sessions and survives SSH disconnects via detach.

---

## Requirements

- **Google Antigravity CLI (`agy`)** installed and in `$PATH`
- **Python 3.10+** (with `venv`)
- **Linux / macOS**: **tmux** (`>= 3.2` recommended)
- **Windows (native)**: No `tmux` or WSL required. Runs inside a **single terminal** backed by a detached native Win32 ConPTY daemon (`inline` mode, default), so sessions keep running even after closing `agym` or the terminal window. Optional `AGYM_WIN_TERMINAL=wt|console` modes are also supported.

---

## Quick Install

On any Linux / macOS machine:

```bash
git clone https://github.com/rbtyan/agy-session-manager.git ~/.local/share/agy-session-manager
~/.local/share/agy-session-manager/install.sh
```

`install.sh` automatically:
1. Checks `python3`, `tmux`, and `agy`
2. Creates an isolated `.venv` and installs `textual`
3. Symlinks `~/.local/bin/agym`

Ensure `~/.local/bin` is in your `$PATH`:

```bash
export PATH="$HOME/.local/bin:$PATH"
```

### Windows (PowerShell)

```powershell
git clone https://github.com/rbtyan/agy-session-manager.git "$env:USERPROFILE\.local\share\agy-session-manager"
powershell -ExecutionPolicy Bypass -File "$env:USERPROFILE\.local\share\agy-session-manager\install.ps1"
```

`install.ps1` automatically:
1. Checks Python 3.10+, `agy`, and Windows Terminal (`wt.exe`)
2. Creates an isolated `.venv` and installs `textual`
3. Creates `agym.cmd` in `%USERPROFILE%\.local\bin` and adds it to your User `PATH`

> **Note on Windows**: Native Windows defaults to **single-terminal inline mode** backed by a detached background Win32 ConPTY daemon (`agym_cli.py __daemon`). Sessions run in the same terminal window, survive detaching (`q` → `q`) or closing the terminal window, and support **`←`** (empty prompt) / **`Alt+←`** return, live pane preview, `⚠ WAITING` detection, and live messaging (`m` / `c`) natively. Re-run `agym` anytime to reconnect, or `agym kill` to stop all background sessions. Set `AGYM_WIN_TERMINAL=wt` or `console` if you prefer separate Windows Terminal tabs or console windows.

### Update

```bash
cd ~/.local/share/agy-session-manager
git pull
./install.sh
agym kill   # Restart background server if running an older version
```

### Uninstall

```bash
agym kill
rm -f ~/.local/bin/agym
rm -rf ~/.local/share/agy-session-manager
# Optional: also remove custom aliases, pins, and language preference:
# rm -rf ~/.config/agy-session-manager
```

---

## Usage

### CLI Commands

| Command | Description |
| :--- | :--- |
| `agym` | Launch (or re-attach to) the interactive Session Manager TUI |
| `agym -l` / `--list` | List recent 25 sessions and states in plain text |
| `agym -v` / `--version` | Show installed version, git commit, branch, and active backend |
| `agym update` | Pull latest fast-forward updates and sync `.venv` dependencies (`--check` to check only) |
| `agym kill` | Stop the background `agym` tmux server and all managed windows |
| `agym -h` / `--help` | Show CLI help |

### Environment Variables

| Variable | Description |
| :--- | :--- |
| `AGYM_LANG=en\|zh` | Override auto-detected UI language (`en` or `zh`) |
| `AGYM_NO_UPDATE_CHECK=1` | Disable automatic background update checks in TUI |
| `AGYM_WIN_TERMINAL=inline\|wt\|console` | Windows only: `inline` (default, single terminal + persistent background ConPTY daemon), `wt` (Windows Terminal tabs), or `console` (separate console windows) |

### Keyboard Shortcuts

#### Inside an `agy` Session Window
| Shortcut | Action |
| :--- | :--- |
| **`←`** (empty input) | Return to Session Manager (passes through normally while typing) |
| **`Alt+←`** | Return to Session Manager immediately, anytime |

#### Inside Session Manager TUI
| Shortcut | Action |
| :--- | :--- |
| **`↑` / `↓`** | Navigate list and preview conversation on the right pane |
| **`Enter`** | Switch to an active background session, resume a history session, or expand/collapse a workspace group |
| **`←` / `→`** | Collapse/expand a workspace group (or jump up to the parent workspace group) |
| **`Space`** | Toggle multi-select on the highlighted session (or all sessions inside a workspace group) |
| **`a`** | Select all / clear selection |
| **`d`** / **`Delete`** | Delete highlighted (or multi-selected) session(s): press **`d`** again to confirm, `Esc` to cancel |
| **`m`** | Send a message or broadcast to highlighted / selected session(s) in a background worker |
| **`c`** | Cross-session context handover: auto-summarizes recent transcript & artifacts; edit and press `Ctrl+S` to send |
| **`w`** | Jump to the next session waiting for permission/confirmation (`⚠`; auto-expands collapsed groups) |
| **`v`** | Side-by-side split view: 2 selected sessions split directly; 1 session opens target picker (with unsplit option if already split) |
| **`g`** | Toggle grouping by workspace directory (enabled by default; combines with **`t`**) |
| **`t`** | Toggle Fork / Subagent tree view (works standalone or inside each workspace group) |
| **`i`** | Focus the bottom quick-chat input bar (auto-targets highlighted workspace): type a prompt and press `Enter` to start a new session immediately (`Esc` / `↑` returns to the list) |
| **`n` / `N`** | **`n`**: New session dialog pre-filled with highlighted workspace (known/pinned workspace picker, **`Tab`** directory auto-completion & extra flags); **`N`** (`Shift+N`): launch immediately in highlighted workspace |
| **`k`** | Close an active background tmux pane/window (preserves conversation history): a confirm bar appears, press **`k`** again to confirm, `Esc` to cancel |
| **`r`** | Rename session (synced to AGY `annotations/<id>.pbtxt` & `conversation_summaries.db`) |
| **`p`** | Pin / unpin session or workspace directory (`★`) |
| **`/`** | Open search bar (title, workspace, and FTS5 full-text; auto-expands matching groups); `Esc` to clear & close |
| **`Tab`** | Toggle `All Workspaces` / `Highlighted Workspace` |
| **`l`** | Toggle UI language live between English and Traditional Chinese |
| **`u`** | Check for updates (shows confirm bar when a newer commit is available; press **`u`** again to update) |
| **`q`** | Exit prompt: **`q`** to detach (keep running), **`k`** to stop all & exit, `Esc` to cancel |
| **`Esc`** | Cancel confirm bar → close search bar → clear multi-selection |

---

## Architecture & Data Safety

```text
agy-session-manager/
├── agym             # Linux/macOS launcher script (creates/attaches tmux -L agym)
├── agym_cli.py      # Cross-platform Python CLI entrypoint (primary launcher on Windows)
├── tmux.conf        # Isolated tmux config (no status bar, mouse scroll, return bindings)
├── double_left.sh   # Empty-input Left key detection script
├── tui.py           # Textual two-pane TUI & animation scheduler
├── i18n.py          # English / Traditional Chinese localization & locale auto-detection
├── data.py          # Read-only SQLite / FTS5 / presence lock / transcript / tree & cleanup
├── tmux_ctrl.py     # Session backend controller (tmux on POSIX, delegates to win_ctrl on Windows)
├── win_ctrl.py      # Native Windows backend (inline ConPTY daemon, WT tabs/splits & console)
├── win_daemon.py    # Detached Windows ConPTY multiplexer server & inline attach client
├── version.py       # Version info, cached update checks & self-updater
├── install.sh       # Linux/macOS one-click installer
├── install.ps1      # Native Windows PowerShell installer
├── requirements.txt # Python dependencies (textual)
└── tests/           # Data-layer & headless TUI unit tests
```

- **Read-only browsing (`mode=ro`)** for `~/.gemini/antigravity-cli/conversation_summaries.db` to avoid lock contention.
- **Sidecar metadata** (aliases, pins, language preference) is stored separately in `~/.config/agy-session-manager/meta.json`.
- **Deletions** close the managed tmux pane, wait for agy to release its lock, remove files first, then drop the index rows in a WAL-safe short transaction (`busy_timeout = 5000`). Sessions in use by another terminal or a background `agy -p` turn are skipped.
- **Guards**: a session owned by another agy process is never opened a second time, and a session showing a permission prompt never receives `m` / `c` messages (so the trailing Enter cannot answer the prompt).
- **Automatic window linking**: sessions started with `n` or the quick-chat bar are matched to their conversation ID through the presence-lock owner process (needs Linux `/proc/locks`; on macOS new windows stay shown as unlinked).
- **Background message logs**: output of `agy --print` turns sent to history sessions is kept in `~/.cache/agy-session-manager/bg/`, and failures are reported in the UI.
- **Visible launch failures**: if agy exits with an error within seconds of starting, its window stays open showing the error; if the manager window was closed unexpectedly, running `agym` again recreates it.

## Tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```

---

## License

MIT
